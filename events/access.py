import secrets

from django.contrib.sessions.backends.db import SessionStore
from django.shortcuts import redirect, render
from django.utils.http import http_date
from django.views.debug import SafeExceptionReporterFilter
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_http_methods

from .personal_links import active_link, link_for_token


COOKIE_NAME = "orefta_access"


class AccessExceptionFilter(SafeExceptionReporterFilter):
    def is_active(self, request):
        # Personal links must stay private even in local debug reports.
        return True


def current_link(session):
    return active_link(pk=session.get("link_id"))


def invalid_link(request):
    return render(request, "access.html", {"invalid": True}, status=403)


def open_registration(session, link):
    session.pop("pending_switch", None)
    session["link_id"] = link.pk
    expires_at = link.registration.event.access_expires_at
    session.set_expiry(expires_at)
    session.cycle_key()
    link.registration.confirm_email()
    response = redirect("registration")
    response.set_cookie(
        COOKIE_NAME,
        session.session_key,
        expires=http_date(expires_at.timestamp()),
        secure=True,
        httponly=True,
        samesite="Lax",
    )
    return response


def confirm_switch(request, session):
    pending = session.get("pending_switch")
    if not pending or pending["id"] != request.POST.get("switch_id"):
        return invalid_link(request)
    if not current_link(session):
        return invalid_link(request)

    if request.POST.get("choice") == "cancel":
        del session["pending_switch"]
        session.save()
        return redirect("registration")

    link = active_link(pk=pending["link_id"])
    if not link or request.POST.get("choice") != "switch":
        return invalid_link(request)
    return open_registration(session, link)


@never_cache
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("token")
def access(request):
    request.exception_reporter_filter = AccessExceptionFilter()
    if request.method == "GET":
        return render(request, "access.html")

    session = SessionStore(session_key=request.COOKIES.get(COOKIE_NAME))
    if "switch_id" in request.POST:
        return confirm_switch(request, session)

    link = link_for_token(request.POST.get("token", ""))
    if link is None:
        return invalid_link(request)

    current = current_link(session)
    if current and current.registration_id != link.registration_id:
        switch_id = secrets.token_urlsafe(16)
        session["pending_switch"] = {"id": switch_id, "link_id": link.pk}
        session.save()
        return render(request, "access.html", {"switch_id": switch_id})

    return open_registration(session, link)


@never_cache
@require_GET
def registration_page(request):
    # Only the verified session may select a registration.
    if "registration_id" in request.GET:
        return invalid_link(request)

    session = SessionStore(session_key=request.COOKIES.get(COOKIE_NAME))
    link = current_link(session)
    if not link:
        return invalid_link(request)
    return render(request, "registration.html", {"event": link.registration.event})
