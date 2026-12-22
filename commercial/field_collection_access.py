"""Browser scopes and offline capture windows for authenticated field sessions."""

import re
from hashlib import sha256
from uuid import uuid4

from django.conf import settings
from django.contrib.auth.signals import user_logged_in, user_logged_out
from django.dispatch import receiver
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from core.security_headers import DEFAULT_PERMISSIONS_POLICY

_FIELD_POSITION_POLICY = DEFAULT_PERMISSIONS_POLICY.replace("geolocation=()", "geolocation=(self)")
SCOPE_HEADER = "X-Field-Collection-Scope"
STATE_HEADER = "X-Field-Collection-State"
OFFLINE_WINDOW_EXPIRED = "offline-window-expired"
RECORDED_HEADER = "X-Field-Collection-Recorded"
LOGIN_COOKIE = "field_login_window"
GRANT_COOKIE = "field_prepared_window"
_REVOKED_COOKIE = "field_revoked_window"
_FIELD_SIGN_IN = "field_collection_sign_in"
_LAB_MARKERS = "field_collection_lab_markers"
_DAY_MS = 24 * 60 * 60 * 1000


def allow_field_capture(response, *, enabled=True, bottle_camera=False):
    # Dialogs load into the top-level page, whose permissions policy applies to the form.
    if enabled and response.status_code == 200:
        policy = _FIELD_POSITION_POLICY
        if bottle_camera:
            policy = policy.replace("camera=()", "camera=(self)")
        response["Permissions-Policy"] = policy
    return response


def _current_time_ms():
    return int(timezone.now().timestamp() * 1000)


@receiver(user_logged_in, dispatch_uid="commercial.field_collection_sign_in")
def remember_field_sign_in(sender, request, user, **kwargs):
    if request is None:
        return
    request.session.pop(_LAB_MARKERS, None)
    request.field_login_marker = ""
    if user.is_active and user.client_id is not None:
        # A browser-visible nonce for this sign-in. It grants no server access.
        request.field_login_marker = uuid4().hex
        request.session[_FIELD_SIGN_IN] = [
            user.pk,
            user.client_id,
            _current_time_ms(),
            request.field_login_marker,
        ]


@receiver(user_logged_out, dispatch_uid="commercial.field_collection_sign_out")
def forget_field_sign_in(sender, request, **kwargs):
    if request is not None:
        request.field_login_marker = ""


def collection_scope(device):
    # This stable storage key is separate from browser registration and session credentials.
    identity = f"{device.browser_id}:{device.owner_id}:{device.client_id}:{device.pk}"
    return sha256(identity.encode()).hexdigest()


def scope_error(device, supplied_scope):
    if device is None:
        return "registration-required"
    if not constant_time_compare(supplied_scope, collection_scope(device)):
        return "scope-mismatch"
    if device.revoked_at is not None:
        return "registration-revoked"
    return ""


def _collection_sign_in(request, device):
    sign_in = request.session.get(_FIELD_SIGN_IN)
    if sign_in and sign_in[:2] == [device.owner_id, device.client_id]:
        return sign_in
    return None


def collection_login_marker(request, device):
    sign_in = _collection_sign_in(request, device)
    return sign_in[3] if sign_in and len(sign_in) == 4 else ""


def collection_access(request, device):
    now = _current_time_ms()
    sign_in = _collection_sign_in(request, device)
    # Earlier sessions can still collect online. Another browser's login does not renew this one.
    verified_at = sign_in[2] if sign_in else 0
    return {
        "scope": collection_scope(device),
        "server_now": now,
        "verified_at": verified_at,
        "offline_until": verified_at + settings.FIELD_OFFLINE_CAPTURE_DAYS * _DAY_MS
        if verified_at
        else 0,
    }


def collection_context(request, device):
    if device is None:
        return {}
    if device.revoked_at is not None:
        return {"field_scope": collection_scope(device)}
    return {
        **{f"field_{name}": value for name, value in collection_access(request, device).items()},
        "field_collection_check_url": reverse("field:collection-status"),
    }


def _window_cookies(request, name):
    return [
        key
        for key, value in request.COOKIES.items()
        if value and re.fullmatch(rf"{name}(?:_[0-9]+)?", key)
    ]


