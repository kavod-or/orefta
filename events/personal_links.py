import secrets
from hashlib import sha256

from cryptography.fernet import Fernet
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import EmailJob, PersonalLink


def issue_personal_link(registration, origin):
    """Build the link using the configured public origin, never a request header."""
    token = secrets.token_urlsafe(32)
    PersonalLink.objects.create(
        registration=registration,
        token_hash=sha256(token.encode()).hexdigest(),
    )
    return f"{origin.rstrip('/')}/zugang/#{token}"


def active_link(**lookup):
    link = PersonalLink.objects.select_related("registration__event").filter(**lookup).first()
    if link and link.is_active():
        return link
    return None


def revoke_link(link):
    PersonalLink.objects.filter(pk=link.pk, revoked_at__isnull=True).update(
        revoked_at=timezone.now()
    )


def link_for_token(token):
    return active_link(token_hash=sha256(token.encode()).hexdigest())


def registration_for_token(token):
    link = link_for_token(token)
    return link.registration if link else None


@transaction.atomic
def queue_personal_link(registration, recipient, origin):
    link = issue_personal_link(registration, origin)
    return EmailJob.objects.create(
        event=registration.event,
        recipient=recipient,
        trigger=EmailJob.PERSONAL_LINK,
        registration_id=registration.pk,
        encrypted_link=Fernet(settings.LINK_DELIVERY_KEY).encrypt(link.encode()),
    )
