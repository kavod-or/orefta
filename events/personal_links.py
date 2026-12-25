import secrets
from hashlib import sha256

from .models import PersonalLink


def issue_personal_link(registration, origin):
    """Build the link using the configured public origin, never a request header."""
    token = secrets.token_urlsafe(32)
    PersonalLink.objects.create(
        registration=registration,
        token_hash=sha256(token.encode()).hexdigest(),
    )
    return f"{origin.rstrip('/')}/zugang/#{token}"


def registration_for_token(token):
    link = PersonalLink.objects.select_related("registration").filter(
        token_hash=sha256(token.encode()).hexdigest()
    ).first()
    return link.registration if link else None
