from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from .models import Enrollment, SecurityKey


@override_settings(DEBUG=True)
class SecurityKeyTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="organizer", is_staff=True, password="test-only"
        )
        self.client.force_login(self.user)
        self.url = "/admin/security-key/"
        self.host = "localhost:8000"

    def enrollment_code(self):
        output = StringIO()
        call_command("admin_keys", self.user.username, enroll=True, stdout=output)
        return output.getvalue().split()[-1]

    def register(self, code):
        self.client.get(self.url, HTTP_HOST=self.host)
        return self.client.post(
            self.url, {"code": code, "credential": "{}"}, HTTP_HOST=self.host
        )

    @patch("security.views.verify_registration_response")
    def test_enrollment_requires_a_fresh_single_use_code(self, verify):
        verify.return_value = SimpleNamespace(
            credential_id=b"first", credential_public_key=b"public", sign_count=0
        )
        code = self.enrollment_code()
        self.assertEqual(self.register("wrong").status_code, 200)
        verify.assert_not_called()
        self.assertEqual(self.register(code).status_code, 302)
        self.assertFalse(Enrollment.objects.exists())
        self.assertEqual(SecurityKey.objects.get().user, self.user)
        self.assertNotIn("verified_key_id", self.client.session)

        self.client.get(self.url + "?enroll=1", HTTP_HOST=self.host)
        self.client.post(
            self.url + "?enroll=1",
            {"code": code, "credential": "{}"},
            HTTP_HOST=self.host,
        )
        verify.assert_called_once()

    @patch("security.views.verify_registration_response")
    def test_expired_code_is_rejected(self, verify):
        code = self.enrollment_code()
        Enrollment.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.register(code).status_code, 200)
        verify.assert_not_called()

    def test_registration_leaves_the_authenticator_choice_to_the_browser(self):
        response = self.client.get(self.url, HTTP_HOST=self.host)
        selection = response.context["options"]["authenticatorSelection"]
        self.assertNotIn("authenticatorAttachment", selection)
        self.assertEqual(selection["residentKey"], "preferred")
        self.assertFalse(selection["requireResidentKey"])
        self.assertEqual(selection["userVerification"], "preferred")

    def test_wrong_origin_cannot_start_enrollment(self):
        response = self.client.get(self.url, HTTP_HOST="127.0.0.1:8000")
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("key_challenge", self.client.session)

    def test_invalid_credential_cannot_grant_access(self):
        SecurityKey.objects.create(
            user=self.user, credential_id=b"first", public_key=b"public", sign_count=0
        )
        self.client.get(self.url, HTTP_HOST=self.host)
        response = self.client.post(self.url, {"credential": "{}"}, HTTP_HOST=self.host)
        self.assertContains(response, "Der Sicherheitsschlüssel konnte nicht bestätigt werden.")
        self.assertNotIn("verified_key_id", self.client.session)

    def test_removal_revokes_only_the_selected_key_and_its_access(self):
        first = SecurityKey.objects.create(
            user=self.user, credential_id=b"first", public_key=b"public", sign_count=0
        )
        second = SecurityKey.objects.create(
            user=self.user, credential_id=b"second", public_key=b"public", sign_count=0
        )
        session = self.client.session
        session["verified_key_id"] = first.pk
        session.save()
        self.assertEqual(self.client.get("/admin/").status_code, 200)

        with self.assertRaises(CommandError):
            call_command("admin_keys", self.user.username, delete=999999, stdout=StringIO())
        call_command("admin_keys", self.user.username, delete=first.pk, stdout=StringIO())
        self.assertFalse(SecurityKey.objects.filter(pk=first.pk).exists())
        self.assertTrue(SecurityKey.objects.filter(pk=second.pk).exists())
        self.assertEqual(self.client.get("/admin/").status_code, 302)

    @override_settings(DEBUG=False)
    def test_removal_is_disabled_outside_development(self):
        key = SecurityKey.objects.create(
            user=self.user, credential_id=b"first", public_key=b"public", sign_count=0
        )
        with self.assertRaises(CommandError):
            call_command("admin_keys", self.user.username, delete=key.pk, stdout=StringIO())
        self.assertTrue(SecurityKey.objects.filter(pk=key.pk).exists())
