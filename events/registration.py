from django.contrib import messages
from django.db import transaction
from django.forms.models import model_to_dict
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_http_methods

from .access import COOKIE_NAME, invalid_link, participant_link
from .models import Event, GroupMember, PersonalLink
from .signup import ContactForm, GuestForm, VenueForm, local_date


def registration_details(link):
    registration = link.registration
    host = getattr(registration, "hostregistration", None)
    guest = getattr(registration, "guestregistration", None)
    if host and guest:
        return None, None
    return host, guest


@never_cache
@require_GET
def registration_page(request):
    link = participant_link(request)
    if not link:
        return invalid_link(request)

    event = link.registration.event
    host, guest = registration_details(link)
    cutoff = event.registration_cutoff()
    return render(request, "registration.html", {
        "event": event,
        "host": host,
        "guest": guest,
        "contact": host or guest,
        "members": guest.members.order_by("pk") if guest else [],
        "deadline": local_date(event, cutoff),
        "editable": bool(host or guest) and timezone.now() < cutoff,
    })


@transaction.atomic
def save_changes(link, contact, form, venue):
    # Serialize with deadline completion and check the current link after waiting.
    event = Event.objects.select_for_update().filter(pk=link.registration.event_id).first()
    if not event:
        return False
    active = PersonalLink.objects.select_for_update().filter(
        pk=link.pk, registration_id=contact.registration_id, revoked_at__isnull=True,
    ).exists()
    cutoff = event.registration_cutoff()
    if not active or timezone.now() >= min(cutoff, event.access_expires_at):
        return False

    contact.first_name = form.cleaned_data["first_name"]
    contact.last_name = form.cleaned_data["last_name"]
    contact.mobile = form.cleaned_data["mobile"]
    if venue:
        contact.address = venue.cleaned_data["address"]
        contact.capacity = venue.cleaned_data["capacity"]
        contact.save()
        return True

    member_ids = list(contact.members.order_by("pk").values_list("pk", flat=True))
    if member_ids != [member.pk for member in form.existing_members]:
        return False
    contact.travel = form.travel.cleaned_data["travel"]
    contact.seats = form.travel.cleaned_data.get(form.travel.seat_field)
    contact.save()
    for member, row in zip(form.existing_members, form.members):
        member.first_name = row.cleaned_data["first_name"]
        member.last_name = row.cleaned_data["last_name"]
    GroupMember.objects.bulk_update(form.existing_members, ["first_name", "last_name"])
    GroupMember.objects.bulk_create([
        GroupMember(guest=contact, **row.cleaned_data)
        for row in form.members[len(form.existing_members):]
    ])
    return True


@never_cache
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters()
def edit_registration(request):
    link = participant_link(request)
    if not link:
        return invalid_link(request)
    event = link.registration.event
    host, guest = registration_details(link)
    contact = host or guest
    if not contact or timezone.now() >= event.registration_cutoff():
        return redirect("registration")

    # A form opened before switching registrations must not edit the new one.
    form_key = salted_hmac("registration.edit", request.COOKIES[COOKIE_NAME]).hexdigest()
    post = request.POST.copy()
    if request.method == "POST":
        if not constant_time_compare(post.get("form_key", ""), form_key) or "remove" in post:
            return invalid_link(request)
        del post["form_key"]

    if host:
        data = post if request.method == "POST" else None
        form = ContactForm(data, contact=host)
        venue = VenueForm(data, initial=model_to_dict(host))
    else:
        form = GuestForm(post, guest=guest)
        venue = None

    if form.is_valid() and (venue is None or venue.is_valid()):
        if save_changes(link, contact, form, venue):
            messages.success(request, _("Your changes have been saved."))
        return redirect("registration")

    return render(request, "registration/form.html", {
        "event": event,
        "heading": _("Edit registration"),
        "form": form,
        "venue": venue,
        "form_key": form_key,
        "submit_label": _("Save changes"),
    })
