from time import time
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.http import HttpResponse
from django.test import Client
from django.urls import reverse

from commercial import field_devices
from commercial.field_device_views import BROWSER_COOKIE, BROWSER_COOKIE_MAX_AGE
from commercial.models import FieldDevice

from .conftest import make_user

pytestmark = pytest.mark.django_db


def test_client_registers_the_current_browser_with_a_path_scoped_cookie(client, lab, settings):
    path = reverse("field:device")
    assert path == "/field/"
    settings.SESSION_COOKIE_SECURE = True
    client.force_login(lab["a"]["user"])

    portal = client.get(reverse("client_commercial:submission-list"), secure=True)
    assert b'href="/field/"' in portal.content
    assert BROWSER_COOKIE not in portal.cookies
    page = client.get(path, secure=True)
    cookie = page.cookies[BROWSER_COOKIE]
    assert cookie["path"] == path
    assert cookie["max-age"] == BROWSER_COOKIE_MAX_AGE
    assert cookie["httponly"] and cookie["secure"] and cookie["samesite"] == "Lax"
    assert "no-store" in page["Cache-Control"]

    invalid = client.post(path, {"name": "  "}, secure=True)
    assert "name" in invalid.context["form"].errors
    assert not FieldDevice.objects.exists()

    created = client.post(path, {"name": "North crew tablet"}, secure=True)
    assert created.status_code == 302 and created["Location"] == path
    device = FieldDevice.objects.get()
    assert device.owner == lab["a"]["user"] and device.client == lab["a"]["client"]
    registered = client.get(path, secure=True)
    assert registered.context["device"] == device
    assert b"North crew tablet" in registered.content
    assert b'id="id_name"' not in registered.content
    assert BROWSER_COOKIE not in registered.cookies

    repeated = client.post(path, {"name": "North crew tablet"}, secure=True)
    assert repeated.status_code == 302
    conflict = client.post(path, {"name": "Other device name"}, secure=True)
    assert b"This browser is already registered with a different name." in conflict.content
    assert FieldDevice.objects.count() == 1

    del client.cookies[settings.SESSION_COOKIE_NAME]
    response = client.get(path, secure=True)
    assert response.status_code == 302 and "next=/field/" in response["Location"]
    assert BROWSER_COOKIE not in response.cookies


@pytest.mark.parametrize("cookie_state", ["missing", "invalid", "malformed", "expired"])
def test_registration_requires_a_current_signed_browser_cookie(client, lab, cookie_state):
    client.force_login(lab["a"]["user"])
    if cookie_state == "invalid":
        client.cookies[BROWSER_COOKIE] = str(uuid4())
    elif cookie_state in {"malformed", "expired"}:
        value = "not a UUID" if cookie_state == "malformed" else str(uuid4())
        timestamp = time() - (BROWSER_COOKIE_MAX_AGE + 10 if cookie_state == "expired" else 0)
        response = HttpResponse()
        with patch("django.core.signing.time.time", return_value=timestamp):
            response.set_signed_cookie(BROWSER_COOKIE, value)
        client.cookies[BROWSER_COOKIE] = response.cookies[BROWSER_COOKIE].value

    path = reverse("field:device")
    rejected = client.post(path, {"name": "Spare tablet"})
    assert b"Enable cookies for this site, reload this page and try again." in rejected.content
    assert rejected.context["form"]["name"].value() == "Spare tablet"
    assert BROWSER_COOKIE not in rejected.cookies
    assert not FieldDevice.objects.exists()
    assert BROWSER_COOKIE in client.get(path).cookies


def test_browser_scope_isolated_between_accounts_and_a_transferred_user(client, lab):
    owner = lab["a"]["user"]
    colleague = make_user("portal_colleague", client=lab["a"]["client"])
    path = reverse("field:device")
    client.force_login(owner)
    client.get(path)
    client.post(path, {"name": "Outfall crew tablet"})
    registration = FieldDevice.objects.get()

    for user in (colleague, lab["b"]["user"]):
        client.force_login(user)
        response = client.get(path)
        assert response.context["device"] is None
        assert b"Outfall crew tablet" not in response.content
        assert BROWSER_COOKIE not in response.cookies

    client.force_login(owner)
    assert client.get(path).context["device"] == registration
    owner.client = lab["b"]["client"]
    owner.save(update_fields=["client"])
    assert client.get(path).context["device"] is None


