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
