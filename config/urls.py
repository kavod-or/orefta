from django.contrib import admin
from django.urls import path
from django.views.generic import TemplateView

from events.access import access, registration_page
from security.views import security_key

urlpatterns = [
    path("zugang/", access, name="access"),
    path("anmeldung/", registration_page, name="registration"),
    path("admin/security-key/", security_key, name="security_key"),
    path("admin/", admin.site.urls),
    path("", TemplateView.as_view(template_name="home.html"), name="home"),
]
