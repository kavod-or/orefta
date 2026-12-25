import secrets
from hashlib import sha256

from cryptography.fernet import Fernet
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from .models import EmailJob, PersonalLink


@sensitive_variables("token")
def issue_personal_link(registration, origin):
    """Build the link using the configured public origin, never a request header."""
    token = secrets.token_urlsafe(32)
    PersonalLink.objects.create(
        registration=registration,
        token_hash=sha256(token.encode()).hexdigest(),
    )
    return f"{origin.rstrip('/')}/access/#{token}"


def active_link(**lookup):
    link = PersonalLink.objects.select_related("registration__event").filter(**lookup).first()
    if link and link.is_active():
        return link
    return None


def revoke_link(link):
    PersonalLink.objects.filter(pk=link.pk, revoked_at__isnull=True).update(
        revoked_at=timezone.now()
    )


@sensitive_variables("token")
def link_for_token(token):
    return active_link(token_hash=sha256(token.encode()).hexdigest())


@sensitive_variables("token")
def registration_for_token(token):
    link = link_for_token(token)
    return link.registration if link else None


@transaction.atomic
@sensitive_variables("link")
def queue_personal_link(registration, recipient, origin):
    link = issue_personal_link(registration, origin)
    return EmailJob.objects.create(
        event=registration.event,
        recipient=recipient,
        trigger=EmailJob.PERSONAL_LINK,
        registration_id=registration.pk,
        encrypted_link=Fernet(settings.LINK_DELIVERY_KEY).encrypt(link.encode()),
    )


def replacement_recipient(link):
    if not link.revoked_at or timezone.now() >= link.registration.event.access_expires_at:
        return None
    job = EmailJob.objects.filter(
        registration_id=link.registration_id,
        event_id=link.registration.event_id,
        trigger=EmailJob.PERSONAL_LINK,
    ).order_by("-created_at", "-pk").first()
    if not job:
        return None
    try:
        validate_email(job.recipient)
    except ValidationError:
        return None
    return job


@transaction.atomic
def replace_link(link_id, confirmed_job_id):
    link = PersonalLink.objects.select_for_update().filter(pk=link_id).first()
    if not link:
        return False
    job = replacement_recipient(link)
    if not job or str(job.pk) != confirmed_job_id:
        return False

    # A new row keeps every session pointing to the old link invalid.
    registration = link.registration
    link.delete()
    queue_personal_link(registration, job.recipient, settings.PUBLIC_ORIGIN)
    return True
