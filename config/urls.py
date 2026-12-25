from django.contrib import admin
from django.urls import path
from django.views.generic import TemplateView

from security.views import security_key

urlpatterns = [
    path("admin/security-key/", security_key, name="security_key"),
    path("admin/", admin.site.urls),
    path("", TemplateView.as_view(template_name="home.html"), name="home"),
]
