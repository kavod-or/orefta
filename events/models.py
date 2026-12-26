import uuid
from datetime import UTC, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models, transaction
from django.db.models.functions import Floor, Upper
from django.utils import timezone
from django.utils.translation import gettext_lazy as _


def get_time_zone(name):
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValidationError(
            _("Enter a valid time zone, such as Europe/Berlin."),
            code="invalid_time_zone",
        ) from None


def validate_time_zone(name):
    get_time_zone(name)


class EventPhase(StrEnum):
    REGISTRATION = "registration"
    TASK_ALLOCATION = "task_allocation"
    AWAITING_ANNOUNCEMENT = "awaiting_announcement"
    DESTINATION_ANNOUNCEMENT = "destination_announcement"
    CELEBRATION = "celebration"


class Event(models.Model):
    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    title = models.CharField(_("Title"), max_length=200)
    time_zone = models.CharField(
        _("Time zone"),
        max_length=64,
        default="Europe/Berlin",
        validators=[validate_time_zone],
    )
    registration_deadline = models.DateTimeField(_("Registration deadline"))
    task_deadline = models.DateTimeField(_("Task deadline"))
    announcement_at = models.DateTimeField(_("Destination announcement"))
    starts_at = models.DateTimeField(_("Start of the celebration"))

    class Meta:
        verbose_name = _("Celebration")
        verbose_name_plural = _("Celebrations")

    def clean(self):
        super().clean()
        errors = {}
        for field, earlier, later, message in (
            (
                "task_deadline",
                self.registration_deadline,
                self.task_deadline,
                _("The task deadline must be after the registration deadline."),
            ),
            (
                "announcement_at",
                self.task_deadline,
                self.announcement_at,
                _("The destination announcement must be after the task deadline."),
            ),
            (
                "starts_at",
                self.announcement_at,
                self.starts_at,
                _("The celebration must start after the destination announcement."),
            ),
        ):
            if earlier is not None and later is not None and later <= earlier:
                errors[field] = ValidationError(message, code="invalid_order")

        if errors:
            raise ValidationError(errors)

    def phase_transitions(self):
        return (
            (self.registration_deadline, EventPhase.TASK_ALLOCATION),
            (self.task_deadline, EventPhase.AWAITING_ANNOUNCEMENT),
            (self.announcement_at, EventPhase.DESTINATION_ANNOUNCEMENT),
            (self.starts_at, EventPhase.CELEBRATION),
        )

    def phase_at(self, timestamp):
        """Return the scheduled phase at a timezone-aware instant."""
        if timezone.is_naive(timestamp):
            raise ValueError("A timezone-aware timestamp is required.")

        instant = timestamp.astimezone(UTC)
        for deadline, phase in reversed(self.phase_transitions()):
            if deadline <= instant:
                return phase
        return EventPhase.REGISTRATION

    def registration_cutoff(self):
        # A completed deadline stays closed even if the schedule changes.
        closed = self.completeddeadline_set.filter(phase=EventPhase.TASK_ALLOCATION).first()
        return closed.scheduled_at if closed else self.registration_deadline

    @property
    def access_expires_at(self):
        local_start = self.to_local_time(self.starts_at)
        next_day = local_start + timedelta(days=1)
        return next_day.replace(hour=23, minute=59, second=0, microsecond=0)

    def to_utc(self, local_time):
        # Django rejects ambiguous and nonexistent times during clock changes.
        with timezone.override(get_time_zone(self.time_zone)):
            return forms.DateTimeField().clean(local_time).astimezone(UTC)

    def to_local_time(self, timestamp):
        return timezone.localtime(timestamp, get_time_zone(self.time_zone))

    def __str__(self):
        return self.title


class RegistrationQuerySet(models.QuerySet):
    def eligible_for_draw(self, event):
        return self.filter(
            event=event, cancelled_at__isnull=True,
            email_confirmed_at__lt=event.registration_cutoff(),
        )


class Registration(models.Model):
    event = models.ForeignKey(Event, on_delete=models.CASCADE)
    email = models.EmailField(null=True)
    email_confirmed_at = models.DateTimeField(null=True, editable=False)
    cancelled_at = models.DateTimeField(null=True, editable=False)
    revision = models.PositiveBigIntegerField(default=0, editable=False)

    objects = RegistrationQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                Upper("email"), "event", name="unique_registration_email_per_event"
            )
        ]

    def is_open_for_changes(self, cutoff=None):
        if self.cancelled_at is not None:
            return False
        cutoff = cutoff or self.event.registration_cutoff()
        return timezone.now() < min(cutoff, self.event.access_expires_at)

    @transaction.atomic
    def confirm_email(self):
        if self.email_confirmed_at is not None:
            return

        # Check the current cutoff after waiting for the worker or a schedule edit.
        event = Event.objects.select_for_update().filter(pk=self.event_id).first()
        if event is None:
            return
        confirmed_at = timezone.now()
        if confirmed_at < event.registration_cutoff():
            Registration.objects.filter(pk=self.pk, email_confirmed_at__isnull=True).update(
                email_confirmed_at=confirmed_at
            )


class CapacityField(models.Field):
    """Use PostgreSQL numeric without a fixed precision and return Python integers."""

    def db_type(self, connection):
        return "numeric"

    def from_db_value(self, value, expression, connection):
        return int(value) if value is not None else None


class ContactDetails(models.Model):
    registration = models.OneToOneField(Registration, on_delete=models.CASCADE)
    first_name = models.TextField()
    last_name = models.TextField()
    mobile = models.TextField()

    @property
    def email(self):
        return self.registration.email

    class Meta:
        abstract = True


