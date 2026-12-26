from django import forms
from django.contrib import admin
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_http_methods

from .models import EmailJob, Event, EventPhase, PersonalLink
from .personal_links import replace_link, replacement_recipient, revoke_link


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


@admin.register(EmailJob)
class FailedEmailAdmin(admin.ModelAdmin):
    list_display = (
        "celebration", "address", "reason_for_email", "last_attempt", "attempt_count", "reason"
    )
    readonly_fields = list_display
    fields = list_display
    list_display_links = None
    actions = None
    ordering = ("-last_attempt_at", "-pk")
    empty_value_display = "–"

    def get_queryset(self, request):
        return super().get_queryset(request).filter(
            status=EmailJob.Status.FAILED
        ).select_related("event")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description=_("Celebration"), ordering="event__title")
    def celebration(self, job):
        return job.event.title

    @admin.display(description=_("Recipient"), ordering="recipient")
    def address(self, job):
        return job.recipient

    @admin.display(description=_("Trigger"))
    def reason_for_email(self, job):
        if job.trigger == EmailJob.PERSONAL_LINK:
            return _("Personal link")
        if job.trigger == EmailJob.HOST_CANCELLATION:
            return _("Host cancellation")
        if job.trigger == EmailJob.HOST_DRAW:
            return _("Host notification after the draw")
        if job.trigger == EmailJob.DRAW_FAILED:
            return _("Draw failed")
        if job.trigger == EmailJob.DRAW_STOPPED:
            return _("Draw stopped")
        if job.trigger == EventPhase.TASK_ALLOCATION:
            return _("Registration deadline")
        return job.trigger

    @admin.display(description=_("Last attempt"), ordering="last_attempt_at")
    def last_attempt(self, job):
        if job.last_attempt_at is not None:
            return job.event.to_local_time(job.last_attempt_at).strftime("%d.%m.%Y %H:%M %Z")

    @admin.display(description=_("Attempts"), ordering="attempts")
    def attempt_count(self, job):
        return job.attempts

    @admin.display(description=_("Failure reason"))
    def reason(self, job):
        return job.get_failure_reason_display() or _("Delivery failed")


@admin.register(PersonalLink)
class PersonalLinkAdmin(admin.ModelAdmin):
    list_display_links = None
    fields = readonly_fields = ("celebration", "registration_number", "status")
    actions = None

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("registration__event")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_revoke_permission(self, request):
        return self.has_view_permission(request) and request.user.has_perm(
            "events.revoke_personallink"
        )

    def has_replace_permission(self, request):
        return self.has_view_permission(request) and request.user.has_perm(
            "events.replace_personallink"
        )

    def get_list_display(self, request):
        columns = list(self.readonly_fields)
        if self.has_revoke_permission(request):
            columns.append("revoke_action")
        if self.has_replace_permission(request):
            columns.append("replace_action")
        return columns

    @admin.display(description=_("Celebration"))
    def celebration(self, link):
        return link.registration.event.title

    @admin.display(description=_("Registration ID"))
    def registration_number(self, link):
        return link.registration_id

    @admin.display(description=_("Status"))
    def status(self, link):
        if link.revoked_at:
            return _("Revoked")
        return _("Active") if link.is_active() else _("Expired")

    @admin.display(description=_("Action"))
    def revoke_action(self, link):
        if link.is_active():
            url = reverse("admin:events_personallink_revoke", args=[link.pk])
            return format_html('<a href="{}">{}</a>', url, _("Revoke link"))
        return None

    @admin.display(description=_("Replacement"))
    def replace_action(self, link):
        if link.revoked_at:
            url = reverse("admin:events_personallink_replace", args=[link.pk])
            return format_html('<a href="{}">{}</a>', url, _("Send replacement link"))
        return None

    def get_urls(self):
        return [
            path(
                "<int:link_id>/replace/",
                self.admin_site.admin_view(require_http_methods(["GET", "POST"])(self.replace)),
                name="events_personallink_replace",
            ),
            path(
                "<int:link_id>/revoke/",
                self.admin_site.admin_view(require_http_methods(["GET", "POST"])(self.revoke)),
                name="events_personallink_revoke",
            ),
        ] + super().get_urls()

    def revoke(self, request, link_id):
        if not self.has_revoke_permission(request):
            raise PermissionDenied
        link = get_object_or_404(self.get_queryset(request), pk=link_id)
        if request.method == "POST":
            revoke_link(link)
            return redirect("admin:events_personallink_changelist")

        return render(request, "admin/revoke_link.html", {
            **self.admin_site.each_context(request),
            "title": _("Revoke link"),
            "link": link,
        })

    def replace(self, request, link_id):
        if not self.has_replace_permission(request):
            raise PermissionDenied
        link = get_object_or_404(self.get_queryset(request), pk=link_id)
        if request.method == "POST":
            if not replace_link(link_id, request.POST.get("job_id")):
                raise PermissionDenied
            self.message_user(request, _("The replacement link is queued for delivery."))
            return redirect("admin:events_personallink_changelist")

        return render(request, "admin/replace_link.html", {
            **self.admin_site.each_context(request),
            "title": _("Send replacement link"),
            "link": link,
            "job": replacement_recipient(link),
        })
