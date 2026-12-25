from datetime import UTC, datetime

from django.core.exceptions import ValidationError
from django.test import TestCase

from .models import Event


class EventTests(TestCase):
    def test_multiple_events_keep_their_own_schedule_and_time_zone(self):
        first = Event.objects.create(
            title="Christmas 2027",
            registration_deadline=datetime(2027, 12, 1, 17, tzinfo=UTC),
            task_deadline=datetime(2027, 12, 10, 17, tzinfo=UTC),
            announcement_at=datetime(2027, 12, 22, 17, tzinfo=UTC),
            starts_at=datetime(2027, 12, 24, 17, tzinfo=UTC),
        )
        second = Event.objects.create(
            title="Christmas 2028",
            time_zone="Europe/Vienna",
            registration_deadline=datetime(2028, 12, 1, 16, tzinfo=UTC),
            task_deadline=datetime(2028, 12, 10, 16, tzinfo=UTC),
            announcement_at=datetime(2028, 12, 22, 16, tzinfo=UTC),
            starts_at=datetime(2028, 12, 24, 16, tzinfo=UTC),
        )

        self.assertEqual(Event.objects.count(), 2)
        self.assertEqual(first.time_zone, "Europe/Berlin")
        for event in (first, second):
            saved = Event.objects.get(pk=event.pk)
            self.assertEqual(saved.title, event.title)
            self.assertEqual(saved.time_zone, event.time_zone)
            self.assertEqual(saved.registration_deadline, event.registration_deadline)
            self.assertEqual(saved.task_deadline, event.task_deadline)
            self.assertEqual(saved.announcement_at, event.announcement_at)
            self.assertEqual(saved.starts_at, event.starts_at)

    def test_event_requires_title_time_zone_and_all_four_timestamps(self):
        with self.assertRaises(ValidationError) as error:
            Event(time_zone="").full_clean()

        self.assertEqual(
            set(error.exception.message_dict),
            {
                "title",
                "time_zone",
                "registration_deadline",
                "task_deadline",
                "announcement_at",
                "starts_at",
            },
        )
