from email.utils import parseaddr

from django.conf import settings
from django.core.mail import EmailMessage
from django.db import transaction
from django.utils import timezone, translation
from django.utils.formats import date_format
from django.utils.translation import gettext as _

from .models import EmailJob, EventPhase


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


@transaction.atomic
def deliver_job(job_id):
    job = (
        EmailJob.objects.select_for_update(skip_locked=True)
        .filter(pk=job_id, status=EmailJob.Status.PENDING)
        .first()
    )
    if job is None:
        return False

    job.attempts += 1
    try:
        sent = registration_closed_message(job).send()
    except (OSError, ValueError):
        sent = 0

    if sent == 1:
        job.status = EmailJob.Status.SENT
        job.sent_at = timezone.now()
    else:
        job.status = EmailJob.Status.FAILED
    job.save(update_fields=["attempts", "status", "sent_at"])
    return sent == 1


def deliver_pending_emails():
    pending = EmailJob.objects.filter(
        status=EmailJob.Status.PENDING, trigger=EventPhase.TASK_ALLOCATION
    ).order_by("created_at", "pk")
    return sum(deliver_job(job_id) for job_id in pending.values_list("pk", flat=True))
