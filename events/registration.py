from django import forms
from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.signing import BadSignature, Signer
from django.db import transaction
from django.forms.models import model_to_dict
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .access import COOKIE_NAME, invalid_link, participant_link
from .models import EmailJob, Event, GroupMember, PersonalLink, Registration
from .signup import ContactForm, GuestForm, TravelForm, VenueForm, local_date


def registration_details(registration):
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

    registration = link.registration
    event = registration.event
    host, guest = registration_details(registration)
    cutoff = event.registration_cutoff()
    return render(request, "registration.html", {
        "event": event,
        "host": host,
        "guest": guest,
        "contact": host or guest,
        "members": guest.members.order_by("pk") if guest else [],
        "deadline": local_date(event, cutoff),
        "cancelled": registration.cancelled_at is not None,
        "editable": registration.is_open_for_changes(cutoff),
    })


def form_signer(request, action):
    # A form is valid only for the session and action that issued it.
    return Signer(salt=f"registration.{action}.{request.COOKIES[COOKIE_NAME]}")


def stale_form(request):
    # A deadline or full cancellation may have intervened while waiting for the lock.
    link = participant_link(request)
    if link and link.registration.is_open_for_changes():
        messages.warning(request, _(
            "This registration has changed. Please review the current details and try again."
        ))
    return redirect("registration")


def check_submission(request, signer, token, registration):
    try:
        version = signer.unsign(token).partition(":")[0]
    except BadSignature:
        return invalid_link(request)
    if version != str(registration.revision):
        return stale_form(request)
    return None


def lock_open_registration(link):
    # Serialize with deadline completion and check the current link after waiting.
    event = Event.objects.select_for_update().filter(pk=link.registration.event_id).first()
    if not event:
        return None
    active = PersonalLink.objects.select_for_update().filter(
        pk=link.pk, registration_id=link.registration_id, revoked_at__isnull=True,
    ).exists()
    if not active:
        return None
    registration = Registration.objects.select_for_update().filter(
        pk=link.registration_id, event=event,
    ).first()
    # A second device may have committed between form validation and acquiring the lock.
    if not registration or registration.revision != link.registration.revision:
        return None
    if not registration.is_open_for_changes(event.registration_cutoff()):
        return None
    return registration


def advance_revision(registration, *fields):
    registration.revision += 1
    registration.save(update_fields=["revision", *fields])


@transaction.atomic
def save_changes(link, contact, form, venue):
    registration = lock_open_registration(link)
    if not registration:
        return False

    contact.first_name = form.cleaned_data["first_name"]
    contact.last_name = form.cleaned_data["last_name"]
    contact.mobile = form.cleaned_data["mobile"]
    if venue:
        contact.address = venue.cleaned_data["address"]
        contact.capacity = venue.cleaned_data["capacity"]
        contact.save()
        advance_revision(registration)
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
    advance_revision(registration)
    return True


@never_cache
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters()
def edit_registration(request):
    link = participant_link(request)
    if not link:
        return invalid_link(request)
    registration = link.registration
    event = registration.event
    host, guest = registration_details(registration)
    contact = host or guest
    if not contact or not registration.is_open_for_changes():
        return redirect("registration")

    signer = form_signer(request, "edit")
    post = request.POST.copy()
    if request.method == "POST":
        if "remove" in post:
            return invalid_link(request)
        error = check_submission(request, signer, post.get("form_key", ""), registration)
        if error:
            return error
        del post["form_key"]

    if host:
        data = post if request.method == "POST" else None
        form = ContactForm(data, contact=host)
        venue = VenueForm(data, initial=model_to_dict(host))
    else:
        form = GuestForm(post, guest=guest)
        venue = None

    if form.is_valid() and (venue is None or venue.is_valid()):
        if not save_changes(link, contact, form, venue):
            return stale_form(request)
        messages.success(request, _("Your changes have been saved."))
        return redirect("registration")

    return render(request, "registration/form.html", {
        "event": event,
        "heading": _("Edit registration"),
        "form": form,
        "venue": venue,
        "form_key": signer.sign(registration.revision),
        "submit_label": _("Save changes"),
    })


