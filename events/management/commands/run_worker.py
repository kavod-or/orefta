from datetime import UTC, datetime
from time import monotonic, sleep

from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections
from django.utils import timezone

from events.allocations import apply_draw
from events.email_delivery import deliver_pending_emails
from events.models import Event
from events.worker import complete_deadline, due_deadlines, due_draws


CHECK_INTERVAL_SECONDS = 30


class Command(BaseCommand):
    help = "Record due transitions, run draws and deliver queued emails once or every 30 seconds."

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--loop", action="store_true", help="Run continuously every 30 seconds.")
        mode.add_argument(
            "--at",
            help="ISO 8601 timestamp with a time zone offset. Defaults to the current time.",
        )

    def handle(self, at, loop, **options):
        if loop:
            self.run_continuously()
            return

        if at is None:
            timestamp = timezone.now()
        else:
            try:
                timestamp = datetime.fromisoformat(at)
            except ValueError:
                raise CommandError(
                    "Use an ISO 8601 timestamp, such as 2027-12-01T18:00:00+01:00."
                ) from None
            if timezone.is_naive(timestamp):
                raise CommandError("The timestamp must include a time zone offset.")

        self.run_cycle(timestamp)

    def run_continuously(self):
        while True:
            started = monotonic()
            close_old_connections()
            self.run_cycle(timezone.now())
            elapsed = monotonic() - started
            sleep(max(0, CHECK_INTERVAL_SECONDS - elapsed))

    def run_cycle(self, timestamp):
        instant = timestamp.astimezone(UTC)
        self.stdout.write(f"Worker cycle at {instant.isoformat()}")
        events = Event.objects.order_by("pk")
        for event in events:
            self.stdout.write(f"Event {event.pk}: {event.phase_at(instant)}")
        self.stdout.write(f"Events checked: {len(events)}")

        deadlines = due_deadlines(events, instant)
        completed = 0
        for deadline in deadlines:
            if not complete_deadline(deadline):
                continue
            completed += 1
            self.stdout.write(
                f"Due {deadline.scheduled_at.isoformat()}: "
                f"event {deadline.event_id}, {deadline.phase}"
            )
        self.stdout.write(f"Deadlines due: {completed}")
        for deadline in due_draws(instant):
            apply_draw(deadline)
            self.stdout.write(f"Draw complete: event {deadline.event_id}")

        sent = deliver_pending_emails(instant)
        self.stdout.write(f"Emails sent: {sent}")
