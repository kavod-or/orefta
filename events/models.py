from django.db import models
from django.utils.translation import gettext_lazy as _


class Event(models.Model):
    title = models.CharField(_("Title"), max_length=200)
    time_zone = models.CharField(_("Time zone"), max_length=64, default="Europe/Berlin")
    registration_deadline = models.DateTimeField(_("Registration deadline"))
    task_deadline = models.DateTimeField(_("Task deadline"))
    announcement_at = models.DateTimeField(_("Destination announcement"))
    starts_at = models.DateTimeField(_("Start of the celebration"))

    def __str__(self):
        return self.title