@transaction.atomic
def cancel(link):
    registration = lock_open_registration(link)
    if not registration:
        return False
    host, guest = registration_details(registration)
    if not (host or guest):
        return False

    registration.cancelled_at = timezone.now()
    advance_revision(registration, "cancelled_at")
    if host:
        EmailJob.objects.create(
            event=registration.event,
            registration=registration,
            recipient=settings.ADMIN_NOTIFICATION_EMAIL,
            trigger=EmailJob.HOST_CANCELLATION,
        )
    return True


@never_cache
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters()
def cancel_registration(request):
    link = participant_link(request)
    if not link:
        return invalid_link(request)

    registration = link.registration
    host, guest = registration_details(registration)
    if not (host or guest) or not registration.is_open_for_changes():
        return redirect("registration")

    signer = form_signer(request, "cancel")
    if request.method == "POST":
        error = check_submission(request, signer, request.POST.get("confirm", ""), registration)
        if error:
            return error
        if not cancel(link):
            return stale_form(request)
        return redirect("registration")

    return render(request, "registration/cancel.html", {
        "event": registration.event,
        "heading": _("Cancel registration"),
        "host": host,
        "group": guest and guest.guest_count > 1,
        "confirmation": signer.sign(registration.revision),
    })


@transaction.atomic
def remove_member(link, member, remaining, travel):
    registration = lock_open_registration(link)
    if not registration:
        return False
    _host, guest = registration_details(registration)
    if not guest or guest.guest_count - 1 != remaining:
        return False
    previous = link.registration.guestregistration
    if guest.travel != previous.travel or guest.seats != previous.seats:
        return False

    # Match the exact person shown on the confirmation page, even after a concurrent edit.
    deleted, _counts = guest.members.filter(
        pk=member.pk, first_name=member.first_name, last_name=member.last_name,
    ).delete()
    if not deleted:
        return False
    if travel:
        guest.seats = travel.cleaned_data[travel.seat_field]
        guest.save(update_fields=["seats"])
    advance_revision(registration)
    return True


@never_cache
@require_POST
@sensitive_post_parameters()
def cancel_member(request):
    link = participant_link(request)
    if not link:
        return invalid_link(request)

    registration = link.registration
    _host, guest = registration_details(registration)
    if not guest or not registration.is_open_for_changes():
        return redirect("registration")

    member_id = request.POST.get("member")
    signer = form_signer(request, f"cancel_member.{member_id}")
    confirming = "confirm" in request.POST
    if confirming:
        # Check the revision before looking up a member who may already have left.
        error = check_submission(request, signer, request.POST["confirm"], registration)
        if error:
            return error

    choice = forms.ModelChoiceField(queryset=guest.members.all())
    try:
        member = choice.clean(member_id)
    except ValidationError:
        return invalid_link(request)

    # Confirm the same member, group size and travel details that were displayed.
    remaining = guest.guest_count - 1
    details = salted_hmac(
        "registration.member_details",
        f"{member.first_name}:{member.last_name}:{remaining}:{guest.travel}:{guest.seats}",
    ).hexdigest()
    confirmation = signer.sign(f"{registration.revision}:{details}")
    if confirming and not constant_time_compare(request.POST["confirm"], confirmation):
        return invalid_link(request)

    travel = TravelForm.for_removal(guest, remaining, request.POST if confirming else None)
    if confirming and (travel is None or travel.is_valid()):
        if not remove_member(link, member, remaining, travel):
            return stale_form(request)
        messages.success(request, _("The group member has been removed."))
        return redirect("registration")

    return render(request, "registration/cancel.html", {
        "event": registration.event,
        "heading": _("Cancel participation"),
        "member": member,
        "confirmation": confirmation,
        "remaining": remaining,
        "seat": travel[travel.seat_field] if travel else None,
    })
