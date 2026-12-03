"""Browser scopes and offline capture windows for authenticated field sessions."""

from hashlib import sha256

from django.conf import settings
from django.contrib.auth.signals import user_logged_in
from django.dispatch import receiver
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare

SCOPE_HEADER = "X-Field-Collection-Scope"
STATE_HEADER = "X-Field-Collection-State"
RECORDED_HEADER = "X-Field-Collection-Recorded"
_FIELD_SIGN_IN = "field_collection_sign_in"
_DAY_MS = 24 * 60 * 60 * 1000


def _current_time_ms():
    return int(timezone.now().timestamp() * 1000)


@receiver(user_logged_in, dispatch_uid="commercial.field_collection_sign_in")
def remember_field_sign_in(sender, request, user, **kwargs):
    if request is not None and user.is_active and user.client_id is not None:
        request.session[_FIELD_SIGN_IN] = [user.pk, user.client_id, _current_time_ms()]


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


def collection_access(request, device):
    now = _current_time_ms()
    sign_in = request.session.get(_FIELD_SIGN_IN)
    # Earlier sessions can still collect online. Another browser's login does not renew this one.
    verified_at = 0
    if sign_in and sign_in[:2] == [device.owner_id, device.client_id]:
        verified_at = sign_in[2]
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
