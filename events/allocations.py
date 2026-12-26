from django.db import transaction

from .draw import DrawStatus, draw
from .identifiers import assign_identifiers
from .models import (
    Allocation, AssignedPerson, CompletedDeadline, EmailJob, EventPhase, GroupAssignment,
    GroupMember, Travel,
)


@transaction.atomic
def apply_draw(deadline):
    """Save one complete allocation for the frozen registrations at signup close."""
    deadline = CompletedDeadline.objects.select_for_update().get(
        pk=deadline.pk, phase=EventPhase.TASK_ALLOCATION, registrations_frozen=True,
    )
    existing = Allocation.objects.filter(deadline=deadline).first()
    if existing is not None:
        return existing

    registrations = list(deadline.frozenregistration_set.select_related("registration"))
    group_sizes = {row.pk: row.group_size for row in registrations if row.group_size is not None}
    host_capacities = {
        row.pk: row.host_capacity for row in registrations if row.host_capacity is not None
    }
    offered_seats = {row.pk: row.seats for row in registrations if row.travel == Travel.OFFER}
    requested_seats = {row.pk: row.seats for row in registrations if row.travel == Travel.REQUEST}
    result = draw(
        group_sizes, host_capacities, offered_seats=offered_seats, requested_seats=requested_seats,
    )
    if result.status != DrawStatus.OPTIMAL:
        raise RuntimeError(f"Draw interrupted: {result.status}")

    # Keep a row even for groups with neither a venue nor a ride.
    allocation = Allocation.objects.create(deadline=deadline)
    GroupAssignment.objects.bulk_create([
        GroupAssignment(
            allocation=allocation,
            group_id=group_id,
            host_id=result.venues.get(group_id),
            driver_id=result.rides.get(group_id),
        )
        for group_id in group_sizes
    ])
    assign_identifiers(allocation.assignments, GroupMember, AssignedPerson)
    EmailJob.objects.bulk_create([
        EmailJob(
            event_id=deadline.event_id,
            registration_id=row.registration_id,
            recipient=row.registration.email,
            trigger=EmailJob.HOST_DRAW,
        )
        for row in registrations
        if row.host_capacity is not None and row.registration.email
    ])
    return allocation
