from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from email import policy
from email.parser import BytesParser
from io import StringIO
from pathlib import Path
from smtplib import SMTPRecipientsRefused, SMTPResponseException
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings

from .draw import draw
from .email_delivery import registration_closed_message
from .models import (
    Allocation, CompletedDeadline, EmailJob, Event, EventPhase, FrozenRegistration, GroupMember,
    GroupAssignment, GuestRegistration, HostRegistration, Registration, Travel,
)
from .worker import EmailRecipient, complete_deadline, due_deadlines, due_draws


def create_event():
    return Event.objects.create(
        title="Christmas 2027",
        registration_deadline=datetime(2027, 12, 1, 17, tzinfo=UTC),
        task_deadline=datetime(2027, 12, 10, 17, tzinfo=UTC),
        announcement_at=datetime(2027, 12, 22, 17, tzinfo=UTC),
        starts_at=datetime(2027, 12, 24, 17, tzinfo=UTC),
    )


class WorkerCommandTests(TestCase):
    def run_cycle(self, *args):
        output = StringIO()
        call_command("run_worker", *args, stdout=output)
        return output.getvalue()

    def test_loop_rejects_a_fixed_timestamp(self):
        with self.assertRaises(CommandError):
            self.run_cycle("--loop", "--at", "2027-12-01T18:00:00Z")

    def test_empty_cycle_finishes_at_the_supplied_time(self):
        output = self.run_cycle("--at", "2027-12-01T18:00:00+01:00")
        self.assertIn("2027-12-01T17:00:00+00:00", output)
        self.assertIn("Events checked: 0", output)
        self.assertIn("Deadlines due: 0", output)

    def test_cycle_uses_the_supplied_time_for_each_event(self):
        event = create_event()
        before = self.run_cycle("--at", "2027-12-01T16:59:59Z")
        self.assertFalse(Allocation.objects.exists())
        at_deadline = self.run_cycle("--at", "2027-12-01T18:00:00+01:00")
        self.assertIn(f"Event {event.pk}: registration", before)
        self.assertIn(f"Event {event.pk}: task_allocation", at_deadline)
        self.assertIn(f"Draw complete: event {event.pk}", at_deadline)
        self.assertEqual(Allocation.objects.get().deadline.event, event)

    def test_restart_after_freeze_resumes_draw_at_original_cutoff(self):
        event = create_event()
        deadline, = due_deadlines([event], event.registration_deadline)
        self.assertTrue(complete_deadline(deadline))
        event.registration_deadline += timedelta(days=1)
        event.save(update_fields=["registration_deadline"])

        self.run_cycle("--at", "2027-12-01T16:59:59Z")
        self.assertFalse(Allocation.objects.exists())
        output = self.run_cycle("--at", "2027-12-01T17:00:00Z")
        self.assertIn("Deadlines due: 0", output)
        self.assertEqual(Allocation.objects.get().deadline.scheduled_at, deadline.scheduled_at)

    def test_legacy_completion_without_frozen_list_is_not_an_empty_draw(self):
        event = create_event()
        CompletedDeadline.objects.create(
            event=event, phase=EventPhase.TASK_ALLOCATION, scheduled_at=event.registration_deadline,
        )
        self.run_cycle("--at", event.registration_deadline.isoformat())
        self.assertFalse(Allocation.objects.exists())

    def test_deadlines_are_ordered_across_events_and_include_the_cutoff(self):
        later = Event.objects.create(
            title="Later celebration",
            registration_deadline=datetime(2027, 12, 5, 17, tzinfo=UTC),
            task_deadline=datetime(2027, 12, 15, 17, tzinfo=UTC),
            announcement_at=datetime(2027, 12, 23, 17, tzinfo=UTC),
            starts_at=datetime(2027, 12, 25, 17, tzinfo=UTC),
        )
        earlier = Event.objects.create(
            title="Earlier celebration",
            registration_deadline=datetime(2027, 12, 1, 17, tzinfo=UTC),
            task_deadline=datetime(2027, 12, 10, 17, tzinfo=UTC),
            announcement_at=datetime(2027, 12, 22, 17, tzinfo=UTC),
            starts_at=datetime(2027, 12, 24, 17, tzinfo=UTC),
        )

        output = self.run_cycle("--at", "2027-12-10T18:00:00+01:00")
        due = [line for line in output.splitlines() if line.startswith("Due ")]
        self.assertEqual(
            due,
            [
                f"Due 2027-12-01T17:00:00+00:00: event {earlier.pk}, task_allocation",
                f"Due 2027-12-05T17:00:00+00:00: event {later.pk}, task_allocation",
                f"Due 2027-12-10T17:00:00+00:00: event {earlier.pk}, awaiting_announcement",
            ],
        )
        self.assertIn("Deadlines due: 3", output)
        self.assertEqual(Allocation.objects.count(), 2)

        after_both = self.run_cycle("--at", "2027-12-26T00:00:00Z")
        self.assertIn("Deadlines due: 5", after_both)
        self.assertEqual(CompletedDeadline.objects.count(), 8)
        self.assertEqual(Allocation.objects.count(), 2)
        self.assertIn(f"Due 2027-12-25T17:00:00+00:00: event {later.pk}, celebration", after_both)

    def test_completed_deadline_stays_complete_after_rescheduling(self):
        event = create_event()
        self.run_cycle("--at", "2027-12-01T17:00:00Z")
        completed = CompletedDeadline.objects.get(event=event)
        self.assertEqual(completed.phase, EventPhase.TASK_ALLOCATION)
        self.assertEqual(completed.scheduled_at, event.registration_deadline)
        self.assertIn("Deadlines due: 0", self.run_cycle("--at", "2027-12-01T17:00:00Z"))

        event.registration_deadline = datetime(2027, 12, 2, 17, tzinfo=UTC)
        event.save(update_fields=["registration_deadline"])
        self.assertIn("Deadlines due: 0", self.run_cycle("--at", "2027-12-02T17:00:00Z"))
        completed.refresh_from_db()
        self.assertEqual(completed.scheduled_at, datetime(2027, 12, 1, 17, tzinfo=UTC))
        self.assertEqual(CompletedDeadline.objects.count(), 1)

    def test_failed_transaction_leaves_deadline_pending_for_retry(self):
        event = create_event()
        save_completion = CompletedDeadline.objects.get_or_create

        def fail_after_write(**kwargs):
            save_completion(**kwargs)
            raise DatabaseError("Simulated failure after writing the completion")

        with patch.object(CompletedDeadline.objects, "get_or_create", side_effect=fail_after_write):
            with self.assertRaises(DatabaseError):
                self.run_cycle("--at", "2027-12-01T17:00:00Z")

        self.assertFalse(CompletedDeadline.objects.filter(event=event).exists())
        self.assertIn("Deadlines due: 1", self.run_cycle("--at", "2027-12-01T17:00:00Z"))
        self.assertEqual(CompletedDeadline.objects.filter(event=event).count(), 1)

    def test_default_clock_is_read_once_per_cycle(self):
        now = datetime(2027, 12, 1, 17, tzinfo=UTC)
        with patch("django.utils.timezone.now", return_value=now) as clock:
            output = self.run_cycle()
        clock.assert_called_once()
        self.assertIn(now.isoformat(), output)

    def test_invalid_or_ambiguous_time_is_rejected(self):
        for value in ("invalid", "2027-12-01T18:00:00"):
            with self.subTest(value=value), self.assertRaises(CommandError):
                self.run_cycle("--at", value)


