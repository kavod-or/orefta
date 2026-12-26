from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from threading import Barrier
from unittest.mock import patch
from urllib.parse import urlsplit

from django.core import mail
from django.core.management import call_command
from django.db import DatabaseError, connections, transaction
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from .models import (
    CompletedDeadline, EmailJob, EventPhase, FrozenRegistration, GroupMember, GuestRegistration,
    HostRegistration, PersonalLink, Registration, Travel,
)
from .personal_links import issue_personal_link, revoke_link
from .signup import GuestForm
from .test_worker import create_event
from .worker import complete_deadline, due_deadlines


class RegistrationFixture:
    def setUp(self):
        super().setUp()
        self.event = create_event()
        self.clock = self.enterContext(patch("django.utils.timezone.now"))
        self.clock.return_value = self.event.registration_deadline - timedelta(hours=1)
        self.registration = Registration.objects.create(event=self.event, email="lea@example.org")
        self.contact = {"first_name": "Lea", "last_name": "Weber", "mobile": "01570000000"}
        self.summary = reverse("registration")
        self.edit = reverse("edit_registration")
        self.token = self.issue_token(self.registration)
        self.open_link(self.token)

    def issue_token(self, registration):
        return urlsplit(issue_personal_link(registration, "https://example.org")).fragment

    def open_link(self, token):
        return self.client.post("/access/", {"token": token}, secure=True)

    def second_device(self):
        device = Client()
        device.post("/access/", {"token": self.token}, secure=True)
        return device

    def guest(self):
        return GuestRegistration.objects.create(
            registration=self.registration, travel=Travel.INDEPENDENT, **self.contact
        )


