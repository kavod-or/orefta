from django.contrib import admin
from django.urls import path

from events import signup
from events.access import access, registration_page
from security.views import security_key

urlpatterns = [
    path("zugang/", access, name="access"),
    path("anmeldung/", registration_page, name="registration"),
    path("admin/security-key/", security_key, name="security_key"),
    path("admin/", admin.site.urls),
    path("", signup.home, name="home"),
    path("feier/<int:event_id>/", signup.landing, name="event_landing"),
    path("feier/<int:event_id>/gastgeber/", signup.host, name="host_signup"),
    path("feier/<int:event_id>/gast/", signup.guest, name="guest_signup"),
]
