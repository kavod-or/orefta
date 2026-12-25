import json
from hashlib import sha256
from time import time

from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.db import IntegrityError, transaction
from django.http import HttpResponseForbidden
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import (
    base64url_to_bytes,
    bytes_to_base64url,
    parse_authentication_credential_json,
)
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorAttachment,
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from .models import Enrollment, SecurityKey


def issue_challenge(request, enrolling):
    keys = SecurityKey.objects.filter(user=request.user)
    credentials = [PublicKeyCredentialDescriptor(id=key.credential_id) for key in keys]
    if enrolling:
        options = generate_registration_options(
            rp_id=settings.WEBAUTHN_RP_ID,
            rp_name="Orefta",
            user_id=str(request.user.pk).encode(),
            user_name=request.user.get_username(),
            exclude_credentials=credentials,
            authenticator_selection=AuthenticatorSelectionCriteria(
                authenticator_attachment=AuthenticatorAttachment.CROSS_PLATFORM,
                resident_key=ResidentKeyRequirement.DISCOURAGED,
                user_verification=UserVerificationRequirement.DISCOURAGED,
            ),
        )
    else:
        options = generate_authentication_options(
            rp_id=settings.WEBAUTHN_RP_ID,
            allow_credentials=credentials,
            user_verification=UserVerificationRequirement.DISCOURAGED,
        )
    request.session["key_challenge"] = {
        "value": bytes_to_base64url(options.challenge),
        "enrolling": enrolling,
        "expires": time() + 120,
    }
    return json.loads(options_to_json(options))


def valid_enrollment(user, code):
    return Enrollment.objects.filter(
        user=user,
        code_hash=sha256(code.encode()).hexdigest(),
        expires_at__gt=timezone.now(),
    )


@transaction.atomic
def register_key(user, code, credential, expected):
    enrollment = valid_enrollment(user, code).select_for_update().first()
    if enrollment is None:
        raise ValueError("Invalid enrollment code.")
    result = verify_registration_response(credential=credential, **expected)
    SecurityKey.objects.create(
        user=user,
        credential_id=result.credential_id,
        public_key=result.credential_public_key,
        sign_count=result.sign_count,
    )
    enrollment.delete()


@transaction.atomic
def verify_key(user, credential, expected):
    parsed = parse_authentication_credential_json(credential)
    key = SecurityKey.objects.select_for_update().get(
        user=user, credential_id=parsed.raw_id
    )
    result = verify_authentication_response(
        credential=parsed,
        credential_public_key=key.public_key,
        credential_current_sign_count=key.sign_count,
        **expected,
    )
    key.sign_count = result.new_sign_count
    key.save(update_fields=["sign_count"])
    return key.pk


@never_cache
@staff_member_required
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("code", "credential")
def security_key(request):
    if request.build_absolute_uri("/").rstrip("/") != settings.WEBAUTHN_ORIGIN:
        return HttpResponseForbidden(_("Open the admin site at the configured address."))
    context = {"has_keys": SecurityKey.objects.filter(user=request.user).exists()}
    if request.method == "POST":
        challenge = request.session.pop("key_challenge", None)
        code = request.POST.get("code", "").strip()
        credential = request.POST.get("credential", "")
        if challenge and challenge["expires"] > time():
            expected = {
                "expected_challenge": base64url_to_bytes(challenge["value"]),
                "expected_rp_id": settings.WEBAUTHN_RP_ID,
                "expected_origin": settings.WEBAUTHN_ORIGIN,
            }
            try:
                if challenge["enrolling"]:
                    register_key(request.user, code, credential, expected)
                    return redirect("security_key")
                key_id = verify_key(request.user, credential, expected)
            except (WebAuthnException, SecurityKey.DoesNotExist, IntegrityError, ValueError):
                context["error"] = _("The security key could not be verified. Try again.")
            else:
                request.session.cycle_key()
                request.session["verified_key_id"] = key_id
                return redirect("admin:index")
        else:
            context["error"] = _("The request expired. Try again.")

    context["enrolling"] = request.GET.get("enroll") == "1" or not context["has_keys"]
    context["options"] = issue_challenge(request, context["enrolling"])
    return render(request, "security_key.html", context)
