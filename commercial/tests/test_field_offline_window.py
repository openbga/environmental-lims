import pytest
from django.urls import reverse

from commercial import field_devices
from commercial.field_collection_access import GRANT_COOKIE, LOGIN_COOKIE
from commercial.models import FieldDevice

from .conftest import PASSWORD

pytestmark = pytest.mark.django_db


def test_cold_launch_cookie_requires_the_same_sign_in_and_registration(client, lab):
    path = reverse("field:device")
    user = lab["a"]["user"]
    login = client.post(reverse("account_login"), {"login": user.username, "password": PASSWORD})
    marker = login.cookies[LOGIN_COOKIE].value
    assert login.status_code == 302 and marker
    client.get(path)
    client.post(path, {"name": "Sampling tablet"})
    verified = client.get(path)
    grant = verified.cookies[GRANT_COOKIE]
    nonce, scope, verified_at, until = grant.value.split(".")
    assert int(until) == verified.context["field_offline_until"]
    assert (nonce, scope, int(verified_at)) == (
        marker,
        verified.context["field_scope"],
        verified.context["field_verified_at"],
    )
    assert grant["path"] == path and int(grant["max-age"]) > 0

    # An old preparation response can still set its field cookie after sign-out.
    # It cannot set the independent login marker that the shell must also see.
    assert LOGIN_COOKIE not in verified.cookies
    logout = client.post(reverse("account_logout"))
    assert logout.cookies[LOGIN_COOKIE]["max-age"] == logout.cookies[GRANT_COOKIE]["max-age"] == 0
    client.cookies[GRANT_COOKIE] = grant.value
    switched = client.post(
        reverse("account_login"), {"login": lab["b"]["user"].username, "password": PASSWORD}
    )
    assert switched.cookies[LOGIN_COOKIE].value != marker
    assert client.get(path).cookies[GRANT_COOKIE]["max-age"] == 0


def test_disabled_capture_identifies_the_sign_in_for_recovery_without_an_offline_grant(
    client, lab, settings
):
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 0
    path = reverse("field:device")
    login = client.post(
        reverse("account_login"), {"login": lab["a"]["user"].username, "password": PASSWORD}
    )
    assert login.cookies[LOGIN_COOKIE].value
    client.get(path)
    client.post(path, {"name": "Recovery tablet"})
    verified = client.get(path)
    assert verified.context["field_scope"]
    assert verified.cookies[GRANT_COOKIE]["max-age"] == 0


def test_revoked_registration_ends_offline_window_on_the_next_field_request(client, lab):
    path = reverse("field:device")
    client.post(
        reverse("account_login"), {"login": lab["a"]["user"].username, "password": PASSWORD}
    )
    client.get(path)
    client.post(path, {"name": "Field work"})
    assert client.get(path).cookies[GRANT_COOKIE].value
    field_devices.revoke_device(actor=lab["pm"], pk=FieldDevice.objects.get().pk, reason="Replaced")
    denied = client.get(reverse("field:planned-samples"))
    assert denied.status_code == 302
    assert denied.cookies[LOGIN_COOKIE]["max-age"] == denied.cookies[GRANT_COOKIE]["max-age"] == 0
