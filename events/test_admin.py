from datetime import UTC, datetime

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse

from security.models import SecurityKey

from .models import EmailJob, Event, EventPhase


class EventAdminTests(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_user(username="organizer", is_staff=True)
        self.client.force_login(self.staff)
        key = SecurityKey.objects.create(
            user=self.staff, credential_id=b"test", public_key=b"test", sign_count=0
        )
        session = self.client.session
        session["verified_key_id"] = key.pk
        session.save()
        self.staff.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="events",
                codename__in=["add_event", "change_event", "view_event"],
            )
        )
        self.add_url = reverse("admin:events_event_add")
        self.data = {
            "title": "Christmas 2027",
            "time_zone": "Europe/Berlin",
            "registration_deadline": "2027-12-01T18:00",
            "task_deadline": "2027-12-10T18:00",
            "announcement_at": "2027-12-22T18:00",
            "starts_at": "2027-12-24T18:00",
            "_save": "1",
        }

    def create_event(self):
        response = self.client.post(self.add_url, self.data)
        self.assertEqual(response.status_code, 302)
        return Event.objects.get()

    def test_create_and_display_local_times(self):
        event = self.create_event()
        self.assertEqual(event.starts_at, datetime(2027, 12, 24, 17, tzinfo=UTC))
        self.assertEqual(event.registration_deadline, datetime(2027, 12, 1, 17, tzinfo=UTC))
        listing = self.client.get(reverse("admin:events_event_changelist"))
        self.assertContains(listing, "24.12.2027 18:00")
        self.assertContains(listing, "Europe/Berlin")
        form = self.client.get(reverse("admin:events_event_change", args=[event.pk]))
        self.assertContains(form, 'value="2027-12-24T18:00:00"')

    def test_invalid_date_can_be_corrected_in_the_form(self):
        response = self.client.post(self.add_url, {**self.data, "starts_at": "2027-12-20T18:00"})
        self.assertContains(response, "Die Feier muss nach der Bekanntgabe des Treffpunkts beginnen.")
        self.assertFalse(Event.objects.exists())
        self.create_event()

    def test_changing_only_zone_preserves_all_instants(self):
        event = self.create_event()
        url = reverse("admin:events_event_change", args=[event.pk])
        response = self.client.post(url, {**self.data, "time_zone": "Europe/London"})
        self.assertEqual(response.status_code, 302)
        updated = Event.objects.get(pk=event.pk)
        self.assertEqual(updated.time_zone, "Europe/London")
        self.assertEqual(updated.registration_deadline, event.registration_deadline)
        self.assertEqual(updated.task_deadline, event.task_deadline)
        self.assertEqual(updated.announcement_at, event.announcement_at)
        self.assertEqual(updated.starts_at, event.starts_at)
        self.assertContains(self.client.get(url), 'value="2027-12-24T17:00:00"')

    def test_edited_time_uses_new_zone(self):
        event = self.create_event()
        url = reverse("admin:events_event_change", args=[event.pk])
        response = self.client.post(
            url, {**self.data, "time_zone": "Europe/London", "starts_at": "2027-12-24T19:00"}
        )
        self.assertEqual(response.status_code, 302)
        updated = Event.objects.get(pk=event.pk)
        self.assertEqual(updated.starts_at, datetime(2027, 12, 24, 19, tzinfo=UTC))
        self.assertEqual(updated.announcement_at, event.announcement_at)

    def test_invalid_zone_and_ambiguous_time_are_rejected(self):
        for changes in (
            {"time_zone": "Europe/Unknown"},
            {"registration_deadline": "2027-10-31T02:30"},
        ):
            with self.subTest(changes=changes):
                response = self.client.post(self.add_url, {**self.data, **changes})
                self.assertEqual(response.status_code, 200)
                self.assertFalse(Event.objects.exists())

    def test_admin_requires_event_permissions_and_second_factor(self):
        self.staff.user_permissions.clear()
        self.assertEqual(self.client.get(self.add_url).status_code, 403)
        session = self.client.session
        session.pop("verified_key_id")
        session.save()
        self.assertEqual(self.client.get(self.add_url).status_code, 302)


    def test_failed_email_list_is_read_only_and_excludes_other_jobs(self):
        event = self.create_event()
        url = reverse("admin:events_emailjob_changelist")
        self.assertEqual(self.client.get(url).status_code, 403)
        self.staff.user_permissions.add(
            Permission.objects.get(content_type__app_label="events", codename="view_emailjob")
        )
        failed = EmailJob.objects.create(
            event=event,
            recipient="rejected@example.org",
            trigger=EventPhase.TASK_ALLOCATION,
            status=EmailJob.Status.FAILED,
            failure_reason=EmailJob.FailureReason.RECIPIENT_REJECTED,
            attempts=1,
            last_attempt_at=event.registration_deadline,
        )
        for status in (EmailJob.Status.SENT, EmailJob.Status.PENDING):
            EmailJob.objects.create(
                event=event,
                recipient=f"{status}@example.org",
                trigger=EventPhase.TASK_ALLOCATION,
                status=status,
            )

        listing = self.client.get(url)
        self.assertContains(listing, "Fehlgeschlagene E-Mails")
        self.assertContains(listing, "rejected@example.org")
        self.assertContains(listing, "Empfängeradresse abgelehnt")
        self.assertContains(listing, "Anmeldeschluss")
        self.assertContains(listing, "01.12.2027 18:00 CET")
        self.assertContains(listing, event.title)
        self.assertNotContains(listing, "pending@example.org")
        self.assertNotContains(listing, "sent@example.org")
        self.assertEqual(listing.context["cl"].result_count, 1)
        self.assertEqual(self.client.get(reverse("admin:events_emailjob_add")).status_code, 403)
        change_url = reverse("admin:events_emailjob_change", args=[failed.pk])
        self.assertEqual(self.client.post(change_url, {}).status_code, 403)
        delete_url = reverse("admin:events_emailjob_delete", args=[failed.pk])
        self.assertEqual(self.client.post(delete_url, {"post": "yes"}).status_code, 403)
        self.assertTrue(EmailJob.objects.filter(pk=failed.pk).exists())
