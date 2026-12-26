from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlsplit

from django.db import DatabaseError
from django.test import Client, TestCase
from django.urls import reverse

from .models import (
    CompletedDeadline, EmailJob, EventPhase, GroupMember, GuestRegistration,
    HostRegistration, PersonalLink, Registration, Travel,
)
from .personal_links import issue_personal_link, revoke_link
from .signup import GuestForm
from .test_worker import create_event


class RegistrationEditTests(TestCase):
    def setUp(self):
        self.event = create_event()
        self.clock = self.enterContext(patch("django.utils.timezone.now"))
        self.clock.return_value = self.event.registration_deadline - timedelta(hours=1)
        self.registration = Registration.objects.create(event=self.event, email="lea@example.org")
        self.contact = {"first_name": "Lea", "last_name": "Weber", "mobile": "01570000000"}
        self.summary = reverse("registration")
        self.edit = reverse("edit_registration")
        self.open_link(self.registration)

    def open_link(self, registration):
        url = issue_personal_link(registration, "https://example.org")
        return self.client.post("/access/", {"token": urlsplit(url).fragment}, secure=True)

    def guest(self):
        return GuestRegistration.objects.create(
            registration=self.registration, travel=Travel.INDEPENDENT, **self.contact
        )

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
        self.assertRedirects(self.submit({**data, "travel": "independent"}), self.summary)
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
        switch = self.open_link(other)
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

    def test_registration_without_role_details_stays_read_only(self):
        self.assertNotContains(self.client.get(self.summary, secure=True), "Anmeldung bearbeiten")
        self.assertRedirects(self.client.get(self.edit, secure=True), self.summary)