class EmailJobTests(TestCase):
    def setUp(self):
        self.event = create_event()
        self.deadline, = due_deadlines([self.event], self.event.registration_deadline)
        self.registration = Registration.objects.create(event=self.event)
        self.recipient = EmailRecipient("host@example.org", registration_id=self.registration.pk)

    def test_completion_queues_one_job_without_rendering_the_message(self):
        self.assertTrue(complete_deadline(self.deadline, recipients=[self.recipient]))
        self.assertFalse(complete_deadline(self.deadline, recipients=[self.recipient]))

        job = EmailJob.objects.get()
        self.assertEqual(job.event, self.event)
        self.assertEqual(job.recipient, self.recipient.email)
        self.assertEqual(job.trigger, EventPhase.TASK_ALLOCATION)
        self.assertEqual(job.registration, self.registration)
        self.assertFalse(hasattr(job, "body"))

    def test_worker_delivers_current_details_once_to_the_local_mailbox(self):
        self.event.task_deadline = datetime(2027, 12, 9, 15, tzinfo=UTC)
        self.event.save(update_fields=["task_deadline"])
        complete_deadline(self.deadline, recipients=[self.recipient])
        job = EmailJob.objects.get()
        self.event.title = "Weihnachten 2027"
        self.event.task_deadline = datetime(2027, 12, 10, 17, tzinfo=UTC)
        self.event.save(update_fields=["title", "task_deadline"])

        with TemporaryDirectory() as mailbox, override_settings(
            EMAIL_BACKEND="django.core.mail.backends.filebased.EmailBackend",
            EMAIL_FILE_PATH=mailbox,
        ):
            for _ in range(2):
                call_command("run_worker", "--at", "2027-12-01T17:00:00Z", stdout=StringIO())
            message_file, = Path(mailbox).iterdir()
            message = BytesParser(policy=policy.default).parsebytes(message_file.read_bytes())

        self.assertEqual(message["From"], "Orefta <orefta@localhost>")
        self.assertEqual(message["To"], self.recipient.email)
        self.assertEqual(message["Message-ID"], f"<orefta-{job.pk}@localhost>")
        self.assertEqual(message["Subject"], "Orefta – Die Anmeldung für Weihnachten 2027 ist geschlossen")
        self.assertIn(
            "Die Aufgabenverteilung läuft bis zum 10. Dezember 2027 um 18:00 Uhr.",
            message.get_content(),
        )
        job.refresh_from_db()
        self.assertEqual(job.status, EmailJob.Status.SENT)
        self.assertEqual(job.attempts, 1)
        self.assertIsNotNone(job.sent_at)

    def run_delivery_at(self, instant):
        call_command("run_worker", "--at", instant.isoformat(), stdout=StringIO())

    def test_transient_failure_retries_at_the_scheduled_time(self):
        complete_deadline(self.deadline, recipients=[self.recipient])
        job = EmailJob.objects.get()
        original_id = registration_closed_message(job).extra_headers["Message-ID"]
        start = self.event.registration_deadline
        refusal = SMTPRecipientsRefused({self.recipient.email: (450, b"Try later")})

        with patch("events.email_delivery.EmailMessage.send", side_effect=[refusal, 1]) as send:
            self.run_delivery_at(start)
            job.refresh_from_db()
            self.assertEqual(job.status, EmailJob.Status.PENDING)
            self.assertEqual(job.next_attempt_at, start + timedelta(minutes=1))
            self.assertIsNone(job.sent_at)
            self.run_delivery_at(start + timedelta(seconds=59))
            self.assertEqual(send.call_count, 1)
            self.run_delivery_at(start + timedelta(minutes=1))
            self.assertEqual(send.call_count, 2)

        job.refresh_from_db()
        self.assertEqual(job.status, EmailJob.Status.SENT)
        self.assertEqual(job.attempts, 2)
        self.assertIsNone(job.next_attempt_at)
        self.assertEqual(registration_closed_message(job).extra_headers["Message-ID"], original_id)

    def test_retries_stop_after_four_attempts(self):
        complete_deadline(self.deadline, recipients=[self.recipient])
        job = EmailJob.objects.get()
        instant = self.event.registration_deadline
        with patch("events.email_delivery.EmailMessage.send", side_effect=OSError) as send:
            for attempt, delay in enumerate((1, 5, 15), start=1):
                self.run_delivery_at(instant)
                job.refresh_from_db()
                self.assertEqual(job.attempts, attempt)
                instant += timedelta(minutes=delay)
                self.assertEqual(job.next_attempt_at, instant)
            self.run_delivery_at(instant)
            self.run_delivery_at(instant + timedelta(hours=1))
            self.assertEqual(send.call_count, 4)

        job.refresh_from_db()
        self.assertEqual(job.status, EmailJob.Status.FAILED)
        self.assertEqual(job.attempts, 4)
        self.assertEqual(job.last_attempt_at, instant)
        self.assertEqual(job.failure_reason, EmailJob.FailureReason.RETRIES_EXHAUSTED)
        self.assertIsNone(job.next_attempt_at)

    def test_permanent_rejection_is_not_retried(self):
        complete_deadline(self.deadline, recipients=[self.recipient])
        start = self.event.registration_deadline
        refusal = SMTPRecipientsRefused({self.recipient.email: (550, b"Unknown recipient")})
        with patch("events.email_delivery.EmailMessage.send", side_effect=refusal) as send:
            self.run_delivery_at(start)
            self.run_delivery_at(start + timedelta(hours=1))
            self.assertEqual(send.call_count, 1)

        job = EmailJob.objects.get()
        self.assertEqual(job.status, EmailJob.Status.FAILED)
        self.assertEqual(job.last_attempt_at, start)
        self.assertEqual(job.failure_reason, EmailJob.FailureReason.RECIPIENT_REJECTED)
        self.assertIsNone(job.next_attempt_at)

    def test_server_reply_controls_retry_even_for_oserror_subclasses(self):
        complete_deadline(self.deadline, recipients=[self.recipient])
        start = self.event.registration_deadline
        errors = [SMTPResponseException(421, b"Unavailable"), SMTPResponseException(554, b"Rejected")]
        with patch("events.email_delivery.EmailMessage.send", side_effect=errors):
            self.run_delivery_at(start)
            self.assertEqual(EmailJob.objects.get().next_attempt_at, start + timedelta(minutes=1))
            self.run_delivery_at(start + timedelta(minutes=1))
        self.assertEqual(EmailJob.objects.get().status, EmailJob.Status.FAILED)

    def test_rollback_removes_both_the_completion_and_its_job(self):
        with transaction.atomic():
            complete_deadline(self.deadline, recipients=[self.recipient])
            self.assertTrue(EmailJob.objects.exists())
            transaction.set_rollback(True)

        self.assertFalse(CompletedDeadline.objects.exists())
        self.assertFalse(EmailJob.objects.exists())

    def test_failed_job_write_leaves_the_deadline_pending(self):
        with patch.object(EmailJob.objects, "create", side_effect=DatabaseError):
            with self.assertRaises(DatabaseError):
                complete_deadline(self.deadline, recipients=[self.recipient])

        self.assertFalse(CompletedDeadline.objects.exists())
        self.assertTrue(complete_deadline(self.deadline, recipients=[self.recipient]))
        self.assertEqual(EmailJob.objects.count(), 1)


