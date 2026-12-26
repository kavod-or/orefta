import logging
from datetime import datetime, timedelta
from typing import NamedTuple

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Q

from .allocations import apply_draw
from .models import (
    CompletedDeadline, EmailJob, Event, EventPhase, FrozenRegistration, Registration,
)


logger = logging.getLogger(__name__)
DRAW_RETRY_DELAYS = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=15))
MAX_DRAW_ATTEMPTS = len(DRAW_RETRY_DELAYS) + 1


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


def pending_draws():
    return CompletedDeadline.objects.filter(
        phase=EventPhase.TASK_ALLOCATION,
        registrations_frozen=True,
        allocation__isnull=True,
    )


def due_draws(instant):
    return pending_draws().filter(
        Q(next_draw_attempt_at__isnull=True) | Q(next_draw_attempt_at__lte=instant),
        scheduled_at__lte=instant,
        draw_failures__lt=MAX_DRAW_ATTEMPTS,
    ).order_by("scheduled_at", "event_id")


@transaction.atomic
def process_draw(deadline, instant):
    # Recheck eligibility under the lock after another worker may have tried this draw.
    deadline = due_draws(instant).select_for_update(of=("self",)).filter(pk=deadline.pk).first()
    if deadline is None:
        return False

    try:
        # The inner transaction rolls back assignments and identifiers before we queue an alert.
        apply_draw(deadline)
    except Exception as error:
        logger.error("Draw failed for event %s (%s)", deadline.event_id, type(error).__name__)
        deadline.draw_failures += 1
        stopped = deadline.draw_failures == MAX_DRAW_ATTEMPTS
        deadline.next_draw_attempt_at = (
            None if stopped else instant + DRAW_RETRY_DELAYS[deadline.draw_failures - 1]
        )
        deadline.save(update_fields=["draw_failures", "next_draw_attempt_at"])
        if deadline.draw_failures == 1 or stopped:
            EmailJob.objects.create(
                event_id=deadline.event_id,
                recipient=settings.ADMIN_NOTIFICATION_EMAIL,
                trigger=EmailJob.DRAW_STOPPED if stopped else EmailJob.DRAW_FAILED,
            )
        return False

    if deadline.draw_failures:
        deadline.draw_failures = 0
        deadline.next_draw_attempt_at = None
        deadline.save(update_fields=["draw_failures", "next_draw_attempt_at"])
    return True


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
