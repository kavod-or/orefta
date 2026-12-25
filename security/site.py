from django.contrib.admin import AdminSite
from django.shortcuts import redirect

from .models import SecurityKey


class OreftaAdminSite(AdminSite):
    def has_permission(self, request):
        if not super().has_permission(request):
            return False
        key_id = request.session.get("verified_key_id")
        return key_id is not None and SecurityKey.objects.filter(
            pk=key_id, user=request.user
        ).exists()

    def login(self, request, extra_context=None):
        if super().has_permission(request) and not self.has_permission(request):
            return redirect("security_key")
        return super().login(request, extra_context)