class FieldWindowMiddleware:
    """Bind prepared plans to a sign-in and an independently verified registration.

    Only a real sign-in starts a window. An in-flight preparation response
    arriving after logout or an account switch cannot recreate that cookie.
    Neither cookie authenticates requests or extends the existing offline window.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        destination = getattr(request, "switched_to_lab", None)
        # Only one login marker may select a grant. A late preparation
        # response can leave a grant for another lab, but never a login.
        logins = _window_cookies(request, LOGIN_COOKIE)
        login_cookie = logins[0] if len(logins) == 1 else None
        marker = request.COOKIES.get(login_cookie)
        if destination and request.user.client_id is not None:
            sign_in = request.session.get(_FIELD_SIGN_IN) or []
            # A revocation removes the visible cookie. Only its signed receipt
            # can stand in for that exact marker during an explicit lab switch.
            revoked = {
                request.get_signed_cookie(name, default=None)
                for name in _window_cookies(request, _REVOKED_COOKIE)
            }
            if (
                len(sign_in) == 4
                and sign_in[:2] == [request.user.pk, request.user.client_id]
                and (sign_in[3] == marker or (not logins and sign_in[3] in revoked))
            ):
                # A delayed response from another lab cannot reopen its plans.
                # Reuse that lab's window only within the same sign-in, keeping
                # its verification time and the keys for locally saved work.
                markers = request.session.get(_LAB_MARKERS, {})
                if marker:
                    markers[str(request.lab.pk)] = marker
                else:
                    markers.pop(str(request.lab.pk), None)
                # A revocation from a previous lab can arrive after we left it.
                markers = {lab: key for lab, key in markers.items() if key not in revoked}
                request.session[_LAB_MARKERS] = markers
                request.field_login_marker = markers.get(str(destination)) or uuid4().hex
                request.session[_FIELD_SIGN_IN] = [*sign_in[:3], request.field_login_marker]
        if hasattr(request, "field_login_marker"):
            for receipt in _window_cookies(request, _REVOKED_COOKIE):
                response.delete_cookie(receipt, path="/", samesite="Lax")
            # A late field response can clear only the pair it checked. The lab
            # suffix separates cookies, never selects a lab or grants access.
            field_path = reverse("field:device")
            marker = request.field_login_marker
            new_login = f"{LOGIN_COOKIE}_{destination}" if destination else LOGIN_COOKIE
            for old in logins or [LOGIN_COOKIE]:
                if not marker or old != new_login:
                    response.delete_cookie(old, path="/", samesite="Lax")
                old_grant = GRANT_COOKIE + old[len(LOGIN_COOKIE) :]
                response.delete_cookie(old_grant, path=field_path, samesite="Lax")
            # Recovery still needs to notice account changes when new offline saves are disabled.
            if marker:
                response.set_cookie(
                    new_login,
                    marker,
                    path="/",
                    secure=settings.SESSION_COOKIE_SECURE,
                    samesite="Lax",
                    max_age=None
                    if request.session.get_expire_at_browser_close()
                    else request.session.get_expiry_age(),
                )
            return response

        if not marker or not request.session.accessed:
            return response
        grant_cookie = GRANT_COOKIE + login_cookie[len(LOGIN_COOKIE) :]
        field_path = reverse("field:device")
        user = request.user
        sign_in = request.session.get(_FIELD_SIGN_IN) or []
        if (
            not user.is_authenticated
            or not user.is_active
            or len(sign_in) != 4
            or sign_in[:2] != [user.pk, user.client_id]
            or sign_in[3] != marker
        ):
            response.delete_cookie(login_cookie, path="/", samesite="Lax")
            response.delete_cookie(grant_cookie, path=field_path, samesite="Lax")
        elif hasattr(request, "field_window_device"):
            device = request.field_window_device
            if device is None or device.revoked_at:
                response.delete_cookie(grant_cookie, path=field_path, samesite="Lax")
                if device is not None:
                    if request.multi_lab:
                        # Keep this response read-only on the session. Another tab
                        # may already have switched labs while we checked the device.
                        response.set_signed_cookie(
                            f"{_REVOKED_COOKIE}_{request.lab.pk}",
                            marker,
                            secure=settings.SESSION_COOKIE_SECURE,
                            httponly=True,
                            samesite="Lax",
                        )
                    response.delete_cookie(login_cookie, path="/", samesite="Lax")
            elif response.headers.get(STATE_HEADER) == OFFLINE_WINDOW_EXPIRED:
                response.delete_cookie(grant_cookie, path=field_path, samesite="Lax")
            elif 200 <= response.status_code < 300:
                access = collection_access(request, device)
                seconds = (access["offline_until"] - access["server_now"]) // 1000
                if seconds > 0:
                    value = (
                        f"{marker}.{access['scope']}."
                        f"{access['verified_at']}.{access['offline_until']}"
                    )
                    if request.COOKIES.get(grant_cookie) != value:
                        response.set_cookie(
                            grant_cookie,
                            value,
                            path=field_path,
                            secure=settings.SESSION_COOKIE_SECURE,
                            samesite="Lax",
                            max_age=seconds,
                        )
                else:
                    response.delete_cookie(grant_cookie, path=field_path, samesite="Lax")
        return response
