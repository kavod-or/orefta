from datetime import UTC, datetime

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from events.email_delivery import deliver_pending_emails
from events.models import Event
from events.worker import complete_deadline, due_deadlines


class Command(BaseCommand):
    help = "Record due transitions and deliver queued emails in a single worker cycle."

    def add_arguments(self, parser):
        parser.add_argument(
            "--at",
            help="ISO 8601 timestamp with a time zone offset. Defaults to the current time.",
        )

    def handle(self, at, **options):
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
        sent = deliver_pending_emails(instant)
        self.stdout.write(f"Emails sent: {sent}")
