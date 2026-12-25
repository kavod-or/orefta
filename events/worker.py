from datetime import datetime
from typing import NamedTuple

from django.db import transaction

from .models import CompletedDeadline, EventPhase


class DueDeadline(NamedTuple):
    scheduled_at: datetime
    event_id: int
    phase: EventPhase


def due_deadlines(events, instant):
    """Include only unfinished transitions at or before the cycle time."""
    completed = set(CompletedDeadline.objects.values_list("event_id", "phase"))
    due = []
    for event in events:
        for scheduled_at, phase in event.phase_transitions():
            if scheduled_at <= instant and (event.pk, phase) not in completed:
                due.append(DueDeadline(scheduled_at, event.pk, phase))
    return sorted(due)


@transaction.atomic
def complete_deadline(deadline):
    # The phase identifies the deadline even if its scheduled time changes.
    _, created = CompletedDeadline.objects.get_or_create(
        event_id=deadline.event_id,
        phase=deadline.phase,
        defaults={"scheduled_at": deadline.scheduled_at},
    )
    return created