class HostDrawNotificationTests(TestCase):
    def setUp(self):
        self.event = create_event()
        self.cutoff = self.event.registration_deadline
        self.before = self.cutoff - timedelta(seconds=1)

    def host(self, email, *, confirmed=True, cancelled=False):
        registration = Registration.objects.create(
            event=self.event, email=email,
            email_confirmed_at=self.before if confirmed else None,
            cancelled_at=self.before if cancelled else None,
        )
        return HostRegistration.objects.create(registration=registration, capacity=2)

    def run_worker(self):
        call_command("run_worker", "--at", self.cutoff.isoformat(), stdout=StringIO())

    def test_worker_notifies_each_eligible_host_once_and_only_hosts(self):
        hosts = [self.host("first@example.org"), self.host("second@example.org")]
        self.host("cancelled@example.org", cancelled=True)
        self.host("unconfirmed@example.org", confirmed=False)
        GuestRegistration.objects.create(
            registration=Registration.objects.create(
                event=self.event, email="guest@example.org", email_confirmed_at=self.before,
            ),
            first_name="Ada", last_name="Meyer",
        )
        self.run_worker()
        self.run_worker()

        assigned = Allocation.objects.get().assignments.get().host.registration
        messages = {message.to[0]: message for message in mail.outbox}
        self.assertEqual(len(mail.outbox), 2)
        self.assertCountEqual(messages, [host.email for host in hosts])
        jobs = EmailJob.objects.filter(trigger=EmailJob.HOST_DRAW)
        self.assertCountEqual(
            jobs.values_list("registration_id", flat=True), [host.registration_id for host in hosts],
        )
        for recipient, message in messages.items():
            self.assertEqual(
                message.subject, "Orefta – Die Anmeldung für Christmas 2027 ist geschlossen",
            )
            self.assertIn("10. Dezember 2027 um 18:00 Uhr", message.body)
            self.assertNotIn("Ada", message.body)
            self.assertNotIn("Meyer", message.body)
            self.assertNotIn("/access/", message.body)
            if recipient == assigned.email:
                self.assertIn("persönlichen Link", message.body)
                self.assertIn("Essensbeiträge", message.body)
                self.assertIn("Wegbeschreibung", message.body)
            else:
                self.assertIn("Du musst im Moment nichts tun.", message.body)
                self.assertNotIn("Essensbeiträge", message.body)

    def test_delivery_uses_current_assignment_and_deadline(self):
        host = self.host("host@example.org")
        for _ in range(2):
            GuestRegistration.objects.create(
                registration=Registration.objects.create(event=self.event, email_confirmed_at=self.before),
            )
        with patch("events.management.commands.run_worker.deliver_pending_emails", return_value=0):
            self.run_worker()
        self.assertEqual(EmailJob.objects.get().registration_id, host.registration_id)
        self.assertEqual(GroupAssignment.objects.count(), 2)
        GroupAssignment.objects.update(host=None)
        self.event.task_deadline += timedelta(days=1)
        self.event.save(update_fields=["task_deadline"])

        self.run_worker()
        message, = mail.outbox
        self.assertIn("11. Dezember 2027 um 18:00 Uhr", message.body)
        self.assertIn("Du musst im Moment nichts tun.", message.body)

    def test_failed_notification_write_rolls_back_draw_and_retry_queues_one_job(self):
        self.host("host@example.org")
        with (
            patch.object(EmailJob.objects, "bulk_create", side_effect=DatabaseError),
            self.assertLogs("events.worker", level="ERROR"),
        ):
            self.run_worker()
        self.assertFalse(Allocation.objects.exists())
        self.assertFalse(EmailJob.objects.filter(trigger=EmailJob.HOST_DRAW).exists())
        retry = self.cutoff + timedelta(minutes=1)
        call_command("run_worker", "--at", retry.isoformat(), stdout=StringIO())
        self.assertEqual(Allocation.objects.count(), 1)
        self.assertEqual(EmailJob.objects.get(trigger=EmailJob.HOST_DRAW).status, EmailJob.Status.SENT)