def test_registry_searches_filters_sorts_and_paginates(client, lab):
    owner, other = lab["a"]["user"], lab["b"]["user"]
    revoked = field_devices.register_device(actor=other, browser_id=uuid4(), name="River tablet")
    field_devices.revoke_device(actor=lab["admin"], pk=revoked.pk, reason="Retired tablet")
    FieldDevice.objects.bulk_create(
        [
            FieldDevice(
                client=owner.client, owner=owner, name=f"Device {index:02}", browser_id=uuid4()
            )
            for index in range(26)
        ]
    )
    client.force_login(lab["pm"])
    path = reverse("commercial:field-device-list")
    intake = client.get(reverse("commercial:submission-list"))
    assert f'href="{path}"'.encode() in intake.content

    response = client.get(path, {"sort": "name", "page": 2, "status": "active"})
    assert [device.name for device in response.context["page_obj"]] == ["Device 25"]
    response = client.get(path, {"status": "revoked", "q": other.client.name})
    assert list(response.context["page_obj"]) == [revoked]
    response = client.get(path, {"q": other.username})
    assert list(response.context["page_obj"]) == [revoked]
    response = client.get(path, {"status": "unknown"})
    assert not list(response.context["page_obj"])
    assert "status" in response.context["filter_form"].errors


def test_only_intake_staff_can_open_the_registry_and_revoke(client, lab):
    device = field_devices.register_device(
        actor=lab["a"]["user"], browser_id=uuid4(), name="Field tablet"
    )
    detail = reverse("commercial:field-device-detail", args=[device.pk])
    revoke = reverse("commercial:field-device-revoke", args=[device.pk])
    paths = (reverse("commercial:field-device-list"), detail, revoke)
    for path in paths:
        assert client.get(path).status_code == 302

    for user in (lab["a"]["user"], lab["analyst"]):
        client.force_login(user)
        for path in paths:
            assert client.get(path).status_code == 403
        assert client.post(revoke, {"reason": "Unauthorized change"}).status_code == 403

    client.force_login(lab["custodian"])
    missing = reverse("commercial:field-device-detail", args=[device.pk + 1])
    assert client.get(missing).status_code == 404

    client.force_login(lab["admin"])
    for path in paths:
        assert client.get(path).status_code == 200
    assert client.get(reverse("field:device")).status_code == 403
    device.refresh_from_db()
    assert device.revoked_at is None


def test_revocation_requires_a_reason_and_keeps_it_private_from_the_client(client, lab):
    path = reverse("field:device")
    client.force_login(lab["a"]["user"])
    client.get(path)
    client.post(path, {"name": "Field tablet"})
    device = FieldDevice.objects.get()
    detail = reverse("commercial:field-device-detail", args=[device.pk])
    revoke = reverse("commercial:field-device-revoke", args=[device.pk])

    revoker = make_user("field-device-revoker", "custodian")
    client.force_login(revoker)
    assert "reason" in client.post(revoke, {"reason": "  "}).context["form"].errors
    reason = "Retired after storage damage"
    response = client.post(revoke, {"reason": reason}, headers={"X-VR-Form": "1"})
    assert response.status_code == 204 and response["HX-Redirect"] == detail
    record = client.get(detail)
    assert reason.encode() in record.content
    assert b"Revoked by" in record.content and revoker.username.encode() in record.content
    assert str(device.browser_id).encode() not in record.content
    client.post(revoke, {"reason": "Change the original reason"})
    device.refresh_from_db()
    assert device.revocation_reason == reason and device.revoked_by == revoker

    client.force_login(lab["a"]["user"])
    revoked = client.get(path)
    assert revoked.context["device"] == device
    assert b"Registration revoked" in revoked.content
    assert b"Contact the laboratory" in revoked.content
    assert b'id="id_name"' not in revoked.content
    assert reason.encode() not in revoked.content
    assert revoker.username.encode() not in revoked.content
    repeat = client.post(path, {"name": "Field tablet"})
    assert b"The laboratory revoked this registration." in repeat.content
    assert FieldDevice.objects.count() == 1


def test_both_field_device_mutations_require_csrf(lab):
    client = Client(enforce_csrf_checks=True)
    client.force_login(lab["a"]["user"])
    path = reverse("field:device")
    assert client.get(path).status_code == 200
    assert client.post(path, {"name": "Field tablet"}).status_code == 403
    assert not FieldDevice.objects.exists()

    device = field_devices.register_device(
        actor=lab["a"]["user"], browser_id=uuid4(), name="Field tablet"
    )
    client.force_login(lab["custodian"])
    revoke = reverse("commercial:field-device-revoke", args=[device.pk])
    assert client.get(revoke).status_code == 200
    assert client.post(revoke, {"reason": "Retired"}).status_code == 403
    device.refresh_from_db()
    assert device.revoked_at is None
