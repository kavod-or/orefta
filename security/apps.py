from django.contrib.admin import apps


class OreftaAdminConfig(apps.AdminConfig):
    default_site = "security.site.OreftaAdminSite"
    default = False
