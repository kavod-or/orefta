from django import forms
from django.conf import settings
from django.db import transaction
from django.forms.models import model_to_dict
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_http_methods

from .models import (
    Event, EventPhase, GroupMember, GuestRegistration, HostRegistration, Registration, Travel,
)
from .personal_links import queue_personal_link


class NameForm(forms.Form):
    first_name = forms.CharField(label=_("First name"))
    last_name = forms.CharField(label=_("Last name"))


class ContactForm(NameForm):
    email = forms.EmailField(label=_("Email address"), max_length=254)
    mobile = forms.CharField(
        label=_("Mobile number"), widget=forms.TextInput(attrs={"type": "tel"})
    )

    def __init__(self, data=None, *, contact=None, initial=None):
        if contact is not None:
            initial = initial.copy() if initial else model_to_dict(contact)
            initial["email"] = contact.email
        super().__init__(data, initial=initial)
        if contact is not None:
            self.fields["email"].disabled = True


class TravelForm(forms.Form):
    seat_fields = {Travel.OFFER: "offered_seats", Travel.REQUEST: "requested_seats"}

    travel = forms.ChoiceField(
        choices=Travel.choices, widget=forms.RadioSelect, label=_("How will you travel?")
    )
    offered_seats = forms.IntegerField(
        label=_("How many seats are free in addition to your own group?"),
        required=False, min_value=1, max_value=2**31 - 1,
        widget=forms.TextInput(attrs={"inputmode": "numeric"}),
    )
    requested_seats = forms.IntegerField(
        label=_("How many people need a seat?"),
        required=False, min_value=1, widget=forms.TextInput(attrs={"inputmode": "numeric"}),
    )

    def __init__(self, post, *, editing, guest_count, guest=None):
        self.guest_count = guest_count
        travel = guest.travel if guest is not None and not post else post.get("travel")
        self.seat_field = self.seat_fields.get(travel)
        values = {"travel": travel}
        if self.seat_field:
            values[self.seat_field] = post.get(self.seat_field) if post else guest.seats
        super().__init__(None if editing or not post else values, initial=values)
        for name in ("offered_seats", "requested_seats"):
            field = self.fields[name]
            field.error_messages["invalid"] = _("Enter a whole number of at least 1.")
            field.error_messages["min_value"] = field.error_messages["invalid"]

    @classmethod
    def for_removal(cls, guest, remaining, post):
        field = cls.seat_fields.get(guest.travel)
        if not field:
            return None

        # The saved travel choice determines which count can be confirmed.
        if post is not None:
            seats = post.get(field)
        elif guest.travel == Travel.REQUEST:
            seats = min(guest.seats, remaining)
        else:
            seats = guest.seats
        return cls(
            {"travel": guest.travel, field: seats}, editing=post is None, guest_count=remaining,
        )

    def clean(self):
        data = super().clean()
        if self.seat_field in data and data[self.seat_field] is None:
            self.add_error(self.seat_field, _("Enter the number of seats."))
        if data.get("requested_seats") and data["requested_seats"] > self.guest_count:
            self.add_error("requested_seats", _(
                "You cannot request more seats than there are people in your group."
            ))
        return data


class GuestForm(ContactForm):
    def __init__(self, post, *, guest=None):
        editing = "add" in post or "remove" in post
        super().__init__(None if editing or not post else post, initial=post, contact=guest)
        self.existing_members = list(guest.members.order_by("pk")) if guest else []
        self.members = self.member_forms(post, editing)
        self.travel = TravelForm(
            post, editing=editing, guest_count=1 + len(self.members), guest=guest
        )

    def member_forms(self, post, editing):
        if not post:
            return [
                NameForm(initial=model_to_dict(member), prefix=f"member-{index}")
                for index, member in enumerate(self.existing_members)
            ]
        prefixes = dict.fromkeys(
            key.rsplit("-", 1)[0] for key in post if key.startswith("member-")
        )
        members = [NameForm(post, prefix=prefix) for prefix in prefixes]
        if not editing:
            return members

        # Redisplay the entered names without validating unfinished rows.
        names = [
            {field.name: field.value() for field in member}
            for index, member in enumerate(members)
            if str(index) != post.get("remove")
        ]
        if "add" in post:
            names.append({})
        return [
            NameForm(initial=name, prefix=f"member-{index}")
            for index, name in enumerate(names)
        ]

    def is_valid(self):
        return (
            super().is_valid() and self.travel.is_valid()
            and all(member.is_valid() for member in self.members)
        )

    def clean(self):
        data = super().clean()
        # Every saved member must still have a row. Removal needs its own confirmation.
        saved_prefixes = [f"member-{index}" for index in range(len(self.existing_members))]
        if [row.prefix for row in self.members[:len(saved_prefixes)]] != saved_prefixes:
            raise forms.ValidationError(_("Check the group members and try again."))
        allowed = {"csrfmiddlewaretoken", *self.fields, *self.travel.fields}
        for member in self.members:
            allowed.update(field.html_name for field in member)
        if self.data.keys() - allowed or any(
            len(values) > 1 for _, values in self.data.lists()
        ):
            raise forms.ValidationError(_("Enter details for just one contact person."))
        return data


