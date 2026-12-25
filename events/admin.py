from django import forms
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _

from .models import Event


class EventForm(forms.ModelForm):
    class Meta:
        model = Event
        fields = "__all__"
        help_texts = {
            "time_zone": _(
                "Times are local to the selected time zone. "
                "Changing only the time zone preserves the scheduled instants."
            )
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            for field in self.date_fields:
                stored = getattr(self.instance, field)
                self.initial[field] = self.instance.to_local_time(stored).replace(tzinfo=None)

    @property
    def date_fields(self):
        return [
            field.name
            for field in self.instance._meta.fields
            if isinstance(field, models.DateTimeField)
        ]

    def clean(self):
        data = super().clean()
        if not data.get("time_zone"):
            return data

        event = Event(time_zone=data["time_zone"])
        for field in self.date_fields:
            if field not in data:
                continue
            # The admin widget submits wall-clock time without a zone.
            local_time = data[field].replace(tzinfo=None)
            if self.instance.pk and local_time == self.initial[field]:
                data[field] = getattr(self.instance, field)
                continue
            try:
                data[field] = event.to_utc(local_time)
            except ValidationError as error:
                self.add_error(field, error)
        return data


@admin.register(Event)
class EventAdmin(admin.ModelAdmin):
    form = EventForm
    list_display = ("title", "time_zone", "local_start")
    formfield_overrides = {
        models.DateTimeField: {
            "form_class": forms.DateTimeField,
            "widget": forms.DateTimeInput(
                format="%Y-%m-%dT%H:%M:%S",
                attrs={"type": "datetime-local", "step": "1"},
            ),
        }
    }

    @admin.display(description=_("Start of the celebration"), ordering="starts_at")
    def local_start(self, event):
        return event.to_local_time(event.starts_at).strftime("%d.%m.%Y %H:%M")