class Travel(models.TextChoices):
    INDEPENDENT = "independent", _("I will travel independently")
    OFFER = "offer", _("I can offer a ride")
    REQUEST = "request", _("I need a ride")


class GuestRegistration(ContactDetails):
    # Registrations made before travel choices were introduced have no recorded choice.
    travel = models.CharField(max_length=16, choices=Travel.choices, null=True)
    seats = models.PositiveIntegerField(null=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(travel__isnull=True, seats__isnull=True)
                    | models.Q(travel=Travel.INDEPENDENT, travel__isnull=False, seats__isnull=True)
                    | models.Q(
                        travel__in=[Travel.OFFER, Travel.REQUEST], travel__isnull=False,
                        seats__gte=1, seats__isnull=False,
                    )
                ),
                name="guest_travel_seats_consistent",
            )
        ]

    @property
    def guest_count(self):
        return 1 + self.members.count()


class GroupMember(models.Model):
    guest = models.ForeignKey(GuestRegistration, on_delete=models.CASCADE, related_name="members")
    first_name = models.TextField()
    last_name = models.TextField()


class HostRegistration(ContactDetails):
    address = models.TextField()
    capacity = CapacityField(validators=[MinValueValidator(1)])

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(capacity__gte=1, capacity=Floor("capacity")),
                name="host_capacity_positive_integer",
            )
        ]


class PersonalLink(models.Model):
    registration = models.OneToOneField(Registration, on_delete=models.CASCADE)
    token_hash = models.CharField(max_length=64, unique=True)
    revoked_at = models.DateTimeField(null=True, editable=False)

    class Meta:
        verbose_name = _("Personal link")
        verbose_name_plural = _("Personal links")
        permissions = [
            ("revoke_personallink", "Can revoke personal links"),
            ("replace_personallink", "Can replace personal links"),
        ]

    def is_active(self):
        return self.revoked_at is None and timezone.now() < self.registration.event.access_expires_at


class CompletedDeadline(models.Model):
    event = models.ForeignKey(Event, on_delete=models.CASCADE)
    phase = models.CharField(max_length=32)
    scheduled_at = models.DateTimeField()
    completed_at = models.DateTimeField(auto_now_add=True)
    registrations_frozen = models.BooleanField(default=False)
    draw_failures = models.PositiveSmallIntegerField(default=0)
    next_draw_attempt_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["event", "phase"],
                name="unique_completed_deadline_per_event",
            )
        ]


class FrozenRegistration(models.Model):
    """Draw input at registration close, independent of subsequent participant changes."""

    deadline = models.ForeignKey(CompletedDeadline, on_delete=models.CASCADE)
    registration = models.ForeignKey(Registration, on_delete=models.CASCADE)
    host_capacity = CapacityField(null=True)
    group_size = models.PositiveIntegerField(null=True)
    travel = models.CharField(max_length=16, choices=Travel.choices, null=True)
    seats = models.PositiveIntegerField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["deadline", "registration"], name="unique_frozen_registration"
            )
        ]


class Allocation(models.Model):
    """A completed draw, including an event with no guests."""

    deadline = models.OneToOneField(CompletedDeadline, on_delete=models.CASCADE)


class GroupAssignmentQuerySet(models.QuerySet):
    def pending_venues(self):
        return self.filter(host__isnull=True)

    def pending_rides(self):
        return self.filter(group__travel=Travel.REQUEST, driver__isnull=True)


class GroupAssignment(models.Model):
    allocation = models.ForeignKey(Allocation, on_delete=models.CASCADE, related_name="assignments")
    group = models.OneToOneField(FrozenRegistration, on_delete=models.CASCADE)
    host = models.ForeignKey(
        FrozenRegistration, on_delete=models.SET_NULL, null=True, related_name="hosted_groups",
    )
    driver = models.ForeignKey(
        FrozenRegistration, on_delete=models.SET_NULL, null=True, related_name="passengers",
    )
    identifier = models.CharField(max_length=20, null=True)

    objects = GroupAssignmentQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["host", "identifier"], name="unique_host_identifier"),
        ]


class AssignedPerson(models.Model):
    assignment = models.ForeignKey(GroupAssignment, on_delete=models.CASCADE, related_name="people")
    # The contact is part of GuestRegistration itself and has no GroupMember row.
    member = models.OneToOneField(GroupMember, on_delete=models.CASCADE, null=True)
    number = models.PositiveIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["assignment", "number"], name="unique_person_number"),
        ]


class EmailJob(models.Model):
    PERSONAL_LINK = "personal_link"
    HOST_CANCELLATION = "host_cancellation"
    HOST_DRAW = "host_draw"
    DRAW_FAILED = "draw_failed"
    DRAW_STOPPED = "draw_stopped"

    class Status(models.TextChoices):
        PENDING = "pending"
        SENT = "sent"
        FAILED = "failed"

    class FailureReason(models.TextChoices):
        RECIPIENT_REJECTED = "recipient_rejected", _("Recipient address rejected")
        RETRIES_EXHAUSTED = "retries_exhausted", _("Four attempts unsuccessful")
        DELIVERY_FAILED = "delivery_failed", _("Delivery failed")

    event = models.ForeignKey(Event, on_delete=models.CASCADE)
    recipient = models.EmailField()
    trigger = models.CharField(max_length=64)
    registration = models.ForeignKey(Registration, on_delete=models.CASCADE, null=True, blank=True)
    encrypted_link = models.BinaryField(null=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=8, choices=Status, default=Status.PENDING)
    attempts = models.PositiveIntegerField(default=0)
    sent_at = models.DateTimeField(null=True, blank=True)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    failure_reason = models.CharField(max_length=32, choices=FailureReason, blank=True)

    class Meta:
        verbose_name = _("Failed email")
        verbose_name_plural = _("Failed emails")
