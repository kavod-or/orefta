from datetime import UTC, datetime
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from .models import CompletedDeadline, EventPhase
from .test_worker import create_event


class SignupTests(TestCase):
    def setUp(self):
        self.clock = self.enterContext(patch("django.utils.timezone.now"))
        self.clock.return_value = datetime(2027, 11, 1, tzinfo=UTC)
        self.event = create_event()
        self.landing = reverse("event_landing", args=[self.event.pk])

    def test_single_event_opens_role_selection_and_both_contact_forms(self):
        for url in (reverse("home"), self.landing):
            response = self.client.get(url)
            self.assertContains(response, self.event.title)
            self.assertContains(response, "24. Dezember 2027, 18:00")
            self.assertContains(response, "1. Dezember 2027, 18:00")
            for route, label, title in (
                ("host_signup", "Ich möchte Gäste einladen", "Gäste einladen"),
                ("guest_signup", "Ich möchte zu Gast sein", "Als Gast anmelden"),
            ):
                target = reverse(route, args=[self.event.pk])
                self.assertContains(response, f'href="{target}">{label}</a>')
                form = self.client.get(target)
                self.assertContains(form, f"<h1>{title}</h1>")
                self.assertContains(form, self.event.title)
                self.assertContains(form, 'name="email"')
                self.assertContains(form, f'href="{self.landing}"')

    def test_multiple_open_events_offer_choices_and_direct_link_skips_list(self):
        other = create_event()
        other.title = "Advent"
        other.time_zone = "America/New_York"
        other.save()
        response = self.client.get(reverse("home"))
        self.assertContains(response, "Wähle eine Feier")
        self.assertContains(response, "24. Dezember 2027, 12:00")
        for event in (self.event, other):
            url = reverse("event_landing", args=[event.pk])
            self.assertContains(response, f'href="{url}">{event.title}</a>')
        self.assertNotContains(self.client.get(self.landing), other.title)

    def test_closed_event_is_hidden_and_direct_links_do_not_show_forms(self):
        self.clock.return_value = self.event.registration_deadline
        self.assertNotContains(self.client.get(reverse("home")), self.event.title)
        for route in ("event_landing", "host_signup", "guest_signup"):
            response = self.client.get(reverse(route, args=[self.event.pk]))
            self.assertContains(response, "Die Anmeldung für diese Feier ist geschlossen.")
            self.assertNotContains(response, "<form")

    def test_completed_deadline_keeps_event_closed_after_rescheduling(self):
        CompletedDeadline.objects.create(
            event=self.event, phase=EventPhase.TASK_ALLOCATION,
            scheduled_at=self.event.registration_deadline,
        )
        self.clock.return_value = self.event.registration_deadline
        self.event.registration_deadline = self.event.task_deadline
        self.event.save()
        self.assertNotContains(self.client.get(reverse("home")), self.event.title)
        self.assertContains(self.client.get(self.landing), "geschlossen")
