from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from unittest.mock import patch
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.sessions.backends.db import SessionStore
from django.core import mail
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.views.debug import ExceptionReporter

from security.models import SecurityKey

from .access import COOKIE_NAME
from .models import CompletedDeadline, EmailJob, EventPhase, Registration
from .personal_links import issue_personal_link, queue_personal_link, replace_link, revoke_link
from .email_delivery import deliver_pending_emails
from .test_worker import create_event


class AccessTests(TestCase):
    def setUp(self):
        self.clock = self.enterContext(patch("django.utils.timezone.now"))
        self.clock.return_value = datetime(2027, 12, 1, tzinfo=UTC)
        self.event = create_event()
        self.first = Registration.objects.create(event=self.event)
        self.second = Registration.objects.create(event=self.event)
        self.first_token = self.token_for(self.first)
        self.second_token = self.token_for(self.second)

    def token_for(self, registration):
        return urlsplit(issue_personal_link(registration, "https://example.org")).fragment

    def open_link(self, client, token):
        return client.post("/access/", {"token": token}, secure=True)

    def session_for(self, client):
        return SessionStore(session_key=client.cookies[COOKIE_NAME].value)

    def test_previous_personal_links_redirect_to_the_english_access_url(self):
        self.assertRedirects(self.client.get("/zugang/"), "/access/")

    def test_two_devices_get_distinct_secure_sessions_for_the_same_link(self):
        devices = [Client(), Client()]
        for device in devices:
            response = self.open_link(device, self.first_token)
            self.assertRedirects(response, "/registration/", fetch_redirect_response=False)
            cookie = response.cookies[COOKIE_NAME]
            self.assertTrue(cookie["secure"])
            self.assertTrue(cookie["httponly"])
            self.assertEqual(cookie["samesite"], "Lax")
            self.assertNotIn(self.first_token, cookie.value)
            self.assertEqual(self.session_for(device)["link_id"], self.first.personallink.pk)
            self.assertContains(device.get("/registration/", secure=True), self.event.title)
        self.assertNotEqual(devices[0].cookies[COOKIE_NAME], devices[1].cookies[COOKIE_NAME])

    def test_session_denies_direct_requests_for_another_registration(self):
        other_event = create_event()
        other_event.title = "Another celebration"
        other_event.save()
        self.second.event = other_event
        self.second.save()

        self.open_link(self.client, self.first_token)
        other_client = Client()
        self.open_link(other_client, self.second_token)
        self.assertContains(other_client.get("/registration/", secure=True), other_event.title)

        response = self.client.get(
            "/registration/", {"registration_id": self.second.pk}, secure=True
        )
        self.assertNotContains(response, other_event.title, status_code=403)
        response = self.client.get(f"/registration/{self.second.pk}/", secure=True)
        self.assertNotContains(response, other_event.title, status_code=404)

        response = self.client.get("/registration/", secure=True)
        self.assertContains(response, self.event.title)
        self.assertNotContains(response, other_event.title)

    def test_switch_requires_confirmation_and_cancel_keeps_the_current_registration(self):
        self.open_link(self.client, self.first_token)
        response = self.open_link(self.client, self.second_token)
        self.assertContains(response, "Zu einer anderen Anmeldung wechseln?")
        self.assertNotContains(response, self.second_token)
        self.assertEqual(self.session_for(self.client)["link_id"], self.first.personallink.pk)
        choice = {"switch_id": response.context["switch_id"], "choice": "cancel"}
        self.client.post("/access/", choice, secure=True)
        self.assertEqual(self.session_for(self.client)["link_id"], self.first.personallink.pk)
        choice["choice"] = "switch"
        self.assertEqual(self.client.post("/access/", choice, secure=True).status_code, 403)

    def test_confirm_switch_rotates_the_session_and_rejects_stale_confirmation(self):
        self.open_link(self.client, self.first_token)
        previous = self.session_for(self.client)
        stale = self.open_link(self.client, self.second_token)
        current = self.open_link(self.client, self.second_token)
        choice = {"switch_id": stale.context["switch_id"], "choice": "switch"}
        self.assertEqual(self.client.post("/access/", choice, secure=True).status_code, 403)
        choice["switch_id"] = current.context["switch_id"]
        response = self.client.post("/access/", choice, secure=True)
        self.assertRedirects(response, "/registration/", fetch_redirect_response=False)
        self.assertEqual(self.session_for(self.client)["link_id"], self.second.personallink.pk)
        self.assertFalse(previous.exists(previous.session_key))

    def test_invalid_token_does_not_replace_an_existing_session(self):
        self.assertEqual(self.client.get("/registration/").status_code, 403)
        self.open_link(self.client, self.first_token)
        response = self.open_link(self.client, self.first_token + "x")
        self.assertContains(response, "Dieser Link ist ungültig.", status_code=403)
        self.assertEqual(self.session_for(self.client)["link_id"], self.first.personallink.pk)

    def test_same_link_opens_without_a_prompt_and_preserves_the_admin_session(self):
        session = self.client.session
        session["verified_key_id"] = 42
        session.save()
        self.open_link(self.client, self.first_token)
        response = self.open_link(self.client, self.first_token)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.session["verified_key_id"], 42)
        self.assertEqual(self.client.cookies[settings.SESSION_COOKIE_NAME].value, session.session_key)

    def test_exchange_requires_csrf_protection(self):
        client = Client(enforce_csrf_checks=True)
        response = client.get("/access/", secure=True)
        self.assertContains(response, "events/access.js")
        self.assertEqual(response.headers["Referrer-Policy"], "same-origin")
        self.assertContains(response, '<meta name="referrer" content="same-origin">')
        self.assertEqual(self.open_link(client, self.first_token).status_code, 403)
        response = client.post(
            "/access/",
            {"token": self.first_token, "csrfmiddlewaretoken": client.cookies["csrftoken"].value},
            secure=True,
            HTTP_ORIGIN="https://testserver",
        )
        self.assertEqual(response.status_code, 302)

    def test_persistent_cookie_and_link_expire_at_the_local_cutoff(self):
        cutoff = datetime(2027, 12, 25, 22, 59, tzinfo=UTC)
        self.clock.return_value = cutoff - timedelta(seconds=1)
        response = self.open_link(self.client, self.first_token)
        cookie = response.cookies[COOKIE_NAME]
        self.assertEqual(parsedate_to_datetime(cookie["expires"]), cutoff)
        self.assertEqual(self.session_for(self.client).get_expiry_date(), cutoff)

        restarted = Client()
        restarted.cookies[COOKIE_NAME] = cookie.value
        self.assertEqual(restarted.get("/registration/", secure=True).status_code, 200)
        self.clock.return_value = cutoff
        self.assertEqual(restarted.get("/registration/", secure=True).status_code, 403)
        self.assertEqual(self.open_link(Client(), self.first_token).status_code, 403)

    def test_cutoff_uses_local_calendar_date_and_offset_after_clock_change(self):
        self.event.starts_at = datetime(2027, 3, 26, 23, 30, tzinfo=UTC)
        self.assertEqual(
            self.event.access_expires_at, datetime(2027, 3, 28, 21, 59, tzinfo=UTC)
        )

    def test_switch_confirmation_rechecks_the_target_event_cutoff(self):
        self.event.starts_at += timedelta(days=1)
        self.event.save()
        earlier = create_event()
        self.second.event = earlier
        self.second.save()
        self.open_link(self.client, self.first_token)
        response = self.open_link(self.client, self.second_token)
        self.clock.return_value = earlier.access_expires_at
        choice = {"switch_id": response.context["switch_id"], "choice": "switch"}
        self.assertEqual(self.client.post("/access/", choice, secure=True).status_code, 403)
        self.assertEqual(self.session_for(self.client)["link_id"], self.first.personallink.pk)

    def test_existing_session_respects_an_earlier_cutoff_after_rescheduling(self):
        self.open_link(self.client, self.first_token)
        self.event.starts_at -= timedelta(days=1)
        self.event.save()
        self.clock.return_value = self.event.access_expires_at
        self.assertEqual(self.client.get("/registration/", secure=True).status_code, 403)

    def link_admin(self, can_revoke=True):
        staff = get_user_model().objects.create_user(username="organizer", is_staff=True)
        permissions = ["view_personallink"]
        if can_revoke:
            permissions.extend(["revoke_personallink", "replace_personallink"])
        staff.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="events", codename__in=permissions
        ))
        client = Client(enforce_csrf_checks=True)
        client.force_login(staff)
        key = SecurityKey.objects.create(
            user=staff, credential_id=b"test", public_key=b"test", sign_count=0
        )
        session = client.session
        session["verified_key_id"] = key.pk
        session.save()
        return client

    def test_admin_confirms_revocation_for_one_link_and_both_devices_lose_access(self):
        admin = self.link_admin()
        link = self.first.personallink
        listing = reverse("admin:events_personallink_changelist")
        url = reverse("admin:events_personallink_revoke", args=[link.pk])
        devices = [Client(), Client()]
        for device in devices:
            self.open_link(device, self.first_token)
            self.assertEqual(device.get("/registration/", secure=True).status_code, 200)
        self.open_link(self.client, self.second_token)

        response = admin.get(listing)
        self.assertContains(response, self.event.title)
        self.assertContains(response, "Anmeldungs-ID")
        self.assertContains(response, "Aktiv")
        self.assertContains(response, url)
        self.assertNotContains(response, link.token_hash)
        self.assertNotContains(response, self.first_token)
        confirmation = admin.get(url)
        self.assertContains(confirmation, "Diesen Link sperren")
        self.assertContains(confirmation, "Abbrechen")
        link.refresh_from_db()
        self.assertIsNone(link.revoked_at)
        self.assertEqual(admin.post(url).status_code, 403)

        data = {"csrfmiddlewaretoken": admin.cookies["csrftoken"].value}
        self.assertRedirects(admin.post(url, data), listing)
        self.assertContains(admin.get(listing), "Gesperrt")
        self.assertNotContains(admin.get(listing), url)
        for device in devices:
            self.assertEqual(device.get("/registration/", secure=True).status_code, 403)
        self.assertEqual(self.open_link(Client(), self.first_token).status_code, 403)
        self.assertEqual(self.client.get("/registration/", secure=True).status_code, 200)
        self.assertTrue(Registration.objects.filter(pk=self.first.pk).exists())

    def test_link_viewer_cannot_revoke_or_edit_a_link(self):
        viewer = self.link_admin(can_revoke=False)
        listing = reverse("admin:events_personallink_changelist")
        args = [self.first.personallink.pk]
        url = reverse("admin:events_personallink_revoke", args=args)
        self.assertNotContains(viewer.get(listing), url)
        self.assertEqual(viewer.get(url).status_code, 403)
        data = {"csrfmiddlewaretoken": viewer.cookies["csrftoken"].value}
        self.assertEqual(viewer.post(url, data).status_code, 403)
        change = reverse("admin:events_personallink_change", args=args)
        self.assertEqual(viewer.post(change, data).status_code, 403)

    def test_revocation_blocks_pending_switch_and_queued_delivery(self):
        admin = self.link_admin()
        target = Registration.objects.create(event=self.event)
        job = queue_personal_link(target, "guest@example.org", "https://example.org")
        self.open_link(self.client, self.first_token)
        pending = self.open_link(self.client, self.second_token)
        for link in (self.second.personallink, target.personallink):
            url = reverse("admin:events_personallink_revoke", args=[link.pk])
            admin.get(url)
            admin.post(url, {"csrfmiddlewaretoken": admin.cookies["csrftoken"].value})
        choice = {"switch_id": pending.context["switch_id"], "choice": "switch"}
        self.assertEqual(self.client.post("/access/", choice, secure=True).status_code, 403)
        self.assertEqual(self.session_for(self.client)["link_id"], self.first.personallink.pk)
        deliver_pending_emails(self.clock.return_value)
        job.refresh_from_db()
        self.assertEqual(job.status, EmailJob.Status.FAILED)
        self.assertIsNone(job.encrypted_link)

    def previous_delivery(self, recipient):
        return EmailJob.objects.create(
            event=self.event, registration_id=self.first.pk,
            trigger=EmailJob.PERSONAL_LINK, recipient=recipient, status=EmailJob.Status.SENT,
        )

    @override_settings(PUBLIC_ORIGIN="https://orefta.example.org")
    def test_replacement_uses_latest_recipient_once_and_keeps_old_sessions_blocked(self):
        admin = self.link_admin()
        self.previous_delivery("old@example.org")
        job = self.previous_delivery("latest@example.org")
        self.open_link(self.client, self.first_token)
        link = self.first.personallink
        revoke_link(link)
        url = reverse("admin:events_personallink_replace", args=[link.pk])
        listing = reverse("admin:events_personallink_changelist")
        self.assertContains(admin.get(listing), url)
        response = admin.get(url)
        self.assertContains(response, job.recipient)
        self.assertNotContains(response, "old@example.org")
        data = {
            "csrfmiddlewaretoken": admin.cookies["csrftoken"].value,
            "job_id": job.pk, "recipient": "other@example.org",
        }
        self.assertRedirects(admin.post(url, data), listing)
        self.assertEqual(admin.post(url, data).status_code, 404)
        self.assertEqual(deliver_pending_emails(self.clock.return_value), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [job.recipient])
        replacement = urlsplit(mail.outbox[0].body.splitlines()[-1])
        self.assertEqual(replacement.geturl().split("#")[0], "https://orefta.example.org/access/")
        self.assertEqual(self.client.get("/registration/", secure=True).status_code, 403)
        self.assertEqual(self.open_link(Client(), self.first_token).status_code, 403)
        self.assertEqual(self.open_link(self.client, replacement.fragment).status_code, 302)
        self.assertContains(self.client.get("/registration/", secure=True), self.event.title)

    def test_missing_or_changed_recipient_prevents_replacement(self):
        admin = self.link_admin()
        link = self.first.personallink
        revoke_link(link)
        url = reverse("admin:events_personallink_replace", args=[link.pk])
        self.assertNotContains(admin.get(url), 'name="job_id"')
        job = self.previous_delivery("guest@example.org")
        self.assertContains(admin.get(url), job.recipient)
        self.previous_delivery("")
        self.assertNotContains(admin.get(url), 'name="job_id"')
        data = {"csrfmiddlewaretoken": admin.cookies["csrftoken"].value, "job_id": job.pk}
        self.assertEqual(admin.post(url, data).status_code, 403)
        self.assertFalse(EmailJob.objects.filter(status=EmailJob.Status.PENDING).exists())

    def test_failed_queue_write_preserves_revoked_link(self):
        job = self.previous_delivery("guest@example.org")
        link = self.first.personallink
        self.assertFalse(replace_link(link.pk, str(job.pk)))
        revoke_link(link)
        with patch("events.personal_links.EmailJob.objects.create", side_effect=ValueError):
            with self.assertRaises(ValueError):
                replace_link(link.pk, str(job.pk))
        link.refresh_from_db()
        self.assertIsNotNone(link.revoked_at)

    def test_token_is_absent_from_logs_errors_and_redirects(self):
        token = self.first_token
        with self.assertLogs("django.request", level="WARNING") as logs:
            invalid = self.open_link(Client(), token + "invalid")
            denied = self.open_link(Client(enforce_csrf_checks=True), token)
            success = self.open_link(self.client, token)
        self.assertEqual(invalid.status_code, 403)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(success.status_code, 302)
        for response in (invalid, denied, success):
            self.assertNotContains(response, token, status_code=response.status_code)
            self.assertNotIn(token, str(response.headers))
        self.assertNotIn(token, "".join(logs.output))

    def test_token_is_hidden_in_exception_reports_even_in_local_debug_mode(self):
        for debug in (True, False):
            with self.subTest(debug=debug), override_settings(DEBUG=debug):
                client = Client(raise_request_exception=False)
                with patch("events.personal_links.active_link", side_effect=RuntimeError):
                    with self.assertLogs("django.request", level="ERROR") as logs:
                        response = self.open_link(client, self.first_token)
                self.assertEqual(response.status_code, 500)
                reporter = ExceptionReporter(response.wsgi_request, *response.exc_info)
                self.assertNotIn(self.first_token, "".join(logs.output))
                self.assertFalse(self.first_token in reporter.get_traceback_text())
                self.assertFalse(self.first_token in response.content.decode())

    def test_only_confirmed_registrations_for_this_event_qualify_for_the_draw(self):
        other = Registration.objects.create(event=create_event())
        self.open_link(Client(), self.token_for(other))
        self.assertFalse(Registration.objects.eligible_for_draw(self.event).exists())

        first_open = self.event.registration_deadline - timedelta(seconds=1)
        self.clock.return_value = first_open
        self.open_link(self.client, self.first_token)
        self.clock.return_value = self.event.registration_deadline
        self.open_link(Client(), self.first_token)
        self.assertEqual(self.open_link(Client(), self.second_token).status_code, 302)
        self.first.refresh_from_db()
        self.second.refresh_from_db()
        self.assertEqual(self.first.email_confirmed_at, first_open)
        self.assertIsNone(self.second.email_confirmed_at)
        self.assertCountEqual(Registration.objects.eligible_for_draw(self.event), [self.first])

    def test_invalid_link_and_cancelled_switch_do_not_confirm_email(self):
        self.open_link(self.client, self.first_token + "invalid")
        self.open_link(self.client, self.second_token)
        response = self.open_link(self.client, self.first_token)
        choice = {"switch_id": response.context["switch_id"], "choice": "cancel"}
        self.client.post("/access/", choice, secure=True)
        self.assertCountEqual(Registration.objects.eligible_for_draw(self.event), [self.second])

    def test_rescheduling_a_completed_deadline_cannot_reopen_confirmation(self):
        CompletedDeadline.objects.create(
            event=self.event, phase=EventPhase.TASK_ALLOCATION,
            scheduled_at=self.event.registration_deadline,
        )
        self.clock.return_value = self.event.registration_deadline + timedelta(hours=1)
        self.event.registration_deadline += timedelta(days=1)
        self.event.save()
        self.open_link(self.client, self.first_token)
        self.assertFalse(Registration.objects.eligible_for_draw(self.event).exists())

    def test_personal_link_email_explains_the_confirmation_deadline(self):
        registration = Registration.objects.create(event=self.event)
        queue_personal_link(registration, "contact@example.org", "https://example.org")
        deliver_pending_emails(self.clock.return_value)
        self.assertIn("1. Dezember 2027 um 18:00", mail.outbox[0].body)
        self.assertIn("Auslosung", mail.outbox[0].body)
        self.assertFalse(Registration.objects.eligible_for_draw(self.event).exists())