class RegistrationEditTests(RegistrationFixture, TestCase):
    def test_guest_session_after_draw_contains_no_host_details(self):
        self.guest()
        host = HostRegistration.objects.create(
            registration=Registration.objects.create(
                event=self.event, email="host@example.org", email_confirmed_at=self.clock.return_value,
            ),
            first_name="Nora", last_name="Schuster", mobile="01571112222",
            address="Beispielstraße 18", capacity=1,
        )
        self.clock.return_value = self.event.registration_deadline
        call_command("run_worker", stdout=StringIO())
        self.assertEqual(EmailJob.objects.get(trigger=EmailJob.HOST_DRAW).registration, host.registration)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [host.email])
        for url in (self.summary, self.edit):
            response = self.client.get(url, secure=True, follow=True)
            self.assertContains(response, self.registration.email)
            for value in (host.first_name, host.last_name, host.mobile, host.address, host.email):
                self.assertNotContains(response, value)

    def form_data(self):
        page = self.client.get(self.edit, secure=True)
        self.assertContains(page, 'name="form_key"')
        return {**self.contact, "form_key": page.context["form_key"]}

    def submit(self, data):
        return self.client.post(self.edit, data, secure=True)

    def test_host_can_edit_contact_and_venue_but_not_email_or_role(self):
        host = HostRegistration.objects.create(
            registration=self.registration, address="Beispielstraße 1", capacity=2, **self.contact
        )
        summary = self.client.get(self.summary, secure=True)
        for text in ("Anmeldeschluss", "1. Dezember 2027, 18:00", "Beispielstraße 1",
                     "lea@example.org", "Anmeldung bearbeiten"):
            self.assertContains(summary, text)
        self.assertIn("no-store", summary["Cache-Control"])
        page = self.client.get(self.edit, secure=True)
        self.assertContains(page, "Beispielstraße 1")
        self.assertContains(page, 'value="2"')
        self.assertContains(page, 'value="lea@example.org"')
        self.assertTrue(page.context["form"].fields["email"].disabled)
        self.assertNotContains(page, 'name="travel"')

        data = {
            **self.form_data(), "first_name": "Leonie", "mobile": "01571111111",
            "address": "Musterweg 2", "capacity": "5", "email": "other@example.org",
            "travel": "offer",
        }
        self.assertRedirects(self.submit(data), self.summary)
        host.refresh_from_db()
        self.assertEqual((host.first_name, host.mobile), ("Leonie", "01571111111"))
        self.assertEqual((host.address, host.capacity), ("Musterweg 2", 5))
        self.assertEqual(host.email, "lea@example.org")
        self.assertFalse(GuestRegistration.objects.exists())
        self.assertEqual(PersonalLink.objects.count(), 1)
        self.assertFalse(EmailJob.objects.exists())
        self.assertTrue(Registration.objects.eligible_for_draw(self.event).exists())
        summary = self.client.get(self.summary, secure=True)
        self.assertContains(summary, "Leonie Weber")
        self.assertContains(summary, "Musterweg 2")
        self.assertContains(summary, "Zusätzliche Gäste – 5")

    def test_invalid_capacity_preserves_input_without_saving_contact(self):
        host = HostRegistration.objects.create(
            registration=self.registration, address="Beispielstraße 1", capacity=2, **self.contact
        )
        response = self.submit({
            **self.form_data(), "last_name": "Meyer", "capacity": "0", "address": "Musterweg 2",
        })
        self.assertContains(response, "Gib eine ganze Zahl ab 1 ein.")
        self.assertContains(response, "Musterweg 2")
        self.assertContains(response, 'value="Meyer"')
        host.refresh_from_db()
        self.assertEqual(
            (host.last_name, host.address, host.capacity), ("Weber", "Beispielstraße 1", 2)
        )

    def test_individual_can_change_travel_and_clear_previous_seat_count(self):
        guest = self.guest()
        data = {**self.form_data(), "travel": "request", "requested_seats": "1"}
        response = self.submit(data)
        self.assertRedirects(response, self.summary, fetch_redirect_response=False)
        summary = self.client.get(self.summary, secure=True)
        self.assertContains(summary, "Deine Änderungen wurden gespeichert.")
        self.assertContains(summary, "Angefragte Plätze – 1")
        self.assertNotContains(self.client.get(self.summary, secure=True), "Änderungen wurden")
        page = self.client.get(self.edit, secure=True)
        self.assertEqual(page.context["form"].travel["requested_seats"].value(), 1)
        self.assertEqual(page.context["form"].travel["travel"].value(), Travel.REQUEST)
        self.assertRedirects(
            self.submit({**self.form_data(), "travel": "independent"}), self.summary
        )
        guest.refresh_from_db()
        self.assertEqual(guest.travel, Travel.INDEPENDENT)
        self.assertIsNone(guest.seats)

    def test_group_can_correct_existing_member_and_add_one_in_same_save(self):
        guest = self.guest()
        member = guest.members.create(first_name="Toni", last_name="Meyer")
        data = {
            **self.form_data(), "last_name": "Schulz", "travel": "offer", "offered_seats": "2",
            "member-0-first_name": "Tom", "member-0-last_name": "Meyer",
        }
        page = self.client.get(self.edit, secure=True)
        self.assertContains(page, 'value="Toni"')
        self.assertNotContains(page, 'name="remove"')
        added = self.submit({**data, "add": ""})
        self.assertContains(added, 'name="member-1-first_name"')
        self.assertContains(added, 'value="Schulz"')
        self.assertContains(added, 'value="Tom"')
        self.assertContains(added, 'value="2"')
        self.assertEqual(guest.guest_count, 2)
        data.update({"member-1-first_name": "Ada", "member-1-last_name": "Klein"})
        self.assertRedirects(self.submit(data), self.summary)
        member.refresh_from_db()
        self.assertEqual(member.first_name, "Tom")
        self.assertEqual(guest.guest_count, 3)
        summary = self.client.get(self.summary, secure=True)
        for text in ("Kontaktperson", "Lea Schulz", "Tom Meyer", "Ada Klein", "Freie Plätze – 2"):
            self.assertContains(summary, text)

    def test_invalid_group_changes_and_attempts_to_remove_a_member_are_rejected(self):
        guest = self.guest()
        guest.members.create(first_name="Toni", last_name="Meyer")
        data = {**self.form_data(), "first_name": "Lina", "travel": "independent"}
        row = {"member-0-first_name": "Tom", "member-0-last_name": "Meyer"}
        self.assertContains(self.submit(data), "Prüfe die Gruppenmitglieder")
        self.assertContains(
            self.submit({**data, **row, "travel": "request", "requested_seats": 3}),
            "Du kannst höchstens",
        )
        response = self.submit({**data, **row, "member-1-first_name": "Ada"})
        member_form = response.context["form"].members[1]
        self.assertTrue(member_form.has_error("last_name", "required"))
        self.assertEqual(self.submit({**data, **row, "remove": "0"}).status_code, 403)
        guest.refresh_from_db()
        self.assertEqual(guest.first_name, "Lea")
        self.assertEqual(guest.members.get().first_name, "Toni")

    def test_failed_member_write_rolls_back_contact_and_existing_member(self):
        guest = self.guest()
        guest.members.create(first_name="Toni", last_name="Meyer")
        data = {
            **self.form_data(), "first_name": "Lina", "travel": "independent",
            "member-0-first_name": "Tom", "member-0-last_name": "Meyer",
            "member-1-first_name": "Ada", "member-1-last_name": "Klein",
        }
        with patch.object(GroupMember.objects, "bulk_create", side_effect=DatabaseError):
            with self.assertRaises(DatabaseError):
                self.submit(data)
        guest.refresh_from_db()
        self.assertEqual(guest.first_name, "Lea")
        self.assertEqual(guest.members.get().first_name, "Toni")

    def test_edit_requires_participant_session_and_csrf_token(self):
        guest = self.guest()
        data = {**self.form_data(), "first_name": "Lina", "travel": "independent"}
        self.assertEqual(Client().post(self.edit, data, secure=True).status_code, 403)
        client = Client(enforce_csrf_checks=True)
        client.cookies = self.client.cookies
        self.assertEqual(client.post(self.edit, data, secure=True).status_code, 403)
        guest.refresh_from_db()
        self.assertEqual(guest.first_name, "Lea")

    def test_revoked_link_and_direct_registration_selection_are_denied(self):
        guest = self.guest()
        data = {**self.form_data(), "first_name": "Lina", "travel": "independent"}
        other = Registration.objects.create(event=self.event, email="other@example.org")
        self.assertEqual(self.submit({**data, "registration_id": other.pk}).status_code, 403)
        self.assertEqual(self.client.get(self.edit, {"registration_id": other.pk}).status_code, 403)
        revoke_link(self.registration.personallink)
        self.assertEqual(self.client.get(self.edit).status_code, 403)
        self.assertEqual(self.submit(data).status_code, 403)
        guest.refresh_from_db()
        self.assertEqual(guest.first_name, "Lea")

    def test_form_from_previous_session_cannot_change_another_registration(self):
        self.guest()
        data = {**self.form_data(), "travel": "independent"}
        other = Registration.objects.create(event=self.event, email="other@example.org")
        guest = GuestRegistration.objects.create(
            registration=other, travel=Travel.INDEPENDENT, **{**self.contact, "first_name": "Ada"}
        )
        switch = self.open_link(self.issue_token(other))
        self.client.post("/access/", {
            "choice": "switch", "switch_id": switch.context["switch_id"],
        }, secure=True)
        self.assertEqual(self.submit(data).status_code, 403)
        guest.refresh_from_db()
        self.assertEqual(guest.first_name, "Ada")

    def test_deadline_closes_editing_but_keeps_summary_readable(self):
        guest = self.guest()
        data = {**self.form_data(), "first_name": "Lina", "travel": "independent"}
        self.clock.return_value = self.event.registration_deadline
        self.assertRedirects(self.submit(data), self.summary)
        self.assertRedirects(self.client.get(self.edit, secure=True), self.summary)
        summary = self.client.get(self.summary, secure=True)
        self.assertContains(summary, "Lea Weber")
        self.assertContains(summary, "Die Anmeldefrist ist abgelaufen.")
        self.assertNotContains(summary, "Anmeldung bearbeiten")
        guest.refresh_from_db()
        self.assertEqual(guest.first_name, "Lea")

    def test_deadline_is_checked_again_after_validation_and_completion(self):
        guest = self.guest()
        data = {**self.form_data(), "first_name": "Lina", "travel": "independent"}
        cutoff = self.event.registration_deadline
        original = GuestForm.is_valid

        def close_after_validation(form):
            valid = original(form)
            self.clock.return_value = cutoff
            return valid

        with patch.object(GuestForm, "is_valid", close_after_validation):
            self.assertRedirects(self.submit(data), self.summary)
        guest.refresh_from_db()
        self.assertEqual(guest.first_name, "Lea")
        CompletedDeadline.objects.create(
            event=self.event, phase=EventPhase.TASK_ALLOCATION, scheduled_at=cutoff,
        )
        self.event.registration_deadline = self.event.task_deadline
        self.event.save()
        self.assertRedirects(self.submit(data), self.summary)
        guest.refresh_from_db()
        self.assertEqual(guest.first_name, "Lea")

    def test_second_device_cannot_overwrite_saved_host_changes(self):
        host = HostRegistration.objects.create(
            registration=self.registration, address="Beispielstraße 1", capacity=2, **self.contact
        )
        device = self.second_device()
        old = device.get(self.edit, secure=True).context["form_key"]
        data = {**self.contact, "address": host.address, "capacity": "3"}
        self.assertRedirects(self.submit({**data, **self.form_data()}), self.summary)
        response = device.post(self.edit, {
            **data, "form_key": old, "capacity": "5",
        }, secure=True, follow=True)
        self.assertContains(response, "Die Anmeldung wurde inzwischen geändert.")
        self.assertContains(response, "Zusätzliche Gäste – 3")
        self.assertNotContains(response, "Deine Änderungen wurden gespeichert.")
        host.refresh_from_db()
        self.assertEqual(host.capacity, 3)

    def test_registration_without_role_details_stays_read_only(self):
        self.assertNotContains(self.client.get(self.summary, secure=True), "Anmeldung bearbeiten")
        self.assertRedirects(self.client.get(self.edit, secure=True), self.summary)


