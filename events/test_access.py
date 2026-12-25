from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from unittest.mock import patch
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.sessions.backends.db import SessionStore
from django.test import Client, TestCase

from .access import COOKIE_NAME
from .models import Registration
from .personal_links import issue_personal_link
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
        return client.post("/zugang/", {"token": token}, secure=True)

    def session_for(self, client):
        return SessionStore(session_key=client.cookies[COOKIE_NAME].value)

    def test_two_devices_get_distinct_secure_sessions_for_the_same_link(self):
        devices = [Client(), Client()]
        for device in devices:
            response = self.open_link(device, self.first_token)
            self.assertRedirects(response, "/anmeldung/", fetch_redirect_response=False)
            cookie = response.cookies[COOKIE_NAME]
            self.assertTrue(cookie["secure"])
            self.assertTrue(cookie["httponly"])
            self.assertEqual(cookie["samesite"], "Lax")
            self.assertNotIn(self.first_token, cookie.value)
            self.assertEqual(self.session_for(device)["link_id"], self.first.personallink.pk)
            self.assertContains(device.get("/anmeldung/", secure=True), self.event.title)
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
        self.assertContains(other_client.get("/anmeldung/", secure=True), other_event.title)

        response = self.client.get(
            "/anmeldung/", {"registration_id": self.second.pk}, secure=True
        )
        self.assertNotContains(response, other_event.title, status_code=403)
        response = self.client.get(f"/anmeldung/{self.second.pk}/", secure=True)
        self.assertNotContains(response, other_event.title, status_code=404)

        response = self.client.get("/anmeldung/", secure=True)
        self.assertContains(response, self.event.title)
        self.assertNotContains(response, other_event.title)

    def test_switch_requires_confirmation_and_cancel_keeps_the_current_registration(self):
        self.open_link(self.client, self.first_token)
        response = self.open_link(self.client, self.second_token)
        self.assertContains(response, "Zu einer anderen Anmeldung wechseln?")
        self.assertNotContains(response, self.second_token)
        self.assertEqual(self.session_for(self.client)["link_id"], self.first.personallink.pk)
        choice = {"switch_id": response.context["switch_id"], "choice": "cancel"}
        self.client.post("/zugang/", choice, secure=True)
        self.assertEqual(self.session_for(self.client)["link_id"], self.first.personallink.pk)
        choice["choice"] = "switch"
        self.assertEqual(self.client.post("/zugang/", choice, secure=True).status_code, 403)

    def test_confirm_switch_rotates_the_session_and_rejects_stale_confirmation(self):
        self.open_link(self.client, self.first_token)
        previous = self.session_for(self.client)
        stale = self.open_link(self.client, self.second_token)
        current = self.open_link(self.client, self.second_token)
        choice = {"switch_id": stale.context["switch_id"], "choice": "switch"}
        self.assertEqual(self.client.post("/zugang/", choice, secure=True).status_code, 403)
        choice["switch_id"] = current.context["switch_id"]
        response = self.client.post("/zugang/", choice, secure=True)
        self.assertRedirects(response, "/anmeldung/", fetch_redirect_response=False)
        self.assertEqual(self.session_for(self.client)["link_id"], self.second.personallink.pk)
        self.assertFalse(previous.exists(previous.session_key))

    def test_invalid_token_does_not_replace_an_existing_session(self):
        self.assertEqual(self.client.get("/anmeldung/").status_code, 403)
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
        response = client.get("/zugang/", secure=True)
        self.assertContains(response, "events/access.js")
        self.assertEqual(self.open_link(client, self.first_token).status_code, 403)
        response = client.post(
            "/zugang/",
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
        self.assertEqual(restarted.get("/anmeldung/", secure=True).status_code, 200)
        self.clock.return_value = cutoff
        self.assertEqual(restarted.get("/anmeldung/", secure=True).status_code, 403)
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
        self.assertEqual(self.client.post("/zugang/", choice, secure=True).status_code, 403)
        self.assertEqual(self.session_for(self.client)["link_id"], self.first.personallink.pk)

    def test_existing_session_respects_an_earlier_cutoff_after_rescheduling(self):
        self.open_link(self.client, self.first_token)
        self.event.starts_at -= timedelta(days=1)
        self.event.save()
        self.clock.return_value = self.event.access_expires_at
        self.assertEqual(self.client.get("/anmeldung/", secure=True).status_code, 403)