@override_settings(ADMIN_NOTIFICATION_EMAIL="organizer@example.org")
class DrawRetryTests(TestCase):
    def setUp(self):
        self.event = create_event()
        self.start = self.event.registration_deadline
        self.host = HostRegistration.objects.create(
            registration=Registration.objects.create(
                event=self.event, email_confirmed_at=self.start - timedelta(seconds=1),
            ),
            capacity=2,
        )
        guest = GuestRegistration.objects.create(
            registration=Registration.objects.create(
                event=self.event, email_confirmed_at=self.start - timedelta(seconds=1),
            ),
        )
        GroupMember.objects.create(guest=guest, first_name="Ada", last_name="Meyer")

    def run_at(self, instant):
        call_command("run_worker", "--at", instant.isoformat(), stdout=StringIO())

    def test_write_failure_alerts_admin_and_retry_uses_the_frozen_inputs(self):
        with patch("events.allocations.assign_identifiers", side_effect=DatabaseError("private")):
            with self.assertLogs("events.worker", level="ERROR") as logs:
                self.run_at(self.start)
        self.assertNotIn("private", logs.output[0])
        self.assertFalse(Allocation.objects.exists())
        self.assertFalse(GroupAssignment.objects.exists())
        message, = mail.outbox
        self.assertEqual(message.to, ["organizer@example.org"])
        self.assertEqual(message.subject, "Orefta – Auslosung für Christmas 2027 fehlgeschlagen")
        self.assertIn("automatisch erneut", message.body)
        self.assertNotIn("private", message.body)
        self.assertEqual(EmailJob.objects.get().status, EmailJob.Status.SENT)

        self.host.capacity = 1
        self.host.save()
        self.run_at(self.start + timedelta(seconds=59))
        self.assertFalse(Allocation.objects.exists())
        self.run_at(self.start + timedelta(minutes=1))
        self.run_at(self.start + timedelta(minutes=2))
        assignment = Allocation.objects.get().assignments.get()
        self.assertEqual(assignment.host.registration, self.host.registration)
        self.assertEqual(assignment.identifier, "A")
        self.assertEqual(assignment.people.count(), 2)
        self.assertEqual(len(mail.outbox), 1)
        deadline = CompletedDeadline.objects.get()
        self.assertEqual(deadline.draw_failures, 0)
        self.assertIsNone(deadline.next_draw_attempt_at)

    def test_stop_after_four_failures_and_restart_only_the_selected_event(self):
        other = create_event()
        instant = self.start
        with patch("events.allocations.draw", side_effect=RuntimeError) as solver:
            with self.assertLogs("events.worker", level="ERROR"):
                self.run_at(instant)
                for delay in (1, 5, 15):
                    instant += timedelta(minutes=delay)
                    self.run_at(instant - timedelta(seconds=1))
                    deadline = CompletedDeadline.objects.get(event=self.event)
                    self.assertEqual(deadline.next_draw_attempt_at, instant)
                    self.run_at(instant)
            self.run_at(instant + timedelta(hours=1))
            self.assertEqual(solver.call_count, 8)

        self.assertFalse(Allocation.objects.exists())
        self.assertEqual(len(mail.outbox), 4)
        for event in (self.event, other):
            jobs = EmailJob.objects.filter(event=event).order_by("pk")
            self.assertEqual(
                list(jobs.values_list("trigger", flat=True)),
                [EmailJob.DRAW_FAILED, EmailJob.DRAW_STOPPED],
            )
            self.assertEqual(CompletedDeadline.objects.get(event=event).draw_failures, 4)
        self.assertIn("viermal fehlgeschlagen", mail.outbox[-1].body)
        self.assertIn("manuell neu", mail.outbox[-1].body)

        call_command("retry_draw", self.event.pk, stdout=StringIO())
        self.run_at(instant + timedelta(hours=1))
        self.assertEqual(Allocation.objects.get().deadline.event, self.event)
        with self.assertRaises(CommandError):
            call_command("retry_draw", self.event.pk, stdout=StringIO())

    def test_failure_does_not_block_another_event_or_duplicate_the_first_alert(self):
        other = create_event()
        empty_result = draw({}, {}, offered_seats={}, requested_seats={})
        with patch("events.allocations.draw", side_effect=[RuntimeError, empty_result]):
            with self.assertLogs("events.worker", level="ERROR"):
                self.run_at(self.start)
        self.assertEqual(Allocation.objects.get().deadline.event, other)
        self.assertEqual(EmailJob.objects.get().event, self.event)
        self.run_at(self.start)
        self.assertEqual(len(mail.outbox), 1)

    def test_alert_write_failure_rolls_back_retry_state(self):
        with (
            patch("events.allocations.draw", side_effect=RuntimeError),
            patch.object(EmailJob.objects, "create", side_effect=DatabaseError),
            self.assertLogs("events.worker", level="ERROR"),
            self.assertRaises(DatabaseError),
        ):
            self.run_at(self.start)
        deadline = CompletedDeadline.objects.get()
        self.assertEqual(deadline.draw_failures, 0)
        self.assertIsNone(deadline.next_draw_attempt_at)
        self.assertFalse(Allocation.objects.exists())
        self.run_at(self.start)
        self.assertEqual(Allocation.objects.count(), 1)