@override_settings(ADMIN_NOTIFICATION_EMAIL="organizer@example.org")
class CancellationTests(RegistrationFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.cancel = reverse("cancel_registration")

    def host(self):
        return HostRegistration.objects.create(
            registration=self.registration, address="Beispielstraße 1", capacity=4, **self.contact
        )

    def confirmation(self):
        response = self.client.get(self.cancel, secure=True)
        self.assertContains(response, "Absage bestätigen")
        self.assertContains(response, "Anmeldung behalten")
        self.assertContains(response, "Du kannst diese Absage nicht rückgängig machen.")
        self.assertIn("no-store", response["Cache-Control"])
        return {"confirm": response.context["confirmation"]}

    def test_dismissing_confirmation_preserves_guest_eligibility(self):
        self.guest()
        self.assertContains(self.client.get(self.summary), "Anmeldung absagen")
        page = self.client.get(self.cancel, secure=True)
        self.assertContains(page, "Möchtest du als Gast absagen?")
        self.assertContains(
            page, f'<a class="back" href="{self.summary}">Anmeldung behalten</a>', html=True
        )
        self.assertEqual(self.client.post(self.cancel, {}).status_code, 403)
        self.assertContains(self.client.get(self.summary), "Anmeldung bearbeiten")
        self.assertEqual(
            list(Registration.objects.eligible_for_draw(self.event)), [self.registration]
        )
        self.assertFalse(EmailJob.objects.exists())

    def test_confirmed_guest_cancellation_survives_repeat_signup_and_link_reopening(self):
        guest = self.guest()
        edit = self.client.get(self.edit, secure=True)
        confirmation = self.confirmation()
        self.assertRedirects(self.client.post(self.cancel, confirmation, secure=True), self.summary)
        self.registration.refresh_from_db()
        self.assertEqual(self.registration.cancelled_at, self.clock.return_value)
        self.assertIsNotNone(self.registration.email_confirmed_at)
        self.assertFalse(Registration.objects.eligible_for_draw(self.event).exists())
        self.assertRedirects(self.client.post(self.edit, {
            **self.contact, "form_key": edit.context["form_key"],
            "first_name": "Mia", "travel": "independent",
        }, secure=True), self.summary)
        guest.refresh_from_db()
        self.assertEqual(guest.first_name, "Lea")

        signup = reverse("host_signup", args=[self.event.public_id])
        response = Client().post(signup, {
            **self.contact, "email": " LEA@EXAMPLE.ORG ", "address": "Musterweg 1",
            "capacity": "3", "finish": "",
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(HostRegistration.objects.exists())
        self.assertEqual(Registration.objects.count(), 1)
        self.assertEqual(PersonalLink.objects.count(), 1)
        self.assertFalse(EmailJob.objects.exists())
        self.assertFalse(Registration.objects.eligible_for_draw(self.event).exists())
        self.open_link(self.token)
        summary = self.client.get(self.summary, secure=True)
        self.assertContains(summary, "Diese Anmeldung wurde abgesagt.")
        self.assertNotContains(summary, "Anmeldung bearbeiten")
        self.assertNotContains(summary, "Anmeldung absagen")

    def test_whole_group_cancellation_only_excludes_that_registration(self):
        guest = self.guest()
        guest.members.create(first_name="Ada", last_name="Klein")
        other = Registration.objects.create(
            event=self.event, email="other@example.org", email_confirmed_at=self.clock.return_value,
        )
        self.assertContains(self.client.get(self.cancel), "für die gesamte Gruppe")
        self.assertRedirects(self.client.post(self.cancel, self.confirmation()), self.summary)
        self.assertEqual(guest.guest_count, 2)
        self.assertEqual(list(Registration.objects.eligible_for_draw(self.event)), [other])
        self.assertFalse(EmailJob.objects.exists())

    def test_host_cancellation_queues_one_admin_email_for_the_next_worker_cycle(self):
        self.host()
        self.assertContains(self.client.get(self.cancel), "Möchtest du als Gastgeber absagen?")
        data = self.confirmation()
        for _ in range(2):
            self.assertRedirects(self.client.post(self.cancel, data), self.summary)
        self.assertFalse(Registration.objects.eligible_for_draw(self.event).exists())
        job = EmailJob.objects.get()
        self.assertEqual(job.trigger, EmailJob.HOST_CANCELLATION)
        self.assertEqual(job.registration, self.registration)
        self.assertEqual(job.recipient, "organizer@example.org")
        self.assertEqual(job.status, EmailJob.Status.PENDING)
        self.assertFalse(mail.outbox)
        self.event.title = "Weihnachten 2027"
        self.event.save(update_fields=["title"])
        for _ in range(2):
            call_command("run_worker", stdout=StringIO())
        message, = mail.outbox
        self.assertEqual(message.to, ["organizer@example.org"])
        self.assertEqual(message.subject, "Orefta – Gastgeberabsage für Weihnachten 2027")
        self.assertIn("Lea Weber hat als Gastgeber abgesagt.", message.body)
        self.assertNotIn("Beispielstraße", message.body)
        job.refresh_from_db()
        self.assertEqual(job.status, EmailJob.Status.SENT)
        self.assertEqual(job.attempts, 1)

    def test_failed_email_job_rolls_back_host_cancellation(self):
        self.host()
        data = self.confirmation()
        with patch.object(EmailJob.objects, "create", side_effect=DatabaseError):
            with self.assertRaises(DatabaseError):
                self.client.post(self.cancel, data)
        self.registration.refresh_from_db()
        self.assertIsNone(self.registration.cancelled_at)
        self.assertTrue(Registration.objects.eligible_for_draw(self.event).exists())
        self.assertFalse(EmailJob.objects.exists())

    def test_confirmation_at_cutoff_cannot_cancel_a_host(self):
        self.host()
        data = self.confirmation()
        self.clock.return_value = self.event.registration_deadline
        self.assertRedirects(self.client.post(self.cancel, data), self.summary)
        self.assertNotContains(self.client.get(self.summary), "Anmeldung absagen")
        self.assertTrue(Registration.objects.eligible_for_draw(self.event).exists())
        self.assertFalse(EmailJob.objects.exists())

    def test_revocation_and_another_registration_block_cancellation(self):
        self.guest()
        data = self.confirmation()
        other = Registration.objects.create(event=self.event, email="other@example.org")
        self.assertEqual(Client().post(self.cancel, data).status_code, 403)
        response = self.client.post(self.cancel, {**data, "registration_id": other.pk})
        self.assertEqual(response.status_code, 403)
        revoke_link(self.registration.personallink)
        self.assertEqual(self.client.post(self.cancel, data).status_code, 403)
        self.assertTrue(Registration.objects.eligible_for_draw(self.event).exists())

    def test_confirmation_cannot_be_reused_after_switching_registrations(self):
        self.guest()
        data = self.confirmation()
        other = Registration.objects.create(event=self.event, email="other@example.org")
        GuestRegistration.objects.create(
            registration=other, travel=Travel.INDEPENDENT, **self.contact
        )
        switch = self.open_link(self.issue_token(other))
        self.client.post("/access/", {
            "choice": "switch", "switch_id": switch.context["switch_id"],
        }, secure=True)
        self.assertEqual(self.client.post(self.cancel, data).status_code, 403)
        self.assertCountEqual(
            Registration.objects.eligible_for_draw(self.event), [self.registration, other]
        )


class MemberCancellationTests(RegistrationFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.cancel = reverse("cancel_member")
        self.group = self.guest()
        self.first = self.group.members.create(first_name="Ada", last_name="Klein")
        self.second = self.group.members.create(first_name="Tom", last_name="Meyer")
        self.third = self.group.members.create(first_name="Mia", last_name="Schulz")

    def confirmation(self, member):
        page = self.client.post(self.cancel, {"member": member.pk}, secure=True)
        self.assertContains(page, "Absage bestätigen")
        self.assertContains(page, 'name="csrfmiddlewaretoken"')
        self.assertIn("no-store", page["Cache-Control"])
        return {"member": member.pk, "confirm": page.context["confirmation"]}

    def test_only_confirmed_member_leaves_and_three_remain_eligible(self):
        summary = self.client.get(self.summary, secure=True)
        self.assertContains(summary, 'name="member"', count=3)
        self.assertContains(summary, "Tom Meyer aus der Gruppe abmelden")
        page = self.client.post(self.cancel, {"member": self.second.pk}, secure=True)
        self.assertContains(page, "Möchtest du Tom Meyer aus der Gruppe abmelden?")
        self.assertContains(page, "Die übrigen Gruppenmitglieder bleiben angemeldet.")
        self.assertContains(page, f'href="{self.summary}"')
        self.assertEqual(self.group.guest_count, 4)
        self.assertRedirects(self.client.post(self.cancel, {
            "member": self.second.pk, "confirm": page.context["confirmation"],
        }, secure=True), self.summary, fetch_redirect_response=False)
        self.assertEqual(self.group.guest_count, 3)
        self.assertCountEqual(self.group.members.all(), [self.first, self.third])
        self.assertEqual(
            list(Registration.objects.eligible_for_draw(self.event)), [self.registration]
        )
        self.assertFalse(EmailJob.objects.exists())
        summary = self.client.get(self.summary, secure=True)
        self.assertContains(summary, "Die Person wurde abgemeldet.")
        self.assertNotContains(summary, "Tom Meyer")
        for name in ("Lea Weber", "Ada Klein", "Mia Schulz"):
            self.assertContains(summary, name)

    def test_repeated_cancellation_and_old_form_cannot_restore_a_member(self):
        device = self.second_device()
        edit = device.get(self.edit, secure=True)
        data = {
            **self.contact, "form_key": edit.context["form_key"], "travel": "independent",
        }
        for index, person in enumerate((self.first, self.second, self.third)):
            data[f"member-{index}-first_name"] = person.first_name
            data[f"member-{index}-last_name"] = person.last_name

        confirmation = self.confirmation(self.second)
        self.assertRedirects(self.client.post(self.cancel, confirmation), self.summary)
        repeated = self.client.post(self.cancel, confirmation, follow=True)
        self.assertContains(repeated, "Die Anmeldung wurde inzwischen geändert.")
        response = device.post(self.edit, data, secure=True, follow=True)
        self.assertContains(response, "Die Anmeldung wurde inzwischen geändert.")
        self.assertContains(response, "Ada Klein")
        self.assertContains(response, "Mia Schulz")
        self.assertNotContains(response, "Tom Meyer")
        self.assertCountEqual(self.group.members.all(), [self.first, self.third])
        self.assertTrue(Registration.objects.eligible_for_draw(self.event).exists())
        self.registration.refresh_from_db()
        self.assertEqual(self.registration.revision, 1)

    def test_old_whole_group_confirmation_cannot_cancel_the_reduced_group(self):
        device = self.second_device()
        url = reverse("cancel_registration")
        data = {"confirm": device.get(url, secure=True).context["confirmation"]}
        self.assertRedirects(
            self.client.post(self.cancel, self.confirmation(self.first)), self.summary
        )
        response = device.post(url, data, secure=True, follow=True)
        self.assertContains(response, "Die Anmeldung wurde inzwischen geändert.")
        self.assertTrue(Registration.objects.eligible_for_draw(self.event).exists())
        self.assertEqual(self.group.guest_count, 3)

    def test_confirmation_is_bound_to_one_member_even_with_identical_names(self):
        self.second.first_name = self.first.first_name
        self.second.last_name = self.first.last_name
        self.second.save()
        data = self.confirmation(self.second)
        response = self.client.post(self.cancel, {**data, "member": self.first.pk})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.group.guest_count, 4)
        self.assertRedirects(self.client.post(self.cancel, data), self.summary)
        self.assertCountEqual(self.group.members.all(), [self.first, self.third])

    def test_cannot_select_another_group_member_or_the_contact(self):
        other = Registration.objects.create(event=self.event, email="other@example.org")
        guest = GuestRegistration.objects.create(
            registration=other, travel=Travel.INDEPENDENT, **self.contact
        )
        member = guest.members.create(first_name="Ben", last_name="Meyer")
        for selection in (member.pk, "contact", "", "invalid"):
            response = self.client.post(self.cancel, {"member": selection})
            self.assertNotContains(response, "Ben Meyer", status_code=403)
        self.assertEqual(self.group.guest_count, 4)
        self.assertEqual(guest.guest_count, 2)

    def test_confirmation_cannot_be_used_after_the_deadline_or_revocation(self):
        data = self.confirmation(self.first)
        original = self.clock.return_value
        self.clock.return_value = self.event.registration_deadline
        self.assertRedirects(self.client.post(self.cancel, data), self.summary)
        self.assertNotContains(self.client.get(self.summary), 'name="member"')
        self.clock.return_value = original
        revoke_link(self.registration.personallink)
        self.assertEqual(self.client.post(self.cancel, data).status_code, 403)
        self.assertEqual(self.group.guest_count, 4)

    def test_ride_details_cannot_be_bypassed_by_an_older_confirmation(self):
        data = self.confirmation(self.second)
        for travel, seats in ((Travel.REQUEST, 4), (Travel.OFFER, 2)):
            self.group.travel = travel
            self.group.seats = seats
            self.group.save()
            self.assertEqual(self.client.post(self.cancel, data).status_code, 403)
            self.group.refresh_from_db()
            self.assertEqual(self.group.guest_count, 4)
            self.assertEqual(self.group.seats, seats)

    def test_request_for_four_suggests_three_and_saves_with_removal(self):
        self.group.travel = Travel.REQUEST
        self.group.seats = 4
        self.group.save()
        self.assertContains(self.client.get(self.summary), 'name="member"', count=3)
        page = self.client.post(self.cancel, {"member": self.second.pk})
        self.assertContains(page, "3 Personen bleiben angemeldet.")
        self.assertContains(page, "Wie viele Personen brauchen einen Platz?")
        self.assertContains(page, 'name="requested_seats"')
        self.assertContains(page, 'value="3"')
        self.assertNotContains(page, 'name="offered_seats"')
        self.assertNotContains(page, 'name="travel"')
        self.assertContains(page, f'href="{self.summary}"')
        self.group.refresh_from_db()
        self.assertEqual((self.group.guest_count, self.group.seats), (4, 4))

        response = self.client.post(self.cancel, {
            "member": self.second.pk, "confirm": page.context["confirmation"],
            "requested_seats": 3,
        })
        self.assertRedirects(response, self.summary)
        self.group.refresh_from_db()
        self.assertEqual((self.group.guest_count, self.group.seats), (3, 3))
        self.assertEqual(self.group.travel, Travel.REQUEST)
        self.assertCountEqual(self.group.members.all(), [self.first, self.third])
        self.assertTrue(Registration.objects.eligible_for_draw(self.event).exists())
        self.assertContains(self.client.get(self.summary), "Angefragte Plätze – 3")

    def test_smaller_request_keeps_current_suggestion_and_can_be_reduced(self):
        self.group.travel = Travel.REQUEST
        self.group.seats = 2
        self.group.save()
        page = self.client.post(self.cancel, {"member": self.first.pk})
        self.assertEqual(page.context["seat"].value(), 2)
        data = {"member": self.first.pk, "confirm": page.context["confirmation"]}
        self.assertRedirects(self.client.post(self.cancel, {
            **data, "requested_seats": 1, "travel": "offer", "offered_seats": 6,
        }), self.summary)
        self.group.refresh_from_db()
        self.assertEqual(self.group.travel, Travel.REQUEST)
        self.assertEqual((self.group.guest_count, self.group.seats), (3, 1))

    def test_offer_shows_current_count_and_allows_more_seats_than_group_size(self):
        self.group.travel = Travel.OFFER
        self.group.seats = 2
        self.group.save()
        page = self.client.post(self.cancel, {"member": self.second.pk})
        self.assertContains(page, "Wie viele Plätze sind zusätzlich zu deiner eigenen Gruppe frei?")
        self.assertContains(page, 'name="offered_seats"')
        self.assertEqual(page.context["seat"].value(), 2)
        self.assertNotContains(page, 'name="requested_seats"')
        self.assertRedirects(self.client.post(self.cancel, {
            "member": self.second.pk, "confirm": page.context["confirmation"],
            "offered_seats": 4,
        }), self.summary)
        self.group.refresh_from_db()
        self.assertEqual((self.group.guest_count, self.group.seats), (3, 4))
        self.assertEqual(self.group.travel, Travel.OFFER)
        self.assertContains(self.client.get(self.summary), "Freie Plätze – 4")

    def test_invalid_or_missing_count_preserves_member_and_previous_seats(self):
        for travel, field in ((Travel.REQUEST, "requested_seats"), (Travel.OFFER, "offered_seats")):
            self.group.travel = travel
            self.group.seats = 4
            self.group.save()
            data = self.confirmation(self.second)
            for value in (None, "", "0", "-1", "1.5", "abc"):
                with self.subTest(travel=travel, value=value):
                    post = data if value is None else {**data, field: value}
                    response = self.client.post(self.cancel, post)
                    self.assertContains(response, 'aria-invalid="true"')
                    self.assertContains(response, "Tom Meyer")
                    self.group.refresh_from_db()
                    self.assertEqual((self.group.guest_count, self.group.seats), (4, 4))
            if travel == Travel.REQUEST:
                response = self.client.post(self.cancel, {**data, field: 4})
                self.assertContains(response, "Du kannst höchstens so viele Plätze anfragen")
                self.assertEqual(response.context["seat"].value(), "4")
                self.assertEqual(self.group.guest_count, 4)

    def test_changed_offer_requires_fresh_confirmation(self):
        self.group.travel = Travel.OFFER
        self.group.seats = 2
        self.group.save()
        data = self.confirmation(self.second)
        self.group.seats = 3
        self.group.save(update_fields=["seats"])
        response = self.client.post(self.cancel, {**data, "offered_seats": 2})
        self.assertEqual(response.status_code, 403)
        self.group.refresh_from_db()
        self.assertEqual((self.group.guest_count, self.group.seats), (4, 3))

    def test_failed_seat_write_rolls_back_member_removal(self):
        self.group.travel = Travel.REQUEST
        self.group.seats = 4
        self.group.save()
        data = self.confirmation(self.second)
        with patch.object(GuestRegistration, "save", side_effect=DatabaseError):
            with self.assertRaises(DatabaseError):
                self.client.post(self.cancel, {**data, "requested_seats": 3})
        self.group.refresh_from_db()
        self.assertEqual((self.group.guest_count, self.group.seats), (4, 4))
        self.assertTrue(self.group.members.filter(pk=self.second.pk).exists())

    def test_last_member_leaves_one_requested_seat_for_contact(self):
        self.group.members.exclude(pk=self.first.pk).delete()
        self.group.travel = Travel.REQUEST
        self.group.seats = 2
        self.group.save()
        page = self.client.post(self.cancel, {"member": self.first.pk})
        self.assertContains(page, "Eine Person bleibt angemeldet.")
        self.assertEqual(page.context["seat"].value(), 1)
        self.assertRedirects(self.client.post(self.cancel, {
            "member": self.first.pk, "confirm": page.context["confirmation"],
            "requested_seats": 1,
        }), self.summary)
        self.group.refresh_from_db()
        self.assertEqual((self.group.guest_count, self.group.seats), (1, 1))

    def test_changed_name_requires_a_new_confirmation(self):
        data = self.confirmation(self.first)
        self.first.first_name = "Anne"
        self.first.save(update_fields=["first_name"])
        self.assertEqual(self.client.post(self.cancel, data).status_code, 403)
        self.assertEqual(self.group.guest_count, 4)

    def test_removing_the_last_member_preserves_the_contact(self):
        self.group.members.exclude(pk=self.first.pk).delete()
        data = self.confirmation(self.first)
        self.assertRedirects(self.client.post(self.cancel, data), self.summary)
        self.assertEqual(self.group.guest_count, 1)
        self.assertTrue(Registration.objects.eligible_for_draw(self.event).exists())
        summary = self.client.get(self.summary)
        self.assertContains(summary, "Lea Weber")
        self.assertNotContains(summary, "Person abmelden")


class ConcurrentRegistrationTests(RegistrationFixture, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.group = self.guest()
        self.validated = Barrier(2)
        original = GuestForm.is_valid

        def wait_after_validation(form):
            valid = original(form)
            if valid:
                self.validated.wait(timeout=10)
            return valid

        self.enterContext(patch.object(GuestForm, "is_valid", wait_after_validation))

    def submit(self, client, data):
        try:
            return client.post(self.edit, data, secure=True, follow=True)
        finally:
            connections.close_all()

    def edit_data(self, client, name):
        page = client.get(self.edit, secure=True)
        return {
            **self.contact, "form_key": page.context["form_key"], "travel": "independent",
            "member-0-first_name": name, "member-0-last_name": "Meyer",
        }

    def test_concurrent_edits_from_the_same_revision_add_one_member_only(self):
        other = self.second_device()
        first = self.edit_data(self.client, "Tom")
        second = self.edit_data(other, "Ada")
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [
                pool.submit(self.submit, self.client, first),
                pool.submit(self.submit, other, second),
            ]
            responses = [job.result(timeout=15) for job in jobs]
        self.assertEqual(self.group.guest_count, 2)
        self.registration.refresh_from_db()
        self.assertEqual(self.registration.revision, 1)
        member = self.group.members.get()
        self.assertIn(member.first_name, ("Tom", "Ada"))
        for response in responses:
            self.assertContains(response, member.first_name)
        results = [response.content.decode() for response in responses]
        self.assertEqual(sum("Die Anmeldung wurde inzwischen geändert." in r for r in results), 1)
        self.assertEqual(sum("Deine Änderungen wurden gespeichert." in r for r in results), 1)

    def test_worker_closes_registration_while_an_edit_is_in_progress(self):
        data = self.edit_data(self.client, "Tom")
        deadline, = due_deadlines([self.event], self.event.registration_deadline)
        with ThreadPoolExecutor(max_workers=1) as pool:
            # The worker holds the event lock while the other connection validates its form.
            with transaction.atomic():
                self.assertTrue(complete_deadline(deadline))
                job = pool.submit(self.submit, self.client, data)
                self.validated.wait(timeout=10)
                self.clock.return_value = self.event.registration_deadline
            response = job.result(timeout=15)

        self.assertContains(response, "Die Anmeldefrist ist abgelaufen.")
        self.assertNotContains(response, "Die Anmeldung wurde inzwischen geändert.")
        self.assertNotContains(response, "Deine Änderungen wurden gespeichert.")
        self.assertEqual(self.group.guest_count, 1)
        self.registration.refresh_from_db()
        self.assertEqual(self.registration.revision, 0)
        self.assertTrue(Registration.objects.eligible_for_draw(self.event).exists())
        frozen = FrozenRegistration.objects.get(registration=self.registration)
        self.assertEqual(frozen.group_size, 1)
        self.event.registration_deadline = self.event.task_deadline
        self.event.save(update_fields=["registration_deadline"])
        self.assertRedirects(self.client.post(self.edit, data, secure=True), self.summary)
        self.assertEqual(self.group.guest_count, 1)
        self.assertEqual(self.event.registration_cutoff(), deadline.scheduled_at)
