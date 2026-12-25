from datetime import timedelta
from email.utils import parseaddr
from smtplib import SMTPRecipientsRefused, SMTPResponseException

from django.conf import settings
from django.core.mail import EmailMessage
from django.db import transaction
from django.db.models import Q
from django.utils import translation
from django.utils.formats import date_format
from django.utils.translation import gettext as _

from .models import EmailJob, EventPhase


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

    domain = parseaddr(settings.DEFAULT_FROM_EMAIL)[1].split("@")[-1]
    return EmailMessage(
        subject=subject,
        body=body,
        to=[job.recipient],
        headers={"Message-ID": f"<orefta-{job.pk}@{domain}>"},
    )


def ready_jobs(instant):
    return EmailJob.objects.filter(
        Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=instant),
        status=EmailJob.Status.PENDING,
        trigger=EventPhase.TASK_ALLOCATION,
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
        sent = registration_closed_message(job).send() == 1
    except (OSError, ValueError) as error:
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

    job.save(
        update_fields=[
            "attempts", "status", "sent_at", "next_attempt_at",
            "last_attempt_at", "failure_reason",
        ]
    )
    return sent


def deliver_pending_emails(instant):
    pending = ready_jobs(instant).order_by("created_at", "pk")
    return sum(deliver_job(job_id, instant) for job_id in pending.values_list("pk", flat=True))
