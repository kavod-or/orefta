from datetime import timedelta
from email.utils import parseaddr
from smtplib import SMTPRecipientsRefused, SMTPResponseException

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.core.mail import EmailMessage
from django.db import transaction
from django.db.models import Q
from django.utils import timezone, translation
from django.utils.formats import date_format
from django.utils.translation import gettext as _

from django.views.decorators.debug import sensitive_variables

from .models import EmailJob, EventPhase, FrozenRegistration, HostRegistration
from .personal_links import registration_for_token


RETRY_DELAYS = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=15))


def registration_closed_message(job):
    event = job.event
    deadline = event.to_local_time(event.task_deadline)
    with translation.override(settings.LANGUAGE_CODE):
        subject = _("Orefta – Registration for %(title)s has closed") % {
            "title": event.title,
        }
        body = _("Task allocation runs until %(date)s at %(time)s.") % {
            "date": date_format(deadline, "j. F Y"),
            "time": deadline.strftime("%H:%M"),
        }

    return build_message(job, subject, body)


def host_draw_message(job):
    host = FrozenRegistration.objects.filter(
        deadline__event_id=job.event_id,
        deadline__allocation__isnull=False,
        registration_id=job.registration_id,
        registration__email=job.recipient,
        host_capacity__isnull=False,
    ).first()
    if not host:
        raise ValueError("Missing host for draw notification.")

    message = registration_closed_message(job)
    with translation.override(settings.LANGUAGE_CODE):
        if host.hosted_groups.exists():
            instruction = _(
                "Open your personal link from the registration email. "
                "Assign food contributions and add directions to your home."
            )
        else:
            instruction = _(
                "You currently have no guests assigned to you. "
                "There is nothing you need to do at the moment."
            )
    message.body = f"{message.body}\n\n{instruction}"
    return message


@sensitive_variables("link")
def personal_link_message(job):
    if not job.encrypted_link:
        raise ValueError("Missing delivery copy.")
    link = Fernet(settings.LINK_DELIVERY_KEY).decrypt(bytes(job.encrypted_link)).decode()
    registration = registration_for_token(link.partition("#")[2])
    if (
        not registration
        or registration.pk != job.registration_id
        or registration.event_id != job.event_id
    ):
        raise ValueError("The link no longer matches the registration.")

    with translation.override(settings.LANGUAGE_CODE):
        subject = _("Orefta – Your personal link for %(title)s") % {"title": job.event.title}
        body = _("This link gives access to your entire registration. Keep it private.")
        cutoff = job.event.registration_cutoff()
        if registration.email_confirmed_at is None and timezone.now() < cutoff:
            deadline = job.event.to_local_time(cutoff)
            instruction = _("Open this link before %(date)s at %(time)s to enter the draw.") % {
                "date": date_format(deadline, "j. F Y"),
                "time": deadline.strftime("%H:%M"),
            }
            body = f"{instruction}\n\n{body}"
    return build_message(job, subject, f"{body}\n\n{link}")


def host_cancellation_message(job):
    host = HostRegistration.objects.filter(
        registration_id=job.registration_id, registration__event_id=job.event_id,
        registration__cancelled_at__isnull=False,
    ).first()
    if not host:
        raise ValueError("Missing cancelled host registration.")

    with translation.override(settings.LANGUAGE_CODE):
        subject = _("Orefta – Host cancellation for %(title)s") % {"title": job.event.title}
        body = _("%(name)s has cancelled their host registration.") % {
            "name": f"{host.first_name} {host.last_name}",
        }
    return build_message(job, subject, body)


def draw_failure_message(job):
    with translation.override(settings.LANGUAGE_CODE):
        if job.trigger == EmailJob.DRAW_STOPPED:
            subject = _("Orefta – Draw stopped for %(title)s")
            body = _(
                "The draw failed four times. Please check the error and restart the draw "
                "manually for event %(event_id)s."
            )
        else:
            subject = _("Orefta – Draw failed for %(title)s")
            body = _(
                "The draw for event %(event_id)s failed. Orefta will retry automatically "
                "using the saved registrations."
            )
    return build_message(job, subject % {"title": job.event.title}, body % {"event_id": job.event_id})


def build_message(job, subject, body):
    domain = parseaddr(settings.DEFAULT_FROM_EMAIL)[1].split("@")[-1]
    return EmailMessage(
        subject=subject,
        body=body,
        to=[job.recipient],
        headers={"Message-ID": f"<orefta-{job.pk}@{domain}>"},
    )


MESSAGE_BUILDERS = {
    EventPhase.TASK_ALLOCATION: registration_closed_message,
    EmailJob.HOST_DRAW: host_draw_message,
    EmailJob.PERSONAL_LINK: personal_link_message,
    EmailJob.HOST_CANCELLATION: host_cancellation_message,
    EmailJob.DRAW_FAILED: draw_failure_message,
    EmailJob.DRAW_STOPPED: draw_failure_message,
}


def ready_jobs(instant):
    return EmailJob.objects.filter(
        Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=instant),
        status=EmailJob.Status.PENDING,
        trigger__in=MESSAGE_BUILDERS,
    )


def is_temporary_failure(error):
    # SMTP reports a rejected recipient separately from other server replies.
    if isinstance(error, SMTPRecipientsRefused):
        return any(400 <= code < 500 for code, _ in error.recipients.values())
    if isinstance(error, SMTPResponseException):
        return 400 <= error.smtp_code < 500
    return isinstance(error, OSError)


@transaction.atomic
def deliver_job(job_id, instant):
    job = ready_jobs(instant).select_for_update(skip_locked=True).filter(pk=job_id).first()
    if job is None:
        return False

    job.attempts += 1
    job.last_attempt_at = instant
    job.failure_reason = ""
    job.next_attempt_at = None
    try:
        sent = MESSAGE_BUILDERS[job.trigger](job).send() == 1
    except (OSError, ValueError, InvalidToken) as error:
        sent = False
        if is_temporary_failure(error):
            if job.attempts <= len(RETRY_DELAYS):
                job.next_attempt_at = instant + RETRY_DELAYS[job.attempts - 1]
            else:
                job.failure_reason = EmailJob.FailureReason.RETRIES_EXHAUSTED
        elif isinstance(error, SMTPRecipientsRefused):
            job.failure_reason = EmailJob.FailureReason.RECIPIENT_REJECTED

    if sent:
        job.status = EmailJob.Status.SENT
        job.sent_at = instant
    elif job.next_attempt_at is None:
        job.status = EmailJob.Status.FAILED
        if not job.failure_reason:
            job.failure_reason = EmailJob.FailureReason.DELIVERY_FAILED

    if job.status != EmailJob.Status.PENDING:
        job.encrypted_link = None

    job.save(
        update_fields=[
            "attempts", "status", "sent_at", "next_attempt_at",
            "last_attempt_at", "failure_reason", "encrypted_link",
        ]
    )
    return sent


def deliver_pending_emails(instant):
    pending = ready_jobs(instant).order_by("created_at", "pk")
    return sum(deliver_job(job_id, instant) for job_id in pending.values_list("pk", flat=True))
