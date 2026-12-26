from datetime import datetime
from typing import NamedTuple

from django.db import transaction
from django.db.models import Count

from .models import (
    CompletedDeadline, EmailJob, Event, EventPhase, FrozenRegistration, Registration,
)


class EmailRecipient(NamedTuple):
    email: str
    registration_id: int | None = None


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


def due_draws(instant):
    # A worker may have stopped after freezing the list but before saving the allocation.
    return CompletedDeadline.objects.filter(
        phase=EventPhase.TASK_ALLOCATION,
        scheduled_at__lte=instant,
        registrations_frozen=True,
        allocation__isnull=True,
    ).order_by("scheduled_at", "event_id")


def freeze_registrations(deadline, event):
    # The caller holds the event lock shared by all registration writes.
    eligible = Registration.objects.eligible_for_draw(event).annotate(
        member_count=Count("guestregistration__members")
    ).values_list(
        "pk", "hostregistration__capacity", "guestregistration__pk",
        "guestregistration__travel", "guestregistration__seats", "member_count",
    )
    FrozenRegistration.objects.bulk_create([
        FrozenRegistration(
            deadline=deadline,
            registration_id=registration_id,
            host_capacity=capacity,
            group_size=1 + members if guest_id is not None else None,
            travel=travel,
            seats=seats,
        )
        for registration_id, capacity, guest_id, travel, seats, members in eligible
        if capacity is not None or guest_id is not None
    ])


@transaction.atomic
def complete_deadline(deadline, *, recipients=()):
    # The event exists before the first completion and provides a shared lock.
    event = Event.objects.select_for_update().filter(pk=deadline.event_id).first()
    if event is None:
        return False

    # A schedule edit may have committed between selection and locking.
    if (deadline.scheduled_at, deadline.phase) not in event.phase_transitions():
        return False

    # The phase identifies the deadline even if its scheduled time changes.
    completed, created = CompletedDeadline.objects.get_or_create(
        event_id=deadline.event_id,
        phase=deadline.phase,
        defaults={
            "scheduled_at": deadline.scheduled_at,
            "registrations_frozen": deadline.phase == EventPhase.TASK_ALLOCATION,
        },
    )
    if not created:
        return False

    if deadline.phase == EventPhase.TASK_ALLOCATION:
        freeze_registrations(completed, event)

    for recipient in recipients:
        EmailJob.objects.create(
            event=event,
            recipient=recipient.email,
            trigger=deadline.phase,
            registration_id=recipient.registration_id,
        )
    return True
