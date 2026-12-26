from django.contrib import admin
from django.urls import path
from django.views.generic import RedirectView

from events import signup
from events.access import access
from events.registration import (
    cancel_member, cancel_registration, edit_registration, registration_page,
)
from security.views import security_key

urlpatterns = [
    path("access/", access, name="access"),
    # Preserve the fragment of personal links sent before the URL change.
    path("zugang/", RedirectView.as_view(pattern_name="access")),
    path("registration/", registration_page, name="registration"),
    path("registration/edit/", edit_registration, name="edit_registration"),
    path("registration/cancel/", cancel_registration, name="cancel_registration"),
    path("registration/member/cancel/", cancel_member, name="cancel_member"),
    path("admin/security-key/", security_key, name="security_key"),
    path("admin/", admin.site.urls),
    path("", signup.home, name="home"),
    path("event/<uuid:event_id>/", signup.landing, name="event_landing"),
    path("event/<uuid:event_id>/host/", signup.host, name="host_signup"),
    path("event/<uuid:event_id>/guest/", signup.guest, name="guest_signup"),
]