class WorkerLoopTests(TransactionTestCase):
    def test_restart_preserves_allocation_and_identifiers_without_rerunning_solver(self):
        event = create_event()
        before = event.registration_deadline - timedelta(seconds=1)
        host = HostRegistration.objects.create(
            registration=Registration.objects.create(
                event=event, email="host@example.org", email_confirmed_at=before,
            ),
            capacity=3,
        )
        guest = GuestRegistration.objects.create(
            registration=Registration.objects.create(event=event, email_confirmed_at=before),
        )
        member = GroupMember.objects.create(guest=guest, first_name="Ada", last_name="Meyer")
        GroupMember.objects.create(guest=guest, first_name="Ben", last_name="Meyer")
        for travel in (Travel.OFFER, Travel.REQUEST):
            GuestRegistration.objects.create(
                registration=Registration.objects.create(event=event, email_confirmed_at=before),
                travel=travel, seats=1,
            )
        instant = event.registration_deadline.isoformat()
        call_command("run_worker", "--at", instant, stdout=StringIO())
        allocation = Allocation.objects.get()
        assigned = allocation.assignments.get(group__registration=guest.registration)
        self.assertEqual(allocation.assignments.pending_venues().count(), 2)
        self.assertEqual(allocation.assignments.pending_rides().count(), 1)
        self.assertEqual(assigned.host.registration, host.registration)
        self.assertEqual(assigned.identifier, "A")
        self.assertEqual(assigned.people.get(member=member).number, 2)

        connections.close_all()
        with patch("events.allocations.draw") as solver:
            call_command("run_worker", "--at", instant, stdout=StringIO())
            solver.assert_not_called()
        self.assertEqual(Allocation.objects.get(), allocation)
        reloaded = allocation.assignments.get(group__registration=guest.registration)
        self.assertEqual(reloaded, assigned)
        self.assertEqual(reloaded.identifier, "A")
        self.assertEqual(reloaded.people.get(member=member).number, 2)
        self.assertEqual(EmailJob.objects.get().status, EmailJob.Status.SENT)
        self.assertEqual(len(mail.outbox), 1)

    def test_loop_runs_immediately_and_refreshes_the_clock_every_30_seconds(self):
        create_event()
        start = datetime(2027, 12, 1, 16, 59, 30, tzinfo=UTC)
        output = StringIO()
        command = "events.management.commands.run_worker"
        with (
            patch(f"{command}.timezone") as clock,
            patch(f"{command}.monotonic", side_effect=[0, 0, 30, 30]),
            patch(f"{command}.sleep", side_effect=[None, KeyboardInterrupt]) as wait,
            self.assertRaises(KeyboardInterrupt),
        ):
            clock.now.side_effect = [start, start + timedelta(seconds=30)]
            call_command("run_worker", "--loop", stdout=output)

        self.assertEqual(wait.call_count, 2)
        wait.assert_called_with(30)
        self.assertIn("Deadlines due: 0", output.getvalue())
        self.assertIn("Deadlines due: 1", output.getvalue())
        self.assertEqual(CompletedDeadline.objects.count(), 1)
        self.assertEqual(Allocation.objects.count(), 1)


