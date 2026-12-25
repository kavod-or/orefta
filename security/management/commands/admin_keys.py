import secrets
from datetime import timedelta
from hashlib import sha256

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from security.models import Enrollment, SecurityKey


class Command(BaseCommand):
    help = "List an administrator's keys, authorize enrollment, or remove a local test key."

    def add_arguments(self, parser):
        parser.add_argument("username")
        action = parser.add_mutually_exclusive_group()
        action.add_argument("--enroll", action="store_true")
        action.add_argument("--delete", type=int, metavar="KEY_ID")

    def handle(self, username, enroll, delete, **options):
        user = get_user_model().objects.filter(username=username, is_staff=True).first()
        if user is None:
            raise CommandError("Staff account not found.")

        keys = SecurityKey.objects.filter(user=user)
        if enroll:
            if not user.is_active or not user.has_usable_password():
                raise CommandError("The administrator needs an active account and password.")
            code = secrets.token_urlsafe(24)
            Enrollment.objects.update_or_create(
                user=user,
                defaults={
                    "code_hash": sha256(code.encode()).hexdigest(),
                    "expires_at": timezone.now() + timedelta(minutes=10),
                },
            )
            self.stdout.write(f"Single-use enrollment code (10 minutes): {code}")
        elif delete is not None:
            if not settings.DEBUG or settings.WEBAUTHN_ORIGIN != "http://localhost:8000":
                raise CommandError("Test key removal is only available in local development.")
            key = keys.filter(pk=delete).first()
            if key is None:
                raise CommandError("No matching key for this account.")
            key.delete()
            self.stdout.write(f"Removed local registration {delete}.")
        else:
            for key in keys.order_by("pk"):
                self.stdout.write(f"{key.pk}  {key.created_at.isoformat()}")
            if not keys.exists():
                self.stdout.write("No keys registered.")
