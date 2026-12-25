from django import forms
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .models import Event, EventPhase


class ContactForm(forms.Form):
    first_name = forms.CharField(label=_("First name"))
    last_name = forms.CharField(label=_("Last name"))
    email = forms.EmailField(label=_("Email address"))
    mobile = forms.CharField(
        label=_("Mobile number"), widget=forms.TextInput(attrs={"type": "tel"})
    )


def local_date(event, timestamp):
    return date_format(event.to_local_time(timestamp), "j. F Y, H:i")


def role_selection(request, event):
    return render(request, "registration/landing.html", {
        "event": event,
        "start_time": local_date(event, event.starts_at),
        "deadline": local_date(event, event.registration_deadline),
    })


@never_cache
@require_GET
def home(request):
    events = list(
        Event.objects.filter(registration_deadline__gt=timezone.now())
        .exclude(completeddeadline__phase=EventPhase.TASK_ALLOCATION)
        .order_by("starts_at", "pk")
    )
    if len(events) == 1:
        return role_selection(request, events[0])
    choices = [(event, local_date(event, event.starts_at)) for event in events]
    return render(request, "home.html", {"choices": choices})


@never_cache
@require_GET
def landing(request, event_id):
    event = get_object_or_404(Event, pk=event_id)
    if timezone.now() >= event.registration_cutoff():
        return render(request, "home.html", {"closed": True})
    return role_selection(request, event)


def contact_page(request, event_id, heading, steps):
    event = get_object_or_404(Event, pk=event_id)
    if timezone.now() >= event.registration_cutoff():
        return render(request, "home.html", {"closed": True})
    return render(request, "registration/form.html", {
        "event": event,
        "heading": heading,
        "form": ContactForm(),
        "steps": range(steps),
        "step": 1,
    })


@never_cache
@require_GET
def host(request, event_id):
    return contact_page(request, event_id, _("Invite guests"), 2)


@never_cache
@require_GET
def guest(request, event_id):
    return contact_page(request, event_id, _("Register as a guest"), 3)