class FrozenRegistrationTests(TestCase):
    def setUp(self):
        self.event = create_event()
        self.cutoff = self.event.registration_deadline
        self.before = self.cutoff - timedelta(seconds=1)
        self.deadline, = due_deadlines([self.event], self.cutoff)

    def test_freeze_only_active_roles_and_keep_original_draw_inputs(self):
        def register(confirmed=self.before, cancelled=None):
            return Registration.objects.create(
                event=self.event, email_confirmed_at=confirmed, cancelled_at=cancelled,
            )

        host = HostRegistration.objects.create(registration=register(), capacity=4)
        guest = GuestRegistration.objects.create(registration=register(), travel=Travel.REQUEST, seats=2)
        GroupMember.objects.create(guest=guest, first_name="Ada", last_name="Meyer")
        GuestRegistration.objects.create(registration=register(confirmed=None))
        GuestRegistration.objects.create(registration=register(confirmed=self.cutoff))
        GuestRegistration.objects.create(registration=register(cancelled=self.before))
        GuestRegistration.objects.create(registration=Registration.objects.create(
            event=create_event(), email_confirmed_at=self.before,
        ))

        self.assertTrue(complete_deadline(self.deadline))
        host.capacity = 1
        host.save()
        guest.members.all().delete()
        guest.travel = Travel.INDEPENDENT
        guest.seats = None
        guest.save()
        self.assertFalse(complete_deadline(self.deadline))

        frozen = CompletedDeadline.objects.get().frozenregistration_set
        self.assertEqual(frozen.count(), 2)
        self.assertEqual(frozen.get(registration=host.registration).host_capacity, 4)
        group = frozen.get(registration=guest.registration)
        self.assertEqual((group.group_size, group.travel, group.seats), (2, Travel.REQUEST, 2))

    def test_failed_freeze_rolls_back_completion_and_allows_retry(self):
        with patch.object(FrozenRegistration.objects, "bulk_create", side_effect=DatabaseError):
            with self.assertRaises(DatabaseError):
                complete_deadline(self.deadline)
        self.assertFalse(CompletedDeadline.objects.exists())
        self.assertTrue(complete_deadline(self.deadline))


