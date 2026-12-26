from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from unittest.mock import patch

from django.core import mail
from django.db import DatabaseError, connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from .email_delivery import deliver_pending_emails
from .models import (
    CompletedDeadline, EmailJob, Event, EventPhase, GroupMember, GuestRegistration, HostRegistration,
    PersonalLink, Registration, Travel,
)
from .personal_links import registration_for_token
from .test_worker import create_event


class SignupTests(TestCase):
    def setUp(self):
        self.clock = self.enterContext(patch("django.utils.timezone.now"))
        self.clock.return_value = datetime(2027, 11, 1, tzinfo=UTC)
        self.event = create_event()
        self.landing = reverse("event_landing", args=[self.event.public_id])

    def assert_personal_link_queued(self, contact):
        job = EmailJob.objects.get()
        self.assertEqual(job.registration, contact.registration)
        self.assertEqual(job.event, self.event)
        self.assertEqual(job.recipient, contact.email)
        self.assertEqual(job.trigger, EmailJob.PERSONAL_LINK)
        self.assertEqual(job.status, EmailJob.Status.PENDING)
        self.assertTrue(job.encrypted_link)
        self.assertEqual(PersonalLink.objects.get().registration, contact.registration)
        self.assertFalse(mail.outbox)

    def test_english_urls_use_random_public_ids_only(self):
        other = create_event()
        self.assertEqual(self.event.public_id.version, 4)
        self.assertNotEqual(other.public_id, self.event.public_id)
        self.assertEqual(self.landing, f"/event/{self.event.public_id}/")
        for route, suffix in (("host_signup", "host/"), ("guest_signup", "guest/")):
            self.assertEqual(reverse(route, args=[self.event.public_id]), self.landing + suffix)
        for url in (f"/feier/{self.event.pk}/", f"/event/{self.event.pk}/", "/event/2/host/"):
            self.assertEqual(self.client.get(url).status_code, 404)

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
                target = reverse(route, args=[self.event.public_id])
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
            url = reverse("event_landing", args=[event.public_id])
            self.assertContains(response, f'href="{url}">{event.title}</a>')
        self.assertNotContains(self.client.get(self.landing), other.title)

    def test_closed_event_is_hidden_and_direct_links_do_not_show_forms(self):
        self.clock.return_value = self.event.registration_deadline
        self.assertNotContains(self.client.get(reverse("home")), self.event.title)
        for route in ("event_landing", "host_signup", "guest_signup"):
            response = self.client.get(reverse(route, args=[self.event.public_id]))
            self.assertContains(response, "Die Anmeldung für diese Feier ist geschlossen.")
            self.assertNotContains(response, "<form")

    def assert_signup_rejected(self, response):
        self.assertContains(response, "Die Anmeldung für diese Feier ist geschlossen.")
        self.assertNotContains(response, "<form")
        self.assertFalse(Registration.objects.exists())
        self.assertFalse(PersonalLink.objects.exists())
        self.assertFalse(EmailJob.objects.exists())

    def test_open_forms_cannot_be_submitted_at_or_after_the_deadline(self):
        host_url = reverse("host_signup", args=[self.event.public_id])
        guest_url = reverse("guest_signup", args=[self.event.public_id])
        group = self.group_data()
        individual = {key: value for key, value in group.items() if not key.startswith("member-")}
        contact = {key: value for key, value in individual.items() if key != "travel"}
        host = {**contact, "finish": "", "address": "Beispielstraße 1", "capacity": "2"}
        deadline = self.event.registration_deadline
        self.clock.return_value = deadline - timedelta(seconds=1)
        self.assertContains(self.client.post(host_url, contact), "Schritt 2 von 2")
        self.assertContains(self.client.get(guest_url), "Anmeldung speichern")
        for instant in (deadline, deadline + timedelta(seconds=1)):
            self.clock.return_value = instant
            for url, data in ((host_url, host), (guest_url, individual), (guest_url, group)):
                with self.subTest(instant=instant, url=url, size=len(data)):
                    self.assert_signup_rejected(self.client.post(url, data))

    def test_cutoff_rechecked_after_form_validation(self):
        url = reverse("guest_signup", args=[self.event.public_id])
        deadline = self.event.registration_deadline
        self.clock.side_effect = [deadline - timedelta(seconds=1), deadline]
        self.assert_signup_rejected(self.client.post(url, self.group_data()))

    def test_rescheduled_deadline_is_read_again_before_saving(self):
        url = reverse("guest_signup", args=[self.event.public_id])
        now = self.clock.return_value

        def move_deadline():
            Event.objects.filter(pk=self.event.pk).update(registration_deadline=now)
            return now

        # The request has already loaded the event when the schedule changes.
        self.clock.side_effect = move_deadline
        self.assert_signup_rejected(self.client.post(url, self.group_data()))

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

    def test_host_can_correct_capacity_and_keep_both_steps(self):
        url = reverse("host_signup", args=[self.event.public_id])
        contact = {
            "first_name": "Lea", "last_name": "Weber",
            "email": "lea@example.org", "mobile": "0157 00000000",
        }
        address = "Beispielstraße 1, 12345 Musterstadt"
        first = self.client.get(url)
        self.assertContains(first, "Schritt 1 von 2")
        self.assertNotContains(first, "disabled")
        second = self.client.post(url, contact)
        self.assertContains(second, "Schritt 2 von 2")
        self.assertContains(second, 'name="address"')
        self.assertNotContains(second, 'name="address" type="hidden"')
        self.assertFalse(Registration.objects.exists())

        data = {**contact, "address": address, "capacity": "0"}
        for invalid in ("0", "-1", "1.5", "abc", ""):
            with self.subTest(capacity=invalid):
                response = self.client.post(url, {**data, "capacity": invalid, "finish": ""})
                self.assertContains(response, address)
                self.assertContains(response, contact["email"])
                self.assertContains(response, 'aria-invalid="true"')
                if invalid:
                    self.assertContains(response, f'value="{invalid}"')
                    self.assertContains(response, "Gib eine ganze Zahl ab 1 ein.")
                self.assertFalse(Registration.objects.exists())

        back = self.client.post(url, {**data, "back": ""})
        self.assertContains(back, "Schritt 1 von 2")
        self.assertContains(back, contact["mobile"])
        forward = self.client.post(url, data)
        self.assertContains(forward, address)
        self.assertContains(forward, 'value="0"')

        saved = self.client.post(url, {**data, "capacity": "1", "finish": ""})
        self.assertContains(saved, "Deine Anmeldung wurde gespeichert.")
        self.assertContains(saved, "Öffne den persönlichen Link in deiner E-Mail")
        self.assertContains(saved, "1. Dezember 2027, 18:00 Uhr")
        repeated = self.client.post(url, {**data, "capacity": "1", "finish": ""})
        self.assertEqual(repeated.content, saved.content)
        host = HostRegistration.objects.get()
        self.assertEqual(host.registration.event, self.event)
        self.assertEqual(host.address, address)
        self.assertEqual(host.capacity, 1)
        self.assert_personal_link_queued(host)
        for key, value in contact.items():
            self.assertEqual(getattr(host, key), value)

    def test_host_requires_valid_contact_and_address_and_allows_large_capacity(self):
        url = reverse("host_signup", args=[self.event.public_id])
        data = {
            "first_name": "Lea", "last_name": "Weber", "mobile": "0157 00000000",
            "email": "lea@example.org", "address": "Beispielstraße 1, 12345 Musterstadt",
            "capacity": "100000000000000000000", "finish": "",
        }
        for field in ("first_name", "last_name", "mobile", "email", "address"):
            with self.subTest(field=field):
                response = self.client.post(url, {**data, field: ""})
                self.assertContains(response, 'aria-invalid="true"')
                self.assertFalse(Registration.objects.exists())
        self.client.post(url, data)
        self.assertEqual(HostRegistration.objects.get().capacity, 100000000000000000000)

    def test_individual_guest_registration_counts_as_one_person(self):
        url = reverse("guest_signup", args=[self.event.public_id])
        form = self.client.get(url)
        self.assertContains(form, "Anmeldung speichern")
        self.assertNotContains(form, "disabled")
        data = {
            "first_name": "Lea", "last_name": "Weber",
            "email": "lea@example.org", "mobile": "0157 00000000",
            "travel": Travel.INDEPENDENT,
        }
        response = self.client.post(url, data)
        self.assertContains(response, "Deine Anmeldung wurde gespeichert.")
        guest = GuestRegistration.objects.get()
        self.assertEqual(guest.registration.event, self.event)
        self.assertEqual(guest.guest_count, 1)
        self.assert_personal_link_queued(guest)
        self.assertEqual(Registration.objects.count(), 1)
        self.assertFalse(HostRegistration.objects.exists())
        for field, value in data.items():
            self.assertEqual(getattr(guest, field), value)

    def test_invalid_guest_data_preserves_input_without_creating_a_registration(self):
        url = reverse("guest_signup", args=[self.event.public_id])
        data = {
            "first_name": "Lea", "last_name": "Weber",
            "email": "lea@example.org", "mobile": "0157 00000000",
            "travel": Travel.INDEPENDENT,
        }
        for field, value in (
            ("first_name", " "), ("last_name", ""), ("email", ""),
            ("email", "lea@"), ("mobile", ""),
        ):
            with self.subTest(field=field, value=value):
                response = self.client.post(url, {**data, field: value})
                self.assertIn(field, response.context["form"].errors)
                self.assertContains(response, 'aria-invalid="true"')
                for name, entered in data.items():
                    if name not in (field, "travel"):
                        self.assertContains(response, f'value="{entered}"')
                self.assertFalse(Registration.objects.exists())

    def group_data(self):
        return {
            "first_name": "Lea", "last_name": "Weber",
            "email": "lea@example.org", "mobile": "0157 00000000",
            "travel": Travel.INDEPENDENT,
            "member-0-first_name": "Amir", "member-0-last_name": "Kaya",
            "member-1-first_name": "Mia", "member-1-last_name": "Weber",
        }

    def test_guest_can_add_and_remove_people_before_saving(self):
        url = reverse("guest_signup", args=[self.event.public_id])
        self.assertContains(self.client.get(url), "Person hinzufügen")
        response = self.client.post(url, {"first_name": "Lea", "add": ""})
        self.assertContains(response, "Kontaktperson")
        self.assertContains(response, "Person 2")
        self.assertContains(response, 'name="member-0-first_name"')
        self.assertContains(response, 'value="Lea"')
        self.assertNotContains(response, "errorlist")

        response = self.client.post(url, {**self.group_data(), "remove": "0"})
        self.assertNotContains(response, "Amir")
        self.assertContains(response, 'value="Mia"')
        self.assertContains(response, 'name="member-0-first_name"')
        self.assertNotContains(response, "Person 3")
        self.assertFalse(Registration.objects.exists())

    @override_settings(PUBLIC_ORIGIN="https://orefta.example.org")
    def test_three_guests_share_one_registration_and_one_contact(self):
        url = reverse("guest_signup", args=[self.event.public_id])
        response = self.client.post(url, self.group_data())
        self.assertContains(response, "Deine Anmeldung wurde gespeichert.")
        guest = GuestRegistration.objects.get()
        self.assertEqual(guest.registration.event, self.event)
        self.assertEqual(Registration.objects.count(), 1)
        self.assertEqual(guest.guest_count, 3)
        self.assert_personal_link_queued(guest)
        self.assertEqual(guest.first_name, "Lea")
        self.assertEqual(guest.email, "lea@example.org")
        self.assertEqual(guest.mobile, "0157 00000000")
        self.assertCountEqual(
            guest.members.values_list("first_name", "last_name"),
            [("Amir", "Kaya"), ("Mia", "Weber")],
        )
        self.assertEqual(deliver_pending_emails(self.clock.return_value), 1)
        message, = mail.outbox
        self.assertEqual(message.to, [guest.email])
        link = message.body.splitlines()[-1]
        self.assertTrue(link.startswith("https://orefta.example.org/access/#"))
        self.assertEqual(registration_for_token(link.partition("#")[2]), guest.registration)

    def test_incomplete_member_names_preserve_the_group_without_saving(self):
        url = reverse("guest_signup", args=[self.event.public_id])
        for field in ("member-0-first_name", "member-1-last_name"):
            with self.subTest(field=field):
                data = self.group_data()
                del data[field]
                response = self.client.post(url, data)
                self.assertContains(response, 'aria-invalid="true"')
                self.assertContains(response, "Person 3")
                self.assertContains(response, 'value="lea@example.org"')
                self.assertFalse(Registration.objects.exists())
        response = self.client.post(url, {
            **self.group_data(), "member-0-first_name": " ", "member-0-last_name": "",
        })
        self.assertContains(response, 'aria-invalid="true"', count=2)
        self.assertFalse(Registration.objects.exists())

    def test_multiple_contacts_are_rejected(self):
        url = reverse("guest_signup", args=[self.event.public_id])
        for extra in (
            {"email": ["lea@example.org", "amir@example.org"]},
            {"mobile": ["0157 00000000", "0157 11111111"]},
            {"member-0-email": "amir@example.org", "member-0-mobile": "0157 11111111"},
        ):
            with self.subTest(extra=extra):
                response = self.client.post(url, {**self.group_data(), **extra})
                self.assertContains(response, "Gib die Kontaktdaten nur für eine Person an.")
                self.assertFalse(Registration.objects.exists())

    def test_member_save_failure_rolls_back_the_whole_registration(self):
        url = reverse("guest_signup", args=[self.event.public_id])
        with patch.object(GroupMember.objects, "bulk_create", side_effect=ValueError):
            with self.assertRaises(ValueError):
                self.client.post(url, self.group_data())
        self.assertFalse(Registration.objects.exists())
        self.assertFalse(GuestRegistration.objects.exists())
        self.assertFalse(EmailJob.objects.exists())
        self.assertFalse(PersonalLink.objects.exists())

    def test_failed_email_job_rolls_back_host_and_group_signups(self):
        host = {
            "first_name": "Lea", "last_name": "Weber", "email": "lea@example.org",
            "mobile": "0157 00000000", "address": "Beispielstraße 1", "capacity": "2",
            "finish": "",
        }
        for route, data in (("host_signup", host), ("guest_signup", self.group_data())):
            with self.subTest(route=route):
                url = reverse(route, args=[self.event.public_id])
                with patch.object(EmailJob.objects, "create", side_effect=DatabaseError):
                    with self.assertRaises(DatabaseError):
                        self.client.post(url, data)
                self.assertFalse(Registration.objects.exists())
                self.assertFalse(HostRegistration.objects.exists())
                self.assertFalse(GuestRegistration.objects.exists())
                self.assertFalse(GroupMember.objects.exists())
                self.assertFalse(PersonalLink.objects.exists())
                self.assertFalse(EmailJob.objects.exists())

    def test_guest_must_choose_how_to_travel(self):
        url = reverse("guest_signup", args=[self.event.public_id])
        form = self.client.get(url)
        self.assertContains(form, "Wie reist du an?")
        self.assertNotContains(form, "checked")
        self.assertNotContains(self.client.get(self.landing + "host/"), "Wie reist du an?")
        for choice in ("", "unknown"):
            response = self.client.post(url, {**self.group_data(), "travel": choice})
            self.assertIn("travel", response.context["form"].travel.errors)
            self.assertFalse(Registration.objects.exists())

    def test_only_the_selected_seat_count_is_saved(self):
        url = reverse("guest_signup", args=[self.event.public_id])
        for choice, seats in (
            (Travel.INDEPENDENT, None), (Travel.OFFER, 4), (Travel.REQUEST, 3),
        ):
            with self.subTest(choice=choice):
                response = self.client.post(url, {
                    **self.group_data(), "email": f"{choice}@example.org",
                    "travel": choice, "offered_seats": "4",
                    "requested_seats": "3",
                })
                self.assertContains(response, "Deine Anmeldung wurde gespeichert.")
                guest = GuestRegistration.objects.get(travel=choice)
                self.assertEqual(guest.seats, seats)
                self.assertEqual(guest.guest_count, 3)

    def test_ride_counts_must_be_positive_whole_numbers(self):
        url = reverse("guest_signup", args=[self.event.public_id])
        for choice, field in ((Travel.OFFER, "offered_seats"), (Travel.REQUEST, "requested_seats")):
            for value in ("", "0", "-1", "1.5", "abc"):
                with self.subTest(choice=choice, value=value):
                    response = self.client.post(url, {
                        **self.group_data(), "travel": choice, field: value,
                    })
                    self.assertIn(field, response.context["form"].travel.errors)
                    self.assertFalse(Registration.objects.exists())

    def test_requested_seats_follow_the_current_group_size(self):
        url = reverse("guest_signup", args=[self.event.public_id])
        data = {**self.group_data(), "travel": Travel.REQUEST, "requested_seats": "3"}
        response = self.client.post(url, {**data, "remove": "0"})
        self.assertContains(response, 'value="3"')
        self.assertContains(response, "checked")
        self.assertFalse(Registration.objects.exists())
        del data["member-0-first_name"]
        del data["member-0-last_name"]
        response = self.client.post(url, data)
        self.assertContains(response, "Du kannst höchstens so viele Plätze anfragen")
        self.assertContains(response, 'value="3"')
        self.assertFalse(Registration.objects.exists())
        self.client.post(url, {**data, "requested_seats": "1"})
        self.assertEqual(GuestRegistration.objects.get().seats, 1)

    def test_repeat_signup_keeps_the_first_group_across_roles_and_browsers(self):
        url = reverse("guest_signup", args=[self.event.public_id])
        first = self.client.post(url, self.group_data())
        self.assertContains(first, "Öffne den persönlichen Link in deiner E-Mail")
        self.assertContains(first, "1. Dezember 2027, 18:00 Uhr")
        self.assertNotContains(first, "lea@example.org")
        repeat = Client().post(url, {**self.group_data(), "first_name": "Mia"})
        self.assertEqual(repeat.content, first.content)
        host = Client().post(reverse("host_signup", args=[self.event.public_id]), {
            "first_name": "Mia", "last_name": "Weber", "mobile": "0157 00000000",
            "email": " LEA@EXAMPLE.ORG ", "address": "Beispielstraße 1",
            "capacity": "2", "finish": "",
        })
        self.assertEqual(host.content, first.content)
        guest = GuestRegistration.objects.get()
        self.assertEqual(guest.first_name, "Lea")
        self.assertEqual(guest.guest_count, 3)
        self.assertFalse(HostRegistration.objects.exists())
        self.assertEqual(Registration.objects.count(), 1)
        self.assert_personal_link_queued(guest)

    def test_same_address_can_register_for_another_celebration(self):
        other = create_event()
        other.time_zone = "America/New_York"
        other.save()
        for event in (self.event, other):
            url = reverse("guest_signup", args=[event.public_id])
            response = self.client.post(url, self.group_data())
        self.assertContains(response, "1. Dezember 2027, 12:00 Uhr")
        self.assertEqual(Registration.objects.count(), 2)
        self.assertEqual(EmailJob.objects.count(), 2)


class ConcurrentSignupTests(TransactionTestCase):
    def test_double_tap_creates_one_registration_and_one_job(self):
        event = create_event()
        url = reverse("guest_signup", args=[event.public_id])
        data = {
            "first_name": "Lea", "last_name": "Weber", "email": "lea@example.org",
            "mobile": "0157 00000000", "travel": Travel.INDEPENDENT,
        }
        ready = Barrier(2)

        def submit():
            try:
                ready.wait(timeout=10)
                return Client().post(url, data)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            requests = [pool.submit(submit) for _ in range(2)]
            for request in requests:
                self.assertContains(request.result(timeout=15), "Deine Anmeldung wurde gespeichert.")
        self.assertEqual(Registration.objects.count(), 1)
        self.assertEqual(GuestRegistration.objects.count(), 1)
        self.assertEqual(PersonalLink.objects.count(), 1)
        self.assertEqual(EmailJob.objects.count(), 1)
