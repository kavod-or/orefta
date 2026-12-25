from datetime import datetime
from typing import NamedTuple

from .models import EventPhase


class DueDeadline(NamedTuple):
    scheduled_at: datetime
    event_id: int
    phase: EventPhase


def due_deadlines(events, instant):
    """Include missed transitions and those due exactly at the cycle time."""
    due = []
    for event in events:
        for scheduled_at, phase in event.phase_transitions():
            if scheduled_at <= instant:
                due.append(DueDeadline(scheduled_at, event.pk, phase))
    return sorted(due)
