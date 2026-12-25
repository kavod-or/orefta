from datetime import UTC
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django import forms
from django.core.exceptions import ValidationError
from django.db import models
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


class Event(models.Model):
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

    def to_utc(self, local_time):
        # Django rejects ambiguous and nonexistent times during clock changes.
        with timezone.override(get_time_zone(self.time_zone)):
            return forms.DateTimeField().clean(local_time).astimezone(UTC)

    def to_local_time(self, timestamp):
        return timezone.localtime(timestamp, get_time_zone(self.time_zone))

    def __str__(self):
        return self.title
