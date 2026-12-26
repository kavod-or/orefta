from django.core.management.base import BaseCommand, CommandError

from events.worker import MAX_DRAW_ATTEMPTS, pending_draws


class Command(BaseCommand):
    help = "Restart a stopped draw for one event on the next worker cycle."

    def add_arguments(self, parser):
        parser.add_argument("event_id", type=int)

    def handle(self, event_id, **options):
        restarted = pending_draws().filter(
            event_id=event_id, draw_failures=MAX_DRAW_ATTEMPTS,
        ).update(draw_failures=0, next_draw_attempt_at=None)
        if not restarted:
            raise CommandError("No stopped draw for this event.")
        self.stdout.write(f"Draw queued for event {event_id}.")