class ConcurrentConfirmationTests(TransactionTestCase):
    def setUp(self):
        self.event = create_event()
        self.registration = Registration.objects.create(event=self.event)
        GuestRegistration.objects.create(registration=self.registration)
        self.deadline, = due_deadlines([self.event], self.event.registration_deadline)
        self.waiting = Barrier(2)
        self.clock = self.enterContext(patch("django.utils.timezone.now"))
        self.clock.return_value = self.event.registration_deadline - timedelta(seconds=1)

    def run_in_parallel(self, action, *args):
        # Signal just before the second connection requests the event lock.
        def wait_for_lock(execute, sql, params, many, context):
            if "FOR UPDATE" in sql:
                self.waiting.wait(timeout=10)
            return execute(sql, params, many, context)

        try:
            with connections["default"].execute_wrapper(wait_for_lock):
                return action(*args)
        finally:
            connections.close_all()

    def test_confirmation_waiting_for_worker_rechecks_cutoff(self):
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                self.assertTrue(complete_deadline(self.deadline))
                job = pool.submit(self.run_in_parallel, self.registration.confirm_email)
                self.waiting.wait(timeout=10)
                self.clock.return_value = self.event.registration_deadline
            job.result(timeout=15)

        self.registration.refresh_from_db()
        self.assertIsNone(self.registration.email_confirmed_at)
        self.assertFalse(FrozenRegistration.objects.exists())

    def test_worker_includes_confirmation_committed_while_waiting(self):
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                self.registration.confirm_email()
                self.clock.return_value = self.event.registration_deadline
                job = pool.submit(self.run_in_parallel, complete_deadline, self.deadline)
                self.waiting.wait(timeout=10)
            self.assertTrue(job.result(timeout=15))

        self.assertEqual(FrozenRegistration.objects.get().registration, self.registration)


