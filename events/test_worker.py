from datetime import UTC, datetime
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from .models import Event


class WorkerCommandTests(TestCase):
    def run_cycle(self, *args):
        output = StringIO()
        call_command("run_worker", *args, stdout=output)
        return output.getvalue()

    def test_empty_cycle_finishes_at_the_supplied_time(self):
        output = self.run_cycle("--at", "2027-12-01T18:00:00+01:00")
        self.assertIn("2027-12-01T17:00:00+00:00", output)
        self.assertIn("Events checked: 0", output)
        self.assertIn("Deadlines due: 0", output)

    def test_cycle_uses_the_supplied_time_for_each_event(self):
        event = Event.objects.create(
            title="Christmas 2027",
            registration_deadline=datetime(2027, 12, 1, 17, tzinfo=UTC),
            task_deadline=datetime(2027, 12, 10, 17, tzinfo=UTC),
            announcement_at=datetime(2027, 12, 22, 17, tzinfo=UTC),
            starts_at=datetime(2027, 12, 24, 17, tzinfo=UTC),
        )
        before = self.run_cycle("--at", "2027-12-01T16:59:59Z")
        at_deadline = self.run_cycle("--at", "2027-12-01T18:00:00+01:00")
        self.assertIn(f"Event {event.pk}: registration", before)
        self.assertIn(f"Event {event.pk}: task_allocation", at_deadline)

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

        after_both = self.run_cycle("--at", "2027-12-26T00:00:00Z")
        self.assertIn("Deadlines due: 8", after_both)
        self.assertIn(f"Due 2027-12-25T17:00:00+00:00: event {later.pk}, celebration", after_both)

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