class VenueForm(forms.Form):
    address = forms.CharField(
        label=_("Address"),
        help_text=_("Street, house number, postal code and town"),
        widget=forms.Textarea(attrs={"rows": 3, "autocomplete": "street-address"}),
    )
    capacity = forms.IntegerField(
        label=_("How many additional guests can you host?"),
        min_value=1,
        widget=forms.TextInput(attrs={"inputmode": "numeric"}),
        error_messages={
            "invalid": _("Enter a whole number of at least 1."),
            "min_value": _("Enter a whole number of at least 1."),
        },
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
    event = get_object_or_404(Event, public_id=event_id)
    if timezone.now() >= event.registration_cutoff():
        return render(request, "home.html", {"closed": True})
    return role_selection(request, event)


@transaction.atomic
def save_registration(event, contact, venue=None):
    # The worker locks the same event when it closes registration.
    event = get_object_or_404(Event.objects.select_for_update(), pk=event.pk)
    cutoff = event.registration_cutoff()
    if timezone.now() >= cutoff:
        return None

    details = contact.cleaned_data.copy()
    email = details.pop("email")
    registration, created = Registration.objects.get_or_create(
        event=event, email__iexact=email, defaults={"email": email}
    )
    if not created:
        return event

    if venue is not None:
        HostRegistration.objects.create(
            registration=registration, **details, **venue.cleaned_data
        )
    else:
        group = GuestRegistration.objects.create(
            registration=registration, **details,
            travel=contact.travel.cleaned_data["travel"],
            seats=contact.travel.cleaned_data.get(contact.travel.seat_field),
        )
        GroupMember.objects.bulk_create([
            GroupMember(guest=group, **member.cleaned_data) for member in contact.members
        ])
    queue_personal_link(registration, email, settings.PUBLIC_ORIGIN)
    return event


def confirmation(request, event):
    if event is None:
        return render(request, "home.html", {"closed": True})
    return render(request, "registration/saved.html", {
        "event": event,
        "deadline": local_date(event, event.registration_deadline),
    })


@never_cache
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters()
def host(request, event_id):
    event = get_object_or_404(Event, public_id=event_id)
    if timezone.now() >= event.registration_cutoff():
        return render(request, "home.html", {"closed": True})

    contact = ContactForm(request.POST if request.method == "POST" else None)
    venue = VenueForm(request.POST if "finish" in request.POST else None)
    if not contact.is_valid() or "back" in request.POST:
        return render(request, "registration/form.html", {
            "event": event,
            "heading": _("Invite guests"),
            "form": contact,
            "previous_fields": VenueForm(request.POST) if "address" in request.POST else None,
            "steps": range(2),
            "step": 1,
            "submit_label": _("Continue to your venue"),
        })

    if "finish" not in request.POST:
        venue.initial = {key: request.POST.get(key) for key in venue.fields}
    if venue.is_valid():
        return confirmation(request, save_registration(event, contact, venue))

    return render(request, "registration/form.html", {
        "event": event,
        "heading": _("Your home"),
        "form": venue,
        "previous_fields": contact,
        "steps": range(2),
        "step": 2,
        "submit_label": _("Save registration"),
    })


@never_cache
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters()
def guest(request, event_id):
    event = get_object_or_404(Event, public_id=event_id)
    if timezone.now() >= event.registration_cutoff():
        return render(request, "home.html", {"closed": True})
    contact = GuestForm(request.POST)
    if contact.is_valid():
        return confirmation(request, save_registration(event, contact))

    return render(request, "registration/form.html", {
        "event": event,
        "heading": _("Register as a guest"),
        "form": contact,
        "step": 1,
        "submit_label": _("Save registration"),
    })