class ConcurrentWorkerTests(TransactionTestCase):
    def run_competing_workers(self, event):
        selected = Barrier(2)

        def select_draws(instant):
            pending = list(due_draws(instant))
            selected.wait(timeout=10)
            return pending

        def run_worker():
            try:
                call_command(
                    "run_worker", "--at", event.registration_deadline.isoformat(), stdout=StringIO(),
                )
            finally:
                connections.close_all()

        with (
            patch("events.management.commands.run_worker.due_draws", side_effect=select_draws),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            workers = [pool.submit(run_worker) for _ in range(2)]
            for worker in workers:
                worker.result(timeout=15)

    def test_two_workers_selecting_the_same_draw_run_the_solver_once(self):
        event = create_event()
        with patch("events.allocations.draw", wraps=draw) as solver:
            self.run_competing_workers(event)
        solver.assert_called_once()
        self.assertEqual(Allocation.objects.get().deadline.event, event)

    def test_two_workers_record_one_failure_and_one_alert(self):
        event = create_event()
        with (
            patch("events.allocations.draw", side_effect=RuntimeError) as solver,
            self.assertLogs("events.worker", level="ERROR"),
            override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"),
        ):
            self.run_competing_workers(event)
        solver.assert_called_once()
        self.assertEqual(CompletedDeadline.objects.get().draw_failures, 1)
        self.assertEqual(EmailJob.objects.get().trigger, EmailJob.DRAW_FAILED)
        self.assertEqual(len(mail.outbox), 1)

    def test_two_workers_complete_the_same_deadline_only_once(self):
        event = create_event()
        selected = Barrier(2)

        def run_worker():
            try:
                # Both workers must see the same pending deadline before either writes.
                deadline, = due_deadlines(Event.objects.all(), event.registration_deadline)
                selected.wait(timeout=10)
                return complete_deadline(deadline)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            workers = [pool.submit(run_worker) for _ in range(2)]
            results = [worker.result(timeout=15) for worker in workers]

        self.assertCountEqual(results, [True, False])
        self.assertEqual(CompletedDeadline.objects.filter(event=event).count(), 1)

    def test_rescheduled_deadline_is_rechecked_before_completion(self):
        event = create_event()
        deadline, = due_deadlines([event], event.registration_deadline)
        event.registration_deadline = datetime(2027, 12, 2, 17, tzinfo=UTC)
        event.save(update_fields=["registration_deadline"])

        self.assertFalse(complete_deadline(deadline))
        self.assertFalse(CompletedDeadline.objects.exists())
        current, = due_deadlines([event], event.registration_deadline)
        self.assertTrue(complete_deadline(current))
