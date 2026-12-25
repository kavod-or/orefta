from datetime import UTC, datetime, timedelta

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase

from .models import Event, EventPhase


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


class EventTimeZoneTests(SimpleTestCase):
    def test_berlin_winter_and_summer_times_round_trip(self):
        event = Event()
        for month, utc_hour in ((1, 17), (7, 16)):
            with self.subTest(month=month):
                local_time = datetime(2027, month, 15, 18)
                stored = event.to_utc(local_time)
                self.assertEqual(stored, datetime(2027, month, 15, utc_hour, tzinfo=UTC))
                self.assertIs(stored.tzinfo, UTC)
                self.assertEqual(event.to_local_time(stored).replace(tzinfo=None), local_time)

    def test_conversion_uses_the_events_own_time_zone(self):
        event = Event(time_zone="Asia/Tokyo")
        self.assertEqual(
            event.to_utc(datetime(2027, 12, 24, 18)),
            datetime(2027, 12, 24, 9, tzinfo=UTC),
        )

    def test_invalid_time_zone_is_rejected(self):
        with self.assertRaises(ValidationError) as error:
            Event(time_zone="Europe/Unknown").full_clean()
        self.assertEqual(error.exception.error_dict["time_zone"][0].code, "invalid_time_zone")

    def test_clock_changes_reject_skipped_and_repeated_times(self):
        for local_time in (datetime(2027, 3, 28, 2, 30), datetime(2027, 10, 31, 2, 30)):
            with self.subTest(local_time=local_time):
                with self.assertRaises(ValidationError):
                    Event().to_utc(local_time)


class EventScheduleTests(SimpleTestCase):
    def setUp(self):
        self.event = Event(
            title="Christmas 2027",
            registration_deadline=datetime(2027, 12, 1, 17, tzinfo=UTC),
            task_deadline=datetime(2027, 12, 10, 17, tzinfo=UTC),
            announcement_at=datetime(2027, 12, 22, 17, tzinfo=UTC),
            starts_at=datetime(2027, 12, 24, 17, tzinfo=UTC),
        )

    def test_phase_changes_exactly_at_each_deadline(self):
        boundaries = (
            (
                self.event.registration_deadline,
                EventPhase.REGISTRATION,
                EventPhase.TASK_ALLOCATION,
            ),
            (
                self.event.task_deadline,
                EventPhase.TASK_ALLOCATION,
                EventPhase.AWAITING_ANNOUNCEMENT,
            ),
            (
                self.event.announcement_at,
                EventPhase.AWAITING_ANNOUNCEMENT,
                EventPhase.DESTINATION_ANNOUNCEMENT,
            ),
            (
                self.event.starts_at,
                EventPhase.DESTINATION_ANNOUNCEMENT,
                EventPhase.CELEBRATION,
            ),
        )
        for boundary, previous, current in boundaries:
            with self.subTest(boundary=boundary):
                before = boundary - timedelta(microseconds=1)
                self.assertEqual(self.event.phase_at(before), previous)
                self.assertEqual(self.event.phase_at(boundary), current)

    def test_phase_uses_the_same_instant_across_time_zones(self):
        local_start = self.event.to_local_time(self.event.starts_at)
        self.assertEqual(self.event.phase_at(local_start), EventPhase.CELEBRATION)
        after_start = local_start + timedelta(hours=1)
        self.assertEqual(self.event.phase_at(after_start), EventPhase.CELEBRATION)

    def test_phase_rejects_a_timestamp_without_a_time_zone(self):
        with self.assertRaises(ValueError):
            self.event.phase_at(datetime(2027, 12, 24, 18))

    def test_strictly_increasing_schedule_is_valid(self):
        self.event.full_clean()

    def test_equal_or_reversed_times_show_german_errors_on_the_later_field(self):
        cases = (
            (
                "task_deadline",
                self.event.registration_deadline,
                "Die Frist für die Aufgabenverteilung muss nach dem Anmeldeschluss liegen.",
            ),
            (
                "announcement_at",
                self.event.task_deadline,
                "Der Treffpunkt muss nach Ablauf der Frist für die Aufgabenverteilung "
                "bekannt gegeben werden.",
            ),
            (
                "starts_at",
                self.event.announcement_at,
                "Die Feier muss nach der Bekanntgabe des Treffpunkts beginnen.",
            ),
        )
        for field, previous, message in cases:
            original = getattr(self.event, field)
            for offset in (timedelta(0), timedelta(minutes=1)):
                with self.subTest(field=field, offset=offset):
                    setattr(self.event, field, previous - offset)
                    with self.assertRaises(ValidationError) as error:
                        self.event.full_clean()
                    self.assertEqual(error.exception.message_dict, {field: [message]})
            setattr(self.event, field, original)

    def test_reports_all_conflicts_at_once(self):
        self.event.task_deadline = self.event.registration_deadline
        self.event.announcement_at = self.event.registration_deadline
        self.event.starts_at = self.event.registration_deadline

        with self.assertRaises(ValidationError) as error:
            self.event.full_clean()
        self.assertEqual(
            set(error.exception.message_dict),
            {"task_deadline", "announcement_at", "starts_at"},
        )
