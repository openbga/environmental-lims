import json
from datetime import UTC, date, datetime, timedelta
from time import time
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import OperationalError, connection, transaction
from django.http import HttpResponse
from django.test import Client
from django.urls import reverse
from psycopg.errors import LockNotAvailable

from commercial import field_device_views, field_devices, field_readings, submissions
from commercial.field_collection_access import RECORDED_HEADER, SCOPE_HEADER, STATE_HEADER
from commercial.field_device_views import BROWSER_COOKIE, BROWSER_COOKIE_MAX_AGE
from commercial.labels import planned_labels
from commercial.models import FieldCollectionDelivery, FieldDevice, Submission, SubmissionSample
from core.models import AuditEvent
from core.security_headers import DEFAULT_PERMISSIONS_POLICY

from .conftest import make_user
from .test_concurrency import in_other_connection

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
    assert b"data-field-clock" not in page.content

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
        assert b"data-field-clock" not in response.content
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
    assert b"data-field-clock" not in revoked.content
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


def _register_browser(client, user):
    client.force_login(user)
    path = reverse("field:device")
    client.get(path)
    assert client.post(path, {"name": "Field tablet"}).status_code == 302
    return client.get(path).context["device"]


def _submission(account, number, reference, **kwargs):
    return Submission.objects.create(
        number=number,
        coc_reference=reference,
        client=account["client"],
        project=account["project"],
        created_by=account["user"],
        **kwargs,
    )


def _sample(submission, identifier, **kwargs):
    return SubmissionSample.objects.create(
        submission=submission,
        client_sample_id=identifier,
        matrix="water",
        collector_name="Planned collector",
        collection_location="Planned location",
        **kwargs,
    )


def _collection_form_path(sample):
    return reverse("field:collect-sample", args=[sample.submission_id, sample.pk])


def _collection_entries(submission, **kwargs):
    return {
        "expected_revision": submission.revision,
        "collected_at": "2025-01-06 09:15",
        "collector_name": "Jordan Sampler",
        "collection_location": "Outfall grab point",
        **kwargs,
    }


def _saved_entry(sample, *, include_fields=False, **values):
    data = _collection_entries(
        sample.submission, delivery_id=str(uuid4()), time_zone="UTC", **values
    )
    entry = {
        "submission_id": sample.submission_id,
        "sample_id": sample.pk,
        "delivery_id": data["delivery_id"],
        "expected_revision": data["expected_revision"],
    }
    if include_fields:
        entry["fields"] = {key: str(value) for key, value in data.items()}
    return entry


def _check_saved(client, scope, *entries, clock_check=False, shipments=None):
    payload = {"entries": entries}
    if clock_check:
        payload["clock_check"] = True
    if shipments is not None:
        payload["shipments"] = shipments
    return client.post(
        reverse("field:collection-status"),
        payload,
        content_type="application/json",
        headers={SCOPE_HEADER: scope},
    )


def test_field_capture_policy_allows_only_authorized_collection_and_lookup_pages(client, lab):
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Pending grab")
    path = _collection_form_path(sample)
    registration = reverse("field:device")
    planned = reverse("field:planned-samples")
    prepare = reverse("field:prepare-shipment", args=[submission.pk])
    review = reverse("field:review-shipment", args=[submission.pk])
    client.force_login(lab["a"]["user"])
    for url in (registration, planned, prepare, review, path):
        assert client.get(url)["Permissions-Policy"] == DEFAULT_PERMISSIONS_POLICY

    device = _register_browser(client, lab["a"]["user"])
    empty = _submission(lab["a"], "SUB-EMPTY", "COC-EMPTY")
    empty_prepare = client.get(reverse("field:prepare-shipment", args=[empty.pk]))
    assert "camera=()" in empty_prepare["Permissions-Policy"]
    for url in (review, path):
        assert client.get(url)["Permissions-Policy"] == DEFAULT_PERMISSIONS_POLICY

    sample.tests.add(lab["tests"]["lead"])
    for url in (registration, review, path):
        assert client.get(url)["Permissions-Policy"] == (
            "camera=(), microphone=(), geolocation=(self), payment=(), usb=()"
        )
    for url in (planned, prepare):
        assert client.get(url)["Permissions-Policy"] == (
            "camera=(self), microphone=(), geolocation=(self), payment=(), usb=()"
        )
    assert b'name="device_position"' in client.get(path, headers={"X-VR-Form": "1"}).content

    scope = client.get(path).context["field_scope"]
    other = _sample(_submission(lab["b"], "SUB-002", "COC-002"), "Other")
    other.tests.add(lab["tests"]["lead"])
    for url in (
        _collection_form_path(other),
        reverse("field:prepare-shipment", args=[other.submission_id]),
    ):
        denied = client.get(url)
        assert denied.status_code == 404
        assert denied["Permissions-Policy"] == DEFAULT_PERMISSIONS_POLICY
    for url in (
        reverse("field:manifest"),
        reverse("client_commercial:submission-detail", args=[submission.pk]),
    ):
        assert client.get(url)["Permissions-Policy"] == DEFAULT_PERMISSIONS_POLICY
    assert _check_saved(client, scope)["Permissions-Policy"] == DEFAULT_PERMISSIONS_POLICY
    field_devices.revoke_device(
        actor=make_user("position-policy-revoker", "custodian"), pk=device.pk, reason="Retired"
    )
    for url in (registration, planned, prepare, review, path):
        assert client.get(url)["Permissions-Policy"] == DEFAULT_PERMISSIONS_POLICY


_DEVICE_POSITION = {
    "latitude": "-90",
    "longitude": "179.123456789012345678901",
    "accuracy_m": "1e-7",
    "captured_at": "2025-01-06T14:15:06.789Z",
}


def test_position_survives_form_validation_delivery_and_saved_recovery(client, lab):
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Pending grab")
    sample.tests.add(lab["tests"]["lead"])
    device = _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    scope = client.get(path).context["field_scope"]
    saved = _saved_entry(sample, include_fields=True, device_position=json.dumps(_DEVICE_POSITION))
    fields = saved["fields"]
    headers = {SCOPE_HEADER: scope, "X-VR-Form": "1"}

    invalid = client.post(path, {**fields, "collector_name": ""}, headers=headers)
    assert invalid.context["form"]["device_position"].value() == fields["device_position"]
    assert not FieldCollectionDelivery.objects.exists()

    posted = client.post(path, fields, headers=headers)
    assert posted[RECORDED_HEADER] == fields["delivery_id"]
    receipt = FieldCollectionDelivery.objects.get(device=device, delivery_id=fields["delivery_id"])
    assert receipt.event.after["device_position"] == _DEVICE_POSITION
    sample.refresh_from_db()
    assert sample.collection_location == fields["collection_location"]
    assert sample.collected_at == datetime(2025, 1, 6, 9, 15, tzinfo=UTC)

    reordered = json.dumps(_DEVICE_POSITION, sort_keys=True)
    replay = client.post(path, {**fields, "device_position": reordered}, headers=headers)
    assert replay[RECORDED_HEADER] == fields["delivery_id"]
    different = {**_DEVICE_POSITION, "accuracy_m": "0.25"}
    changed = {**fields, "device_position": json.dumps(different)}
    absent = {key: value for key, value in fields.items() if key != "device_position"}
    assert [
        entry["state"]
        for entry in _check_saved(
            client, scope, saved, {**saved, "fields": changed}, {**saved, "fields": absent}
        ).json()["entries"]
    ] == ["recorded", "blocked", "blocked"]
    for attempt in (changed, absent, changed, absent):
        assert RECORDED_HEADER not in client.post(path, attempt, headers=headers)
    conflicts = AuditEvent.objects.filter(action=field_devices.COLLECTION_DELIVERY_CONFLICT)
    assert conflicts.count() == 2
    assert all(conflict.before["device_position"] == _DEVICE_POSITION for conflict in conflicts)
    assert conflicts.get(after__device_position__isnull=False).after["device_position"] == different
    assert FieldCollectionDelivery.objects.count() == 1
    assert AuditEvent.objects.filter(action="submission.sample_collected").count() == 1
    receipt.event.refresh_from_db()
    assert receipt.event.after["device_position"] == _DEVICE_POSITION


@pytest.mark.parametrize(
    "position",
    [
        "null",
        "[]",
        " " * 513,
        json.dumps({**_DEVICE_POSITION, "longitude": "180.000000000000000000001"}),
        json.dumps({**_DEVICE_POSITION, "latitude": "-91"}),
        json.dumps({**_DEVICE_POSITION, "accuracy_m": "-1e-7"}),
        json.dumps({**_DEVICE_POSITION, "accuracy_m": "NaN"}),
        json.dumps({**_DEVICE_POSITION, "accuracy_m": "1e309"}),
        json.dumps({**_DEVICE_POSITION, "accuracy_m": "1e-1000000"}),
        json.dumps({**_DEVICE_POSITION, "accuracy_m": 1.5}),
        json.dumps({**_DEVICE_POSITION, "captured_at": "2025-02-30T14:15:06.789Z"}),
        json.dumps({**_DEVICE_POSITION, "captured_at": "2025-01-06T14:15:06.789-05:00"}),
        json.dumps({**_DEVICE_POSITION, "method": "claimed GPS"}),
        json.dumps(_DEVICE_POSITION)[:-1] + ', "latitude": "0"}',
        [json.dumps(_DEVICE_POSITION), ""],
    ],
)
def test_invalid_device_position_keeps_the_draft_and_declared_values(client, lab, position):
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Pending grab")
    sample.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    fields = _collection_entries(
        submission, delivery_id=str(uuid4()), time_zone="UTC", device_position=position
    )
    response = client.post(path, fields)
    assert response.status_code == 200
    assert "device_position" in response.context["form"].errors
    assert response.context["form"]["collection_location"].value() == fields["collection_location"]
    sample.refresh_from_db()
    assert sample.collected_at is None
    assert not FieldCollectionDelivery.objects.exists()


def test_device_clock_uses_a_fresh_scoped_read_without_recording_a_collection(client, lab):
    _register_browser(client, lab["a"]["user"])
    page = client.get(reverse("field:device"))
    scope = page.context["field_scope"]
    url = reverse("field:collection-status")
    assert f'data-field-clock data-scope="{scope}" data-collection-check-url="{url}"'.encode() in (
        page.content
    )

    events = AuditEvent.objects.count()
    for server_now in (1_791_638_910_001, 1_791_638_910_032):
        with patch("commercial.field_collection_access._current_time_ms", return_value=server_now):
            response = _check_saved(client, scope)
        assert response.json()["server_now"] == server_now
        assert response.json()["entries"] == []
        assert "clock_token" not in response.json()
        assert "no-store" in response["Cache-Control"]
    assert AuditEvent.objects.count() == events
    assert not FieldCollectionDelivery.objects.exists()


def test_collection_clock_reading_requires_one_eligible_owned_delivery(client, lab):
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Sampling point")
    foreign = _sample(_submission(lab["b"], "SUB-002", "COC-002"), "Another client's sample")
    sample.tests.add(lab["tests"]["lead"])
    foreign.tests.add(lab["tests"]["lead"])
    device = _register_browser(client, lab["a"]["user"])
    scope = client.get(_collection_form_path(sample)).context["field_scope"]
    metadata = _saved_entry(sample)
    events = AuditEvent.objects.count()

    response = _check_saved(client, scope, metadata, clock_check=True)
    assert response.json()["clock_token"]
    assert response.json()["entries"][0]["state"] == "open"
    assert "no-store" in response["Cache-Control"]

    assert "clock_token" not in _check_saved(client, scope, metadata).json()
    for entries in ((), (metadata, metadata), (_saved_entry(sample, include_fields=True),)):
        assert "clock_token" not in _check_saved(client, scope, *entries, clock_check=True).json()
    for entry, state in (
        ({**metadata, "expected_revision": submission.revision + 1}, "stale"),
        (_saved_entry(foreign), "blocked"),
    ):
        result = _check_saved(client, scope, entry, clock_check=True).json()
        assert result["entries"][0]["state"] == state
        assert "clock_token" not in result
    sample.tests.clear()
    result = _check_saved(client, scope, metadata, clock_check=True).json()
    assert result["entries"][0]["state"] == "blocked" and "clock_token" not in result
    assert AuditEvent.objects.count() == events
    assert not FieldCollectionDelivery.objects.exists()

    field_devices.revoke_device(actor=lab["admin"], pk=device.pk, reason="Retired tablet")
    response = _check_saved(client, scope, metadata, clock_check=True)
    assert response.status_code == 403 and response.json() == {"state": "registration-revoked"}


def _collection_clock_packet(reading):
    server_now = reading["server_now"]
    return {
        "token": reading["clock_token"],
        "sent_ms": server_now - 5,
        "received_ms": server_now + 7,
        "elapsed_ms": 12,
    }


def test_collection_clock_evidence_survives_validation_and_freezes_on_first_delivery(client, lab):
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Sampling point")
    sample.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    scope = client.get(path).context["field_scope"]
    saved = _saved_entry(sample, include_fields=True)
    metadata = {key: val for key, val in saved.items() if key != "fields"}
    first_now, second_now = 1_791_638_910_001, 1_791_638_910_032
    with patch(
        "commercial.field_collection_access._current_time_ms", side_effect=[first_now, second_now]
    ):
        first = _check_saved(client, scope, metadata, clock_check=True).json()
        second = _check_saved(client, scope, metadata, clock_check=True).json()
    assert first["server_now"] == first_now and second["server_now"] == second_now
    assert first["clock_token"] != second["clock_token"]
    packet = _collection_clock_packet(first)
    raw_check = json.dumps(packet)
    fields = {**saved["fields"], "collection_clock_check": raw_check}
    headers = {SCOPE_HEADER: scope}

    invalid = client.post(path, {**fields, "collector_name": ""}, headers=headers)
    form = invalid.context["form"]
    assert "collector_name" in form.errors
    assert form["collection_clock_check"].value() == raw_check
    assert f'data-field-clock-server-now="{first_now}"'.encode() in invalid.content
    assert not FieldCollectionDelivery.objects.exists()

    recorded = client.post(path, fields, headers=headers)
    assert recorded[RECORDED_HEADER] == saved["delivery_id"]
    event = FieldCollectionDelivery.objects.get(delivery_id=saved["delivery_id"]).event
    evidence = {
        "server_now": first_now,
        "sent_ms": first_now - 5,
        "received_ms": first_now + 7,
        "elapsed_ms": 12,
        "low_ms": -105,
        "high_ms": 107,
    }
    assert event.after["collection_clock_check"] == evidence
    assert "collection_clock_check" not in event.before
    assert "delivery_clock" not in event.after

    retry = {**fields, "collection_clock_check": json.dumps(_collection_clock_packet(second))}
    assert client.post(path, retry, headers=headers)[RECORDED_HEADER] == saved["delivery_id"]
    assert _check_saved(client, scope, saved).json()["entries"][0]["state"] == "recorded"
    assert "clock_token" not in _check_saved(client, scope, metadata, clock_check=True).json()

    conflict = client.post(path, {**retry, "collection_location": "Other site"}, headers=headers)
    assert RECORDED_HEADER not in conflict
    refused = AuditEvent.objects.get(action=field_devices.COLLECTION_DELIVERY_CONFLICT)
    assert (
        "collection_clock_check" not in refused.before
        and "collection_clock_check" not in refused.after
    )
    event.refresh_from_db()
    assert event.after["collection_clock_check"] == evidence


@pytest.mark.parametrize(
    "invalid",
    [
        "invalid JSON",
        "oversize input",
        "oversize token",
        "tampered token",
        "duplicate field",
        "another delivery",
        "another sample",
        "another shipment",
        "another registration",
        "boolean",
        "float",
        "backward wall time",
        "unrepresentable wall time",
        "negative elapsed",
        "long elapsed",
        "inconsistent elapsed",
    ],
)
def test_invalid_collection_clock_evidence_does_not_block_delivery(client, lab, invalid):
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Sampling point")
    sample.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    scope = client.get(path).context["field_scope"]
    saved = _saved_entry(sample, include_fields=True)
    metadata = {key: val for key, val in saved.items() if key != "fields"}
    good = _collection_clock_packet(_check_saved(client, scope, metadata, clock_check=True).json())
    bad = good.copy()
    if invalid in {
        "another sample",
        "another shipment",
        "another registration",
        "another delivery",
    }:
        checked_client, checked_scope, checked_metadata = client, scope, metadata.copy()
        if invalid == "another sample":
            other = _sample(submission, "Other sampling point")
            other.tests.add(lab["tests"]["lead"])
            checked_metadata["sample_id"] = other.pk
        elif invalid == "another shipment":
            other = _sample(_submission(lab["a"], "SUB-002", "COC-002"), "Other shipment sample")
            other.tests.add(lab["tests"]["lead"])
            checked_metadata.update(submission_id=other.submission_id, sample_id=other.pk)
        elif invalid == "another registration":
            checked_client = Client()
            _register_browser(checked_client, lab["a"]["user"])
            checked_scope = checked_client.get(path).context["field_scope"]
        else:
            checked_metadata["delivery_id"] = str(uuid4())
        bad = _collection_clock_packet(
            _check_saved(checked_client, checked_scope, checked_metadata, clock_check=True).json()
        )
    else:
        bad.update(
            {
                "oversize token": {"token": "x" * 513},
                "tampered token": {"token": f"x{good['token']}"},
                "boolean": {"sent_ms": True},
                "float": {"elapsed_ms": 12.0},
                "backward wall time": {"received_ms": good["sent_ms"] - 1},
                "unrepresentable wall time": {"sent_ms": -(10**15), "received_ms": -(10**15) + 12},
                "negative elapsed": {"elapsed_ms": -1},
                "long elapsed": {"elapsed_ms": 8001, "received_ms": good["sent_ms"] + 8001},
                "inconsistent elapsed": {"elapsed_ms": 113},
            }.get(invalid, {})
        )
    raw = json.dumps(bad)
    raw = {
        "invalid JSON": "{",
        "oversize input": raw + " " * 1024,
        "duplicate field": [raw, raw],
    }.get(invalid, raw)
    fields = {
        **saved["fields"],
        "device_sent_at": "2026-12-04T19:45:52.837Z",
        "device_utc_offset_minutes": "0",
    }
    assert (
        client.post(path, {**fields, "collection_clock_check": raw})[RECORDED_HEADER]
        == saved["delivery_id"]
    )
    event = FieldCollectionDelivery.objects.get(delivery_id=saved["delivery_id"]).event
    assert "collection_clock_check" not in event.after and "delivery_clock" in event.after
    assert (
        client.post(path, {**fields, "collection_clock_check": json.dumps(good)})[RECORDED_HEADER]
        == saved["delivery_id"]
    )
    event.refresh_from_db()
    assert "collection_clock_check" not in event.after


def test_offline_capture_window_uses_this_sessions_sign_in(client, lab, settings):
    day_ms = 86_400_000
    signed_in = 1_750_000_000_000
    now = signed_in + 3 * day_ms
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 2
    user = lab["a"]["user"]
    with patch("commercial.field_collection_access._current_time_ms", return_value=signed_in):
        _register_browser(client, user)

    device_path = reverse("field:device")
    with patch("commercial.field_collection_access._current_time_ms", return_value=now):
        Client().force_login(user)
        page = client.get(device_path)
        scope = page.context["field_scope"]
        assert page.context["field_verified_at"] == signed_in
        assert page.context["field_offline_until"] == signed_in + 2 * day_ms
        response = _check_saved(client, scope)
        assert response.json() == {
            "scope": scope,
            "server_now": now,
            "verified_at": signed_in,
            "offline_until": signed_in + 2 * day_ms,
            "entries": [],
        }
        assert "no-store" in response["Cache-Control"]
        client.force_login(user)
        renewed = client.get(device_path)
        assert renewed.context["field_verified_at"] == now
        assert renewed.context["field_offline_until"] == now + 2 * day_ms
        assert renewed.context["field_scope"] == scope

    # A session that predates the capture window still has normal online collection access.
    session = client.session
    del session["field_collection_sign_in"]
    session.save()
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Older session")
    sample.tests.add(lab["tests"]["lead"])
    assert client.get(_collection_form_path(sample)).context["field_offline_until"] == 0
    assert (
        client.post(_collection_form_path(sample), _collection_entries(submission)).status_code
        == 302
    )


def test_status_confirms_only_exact_receipts_after_collection_leaves_planned_list(client, lab):
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Pending grab")
    sample.tests.add(lab["tests"]["lead"])
    device = _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    scope = client.get(path).context["field_scope"]
    saved = _saved_entry(sample, include_fields=True)
    metadata = {key: value for key, value in saved.items() if key != "fields"}
    assert _check_saved(client, scope, metadata).json()["entries"] == [
        {
            "submission_id": str(submission.pk),
            "sample_id": str(sample.pk),
            "delivery_id": metadata["delivery_id"],
            "state": "open",
            "owned": True,
            "can_print_saved": True,
            "label": sample.client_sample_id,
            "url": path,
        }
    ]

    headers = {SCOPE_HEADER: scope, "X-VR-Form": "1"}
    scoped_fields = {**saved["fields"], "field_scope": scope}
    posted = client.post(path, scoped_fields, headers=headers)
    assert posted.status_code == 204
    assert posted[RECORDED_HEADER] == saved["delivery_id"]
    native_retry = client.post(path, scoped_fields)
    assert native_retry.status_code == 302 and native_retry[RECORDED_HEADER] == saved["delivery_id"]
    planned = client.get(reverse("field:planned-samples"))
    assert not list(planned.context["page_obj"])
    assert planned.context["field_scope"] == scope
    assert b"Saved collections" in planned.content

    original_revision = submission.revision
    submission.refresh_from_db()
    assert submission.revision == original_revision + 1
    sample.delete()
    mismatch = {**saved, "fields": {**saved["fields"], "collection_location": "Different site"}}
    wrong_sample = {**saved, "sample_id": saved["sample_id"] + 1}
    other_submission = _submission(lab["a"], "SUB-002", "COC-002")
    wrong_submission = {**metadata, "submission_id": other_submission.pk}
    wrong_revision = {**saved, "expected_revision": submission.revision}
    checks = _check_saved(
        client, scope, metadata, saved, mismatch, wrong_sample, wrong_submission, wrong_revision
    ).json()["entries"]
    assert [result["state"] for result in checks] == [
        "blocked",
        "recorded",
        "blocked",
        "blocked",
        "blocked",
        "blocked",
    ]
    assert all(result["owned"] for result in checks)
    assert not any(result["can_print_saved"] for result in checks)
    assert [result.get("has_receipt") for result in checks] == [True, True, True, None, None, True]

    foreign_client = Client()
    _register_browser(foreign_client, lab["b"]["user"])
    foreign_scope = foreign_client.get(reverse("field:device")).context["field_scope"]
    [foreign] = _check_saved(foreign_client, foreign_scope, metadata).json()["entries"]
    assert foreign["owned"] is False and "has_receipt" not in foreign

    assert not AuditEvent.objects.filter(action=field_devices.COLLECTION_DELIVERY_CONFLICT).exists()
    assert (
        client.post(path, saved["fields"], headers=headers)[RECORDED_HEADER] == saved["delivery_id"]
    )
    conflict = client.post(path, mismatch["fields"], headers=headers)
    assert RECORDED_HEADER not in conflict
    assert FieldCollectionDelivery.objects.filter(device=device).count() == 1
    assert AuditEvent.objects.filter(action="submission.sample_collected").count() == 1
    submission.refresh_from_db()
    assert submission.revision == original_revision + 1

    submission.delete()
    result = _check_saved(client, scope, saved).json()["entries"][0]
    assert result["state"] == "blocked" and result["owned"] is False
    assert result["can_print_saved"] is False
    assert not {"has_receipt", "label", "url"}.intersection(result)


def test_collection_delivery_keeps_the_original_clock_and_server_receipt(client, lab, monkeypatch):
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Sampling point")
    sample.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    scope = client.get(path).context["field_scope"]
    headers = {SCOPE_HEADER: scope, "X-VR-Form": "1"}
    received = datetime(2026, 12, 4, 19, 45, 53, 986_879, tzinfo=UTC)
    sampled = received
    read_plan = field_device_views._read_collection_plan

    def slow_read_plan(*args):
        nonlocal sampled
        sampled += timedelta(seconds=15)
        return read_plan(*args)

    monkeypatch.setattr(field_device_views, "now", lambda: sampled)
    monkeypatch.setattr(field_device_views, "_read_collection_plan", slow_read_plan)
    saved = _saved_entry(sample, include_fields=True)
    data = {
        **saved["fields"],
        "device_sent_at": "2026-12-04T19:45:52.837Z",
        "device_utc_offset_minutes": "-300",
        "server_received_at": "2025-01-01T00:00:00.000Z",
        "difference_ms": "0",
    }
    result = client.post(path, data, headers=headers)
    assert result[RECORDED_HEADER] == saved["delivery_id"]
    event = FieldCollectionDelivery.objects.get(delivery_id=saved["delivery_id"]).event
    assert "delivery_clock" not in event.before
    clock = {
        "device_sent_at": "2026-12-04T19:45:52.837Z",
        "device_utc_offset_minutes": -300,
        "server_received_at": "2026-12-04T19:45:53.986Z",
        "difference_ms": -1149,
    }
    assert event.after["delivery_clock"] == clock

    retry = {
        **data,
        "device_sent_at": "2026-12-04T20:00:00.000Z",
        "device_utc_offset_minutes": "345",
    }
    assert client.post(path, retry, headers=headers)[RECORDED_HEADER] == saved["delivery_id"]
    assert _check_saved(client, scope, saved).json()["entries"][0]["state"] == "recorded"
    assert not AuditEvent.objects.filter(action=field_devices.COLLECTION_DELIVERY_CONFLICT).exists()

    conflict = client.post(path, {**retry, "collection_location": "Another point"}, headers=headers)
    assert RECORDED_HEADER not in conflict
    conflict_event = AuditEvent.objects.get(action=field_devices.COLLECTION_DELIVERY_CONFLICT)
    assert "delivery_clock" not in conflict_event.after
    assert "delivery_clock" not in conflict_event.before
    event.refresh_from_db()
    assert event.after["delivery_clock"] == clock
    assert AuditEvent.objects.filter(action="submission.sample_collected").count() == 1


@pytest.mark.parametrize(
    "transport",
    [
        {},
        {"device_sent_at": "2026-12-04T19:45:52.837Z"},
        {"device_sent_at": "2026-12-32T19:45:52.837Z", "device_utc_offset_minutes": "0"},
        {"device_sent_at": "2026-12-04T19:45:52.837+00:00", "device_utc_offset_minutes": "0"},
        {"device_sent_at": "2026-12-04T19:45:52Z", "device_utc_offset_minutes": "0"},
        {"device_sent_at": "2026-12-04T19:45:52.837Z", "device_utc_offset_minutes": "841"},
        {"device_sent_at": "2026-12-04T19:45:52.837Z", "device_utc_offset_minutes": "1e2"},
        {"device_sent_at": "2026-12-04T19:45:52.837Z", "device_utc_offset_minutes": "9" * 1000},
        {"device_sent_at": "2026-12-04T19:45:52.837Z", "device_utc_offset_minutes": ["0", "0"]},
        {"device_sent_at": "0001-01-01T00:00:00.000Z", "device_utc_offset_minutes": "-1"},
        {"server_received_at": "2025-01-01T00:00:00.000Z", "difference_ms": "0"},
    ],
)
def test_collection_omits_unavailable_clock_without_changing_delivery(client, lab, transport):
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Sampling point")
    sample.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    entries = _collection_entries(submission, delivery_id=str(uuid4()))
    assert client.post(path, {**entries, **transport})[RECORDED_HEADER] == entries["delivery_id"]
    event = FieldCollectionDelivery.objects.get(delivery_id=entries["delivery_id"]).event
    assert "delivery_clock" not in event.after

    retry = {
        **entries,
        "device_sent_at": "2026-12-04T19:45:52.837Z",
        "device_utc_offset_minutes": "840",
    }
    assert client.post(path, retry)[RECORDED_HEADER] == entries["delivery_id"]
    event.refresh_from_db()
    assert "delivery_clock" not in event.after


def test_saved_status_preserves_identifiers_above_javascript_integer_precision(client, lab):
    submission = _submission(lab["a"], "SUB-001", "COC-001", pk=9007199254740993)
    sample = _sample(submission, "Sampling point", pk=9007199254740995)
    sample.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    scope = client.get(path).context["field_scope"]
    saved = {
        **_saved_entry(sample),
        "submission_id": "9007199254740993",
        "sample_id": "9007199254740995",
    }

    result = _check_saved(client, scope, saved).json()["entries"][0]
    assert result["state"] == "open" and result["url"] == path
    assert result["submission_id"] == saved["submission_id"]
    assert result["sample_id"] == saved["sample_id"]


def test_sibling_collections_keep_the_original_plan_and_delivery_identity(client, lab):
    shipment = _submission(lab["a"], "SUB-001", "COC-001")
    samples = [_sample(shipment, f"Outfall {i}") for i in (1, 2, 3)]
    for sample in samples:
        sample.tests.add(lab["tests"]["lead"])
    saved = [_saved_entry(sample, include_fields=True) for sample in samples]
    device = _register_browser(client, lab["a"]["user"])
    scope = client.get(_collection_form_path(samples[0])).context["field_scope"]
    headers = {SCOPE_HEADER: scope}
    first_revision = shipment.revision
    for index in (2, 0, 1):
        entry = saved[index]
        path = _collection_form_path(samples[index])
        check = _check_saved(client, scope, *saved).json()["entries"]
        assert check[index]["state"] == "open" and check[index]["url"] == path
        # Preserve inline field errors without a false stale warning after a sibling.
        if index == 1:
            invalid = client.post(path, {**entry["fields"], "collector_name": ""}, headers=headers)
            assert "collector_name" in invalid.context["form"].errors
            assert not invalid.context["form"].non_field_errors()
        result = client.post(path, entry["fields"], headers=headers)
        assert result.status_code == 302 and result[RECORDED_HEADER] == entry["delivery_id"]

    assert [r["state"] for r in _check_saved(client, scope, *saved).json()["entries"]] == [
        "recorded"
    ] * 3
    last = saved[1]
    last_path = _collection_form_path(samples[1])
    replay = client.post(last_path, last["fields"], headers=headers)
    assert replay[RECORDED_HEADER] == last["delivery_id"]
    event = FieldCollectionDelivery.objects.get(
        device=device, delivery_id=last["delivery_id"]
    ).event
    assert event.before["revision"] == first_revision + 2
    assert event.after["revision"] == first_revision + 3
    assert event.after["plan_revision"] == first_revision
    # The actual pre-write revision cannot substitute for the revision of the saved plan.
    altered = {**last["fields"], "expected_revision": first_revision + 2}
    assert RECORDED_HEADER not in client.post(last_path, altered, headers=headers)
    conflict = AuditEvent.objects.get(action=field_devices.COLLECTION_DELIVERY_CONFLICT)
    assert (conflict.before["revision"], conflict.after["revision"]) == (
        first_revision,
        first_revision + 2,
    )
    shipment.refresh_from_db()
    assert shipment.revision == first_revision + 3
    assert FieldCollectionDelivery.objects.count() == 3


@pytest.mark.parametrize("intervening_change", ["portal_edit", "other_registration", "unkeyed"])
def test_sibling_delivery_refuses_a_gap_in_receipts_from_this_registration(
    client, lab, intervening_change
):
    shipment = _submission(lab["a"], "SUB-001", "COC-001")
    samples = [_sample(shipment, f"Station {i}") for i in (1, 2, 3)]
    for sample in samples:
        sample.tests.add(lab["tests"]["lead"])
    actor = lab["a"]["user"]
    _register_browser(client, actor)
    scope = client.get(_collection_form_path(samples[0])).context["field_scope"]
    target = _saved_entry(samples[2], include_fields=True)

    if intervening_change == "portal_edit":
        submissions.update_submission(
            actor=actor,
            submission_id=shipment.pk,
            expected_revision=shipment.revision,
            project=shipment.project,
            coc_reference="Revised custody reference",
        )
    else:
        other = Client() if intervening_change == "other_registration" else client
        if other is not client:
            _register_browser(other, actor)
        first = _saved_entry(samples[0], include_fields=True)["fields"]
        if intervening_change == "unkeyed":
            del first["delivery_id"]
        assert other.post(_collection_form_path(samples[0]), first).status_code == 302

    # A later, well-identified sibling delivery cannot bridge the unrelated change.
    shipment.refresh_from_db()
    following = _saved_entry(samples[1], include_fields=True, expected_revision=shipment.revision)
    accepted = client.post(
        _collection_form_path(samples[1]), following["fields"], headers={SCOPE_HEADER: scope}
    )
    assert accepted[RECORDED_HEADER] == following["delivery_id"]
    assert _check_saved(client, scope, target).json()["entries"][0]["state"] == "stale"
    rejected = client.post(
        _collection_form_path(samples[2]), target["fields"], headers={SCOPE_HEADER: scope}
    )
    assert b"This submission changed since you opened this page." in rejected.content
    assert not FieldCollectionDelivery.objects.filter(delivery_id=target["delivery_id"]).exists()
    samples[2].refresh_from_db()
    assert samples[2].collected_at is None


def test_saved_collection_requires_review_after_a_change_and_blocks_after_submission(client, lab):
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Sampling point")
    sample.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    scope = client.get(path).context["field_scope"]
    saved = _saved_entry(sample, include_fields=True)
    submission.revision += 1
    submission.save(update_fields=["revision"])

    result = _check_saved(client, scope, saved).json()["entries"][0]
    assert result["state"] == "stale" and result["url"] == path
    assert result["can_print_saved"] is True
    rejected = client.post(path, saved["fields"], headers={SCOPE_HEADER: scope})
    assert b"This submission changed" in rejected.content
    assert RECORDED_HEADER not in rejected
    assert not FieldCollectionDelivery.objects.exists()

    submission.status = Submission.Status.SUBMITTED
    submission.save(update_fields=["status"])
    result = _check_saved(client, scope, saved).json()["entries"][0]
    assert result["state"] == "blocked" and "url" not in result
    assert result["can_print_saved"] is True
    sample.refresh_from_db()
    assert sample.collected_at is None

    sample.delete()
    [removed] = _check_saved(client, scope, saved).json()["entries"]
    assert removed["state"] == "blocked" and removed["can_print_saved"] is True
    assert "label" not in removed and "url" not in removed


def test_collection_preparation_status_and_send_use_the_current_active_registration(client, lab):
    owner = lab["a"]["user"]
    colleague = make_user("saved-field-colleague", client=owner.client)
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Private sample")
    sample.tests.add(lab["tests"]["lead"])
    owner_device = _register_browser(client, owner)
    path = _collection_form_path(sample)
    owner_form = client.get(path)
    scope = owner_form.context["field_scope"]
    assert owner_form.context["form"]["field_scope"].value() == scope
    saved = _saved_entry(sample, include_fields=True)

    colleague_device = _register_browser(client, colleague)
    assert owner_device.browser_id == colleague_device.browser_id
    colleague_scope = client.get(path).context["field_scope"]
    assert colleague_scope != scope
    assert client.get(path, headers={SCOPE_HEADER: colleague_scope}).status_code == 200
    prepared = client.get(path, headers={SCOPE_HEADER: scope})
    assert prepared.status_code == 403 and prepared[STATE_HEADER] == "scope-mismatch"
    response = _check_saved(client, scope, saved)
    assert response.status_code == 403 and response.json() == {"state": "scope-mismatch"}
    blocked = client.post(path, saved["fields"], headers={SCOPE_HEADER: scope})
    assert blocked.status_code == 403 and blocked[STATE_HEADER] == "scope-mismatch"
    blocked = client.post(path, {**saved["fields"], "field_scope": scope})
    assert blocked.status_code == 403 and RECORDED_HEADER not in blocked

    _register_browser(client, lab["b"]["user"])
    foreign_scope = client.get(reverse("field:device")).context["field_scope"]
    result = _check_saved(client, foreign_scope, saved).json()["entries"][0]
    assert result["state"] == "blocked" and result["owned"] is False
    assert result["can_print_saved"] is False
    assert "label" not in result and "url" not in result
    assert not FieldCollectionDelivery.objects.exists()

    field_devices.revoke_device(actor=lab["admin"], pk=owner_device.pk, reason="Retired tablet")
    client.force_login(owner)
    prepared = client.get(path, headers={SCOPE_HEADER: scope})
    assert prepared.status_code == 403 and prepared[STATE_HEADER] == "registration-revoked"
    denied = _check_saved(client, scope, saved)
    assert denied.status_code == 403 and denied.json() == {"state": "registration-revoked"}
    denied = client.post(path, saved["fields"], headers={SCOPE_HEADER: scope})
    assert denied.status_code == 403 and denied[STATE_HEADER] == "registration-revoked"
    assert RECORDED_HEADER not in denied and not FieldCollectionDelivery.objects.exists()
    page = client.get(reverse("field:device"))
    assert f'data-field-revoked data-scope="{scope}"'.encode() in page.content
    assert b"data-field-recovery" not in page.content

    # HTMX would otherwise follow a sign-in redirect into another dialog.
    client.logout()
    headers = {SCOPE_HEADER: scope, "X-VR-Form": "1"}
    for response in (
        client.get(path, headers=headers),
        client.post(path, saved["fields"], headers=headers),
    ):
        assert response.status_code == 401 and response[STATE_HEADER] == "sign-in-required"
        assert "HX-Location" not in response and "HX-Redirect" not in response
    assert client.get(path).status_code == 302


def test_saved_status_requires_post_csrf_and_active_client(lab):
    client = Client(enforce_csrf_checks=True)
    check_path = reverse("field:collection-status")
    assert client.get(check_path).status_code == 405
    client.force_login(lab["a"]["user"])
    assert _check_saved(client, "").status_code == 403
    page = client.get(reverse("field:device"))
    token = page.cookies["csrftoken"].value
    options = {"content_type": "application/json", "headers": {"X-CSRFToken": token}}
    assert client.post(check_path, {"entries": []}, **options).status_code == 403
    client.force_login(lab["admin"])
    assert client.post(check_path, {"entries": []}, **options).status_code == 403
    del client.cookies["sessionid"]
    assert client.post(check_path, {"entries": []}, **options).status_code == 401


def test_saved_status_checks_shipment_revisions_only_for_the_registered_clients_drafts(client, lab):
    own_draft = _submission(lab["a"], "SUB-001", "COC-001", revision=6)
    submitted = _submission(lab["a"], "SUB-002", "COC-002", status=Submission.Status.SUBMITTED)
    other_draft = _submission(lab["b"], "SUB-003", "COC-003", revision=9)
    device = _register_browser(client, lab["a"]["user"])
    scope = field_device_views.collection_scope(device)
    shipments = [str(draft.pk) for draft in (own_draft, submitted, other_draft)]
    response = _check_saved(client, scope, shipments=shipments)
    assert response.status_code == 200 and "no-store" in response["Cache-Control"]
    assert response.json()["shipment_revisions"] == {str(own_draft.pk): "6"}
    assert "shipment_revisions" not in _check_saved(client, scope).json()

    for invalid in ({}, [True], ["0"], [shipments[0]] * 51):
        rejected = _check_saved(client, scope, shipments=invalid)
        assert rejected.status_code == 400
        assert rejected.json() == {"state": "invalid-request"}

    other_device = _register_browser(client, lab["b"]["user"])
    denied = _check_saved(client, scope, shipments=shipments)
    assert denied.status_code == 403 and denied.json() == {"state": "scope-mismatch"}
    other_scope = field_device_views.collection_scope(other_device)
    assert _check_saved(client, other_scope, shipments=shipments).json()["shipment_revisions"] == {
        str(other_draft.pk): "9"
    }


def test_registered_browser_lists_and_searches_only_its_clients_planned_samples(
    client, lab, django_assert_max_num_queries
):
    draft = _submission(lab["a"], "SUB-001", "COC-003")
    samples = [
        _sample(draft, f"Wetland-{index:02}", planned_collection_on=date(2025, 1, 6))
        for index in range(25)
    ]
    last = _sample(draft, "Wetland-25")
    _sample(draft, "Already collected", collected_at=datetime(2025, 1, 6, tzinfo=UTC))
    for status in (Submission.Status.SUBMITTED, Submission.Status.RETURNED):
        other_state = _submission(lab["a"], f"SUB-{status}", f"COC-{status}", status=status)
        _sample(other_state, f"Wetland-{status}")
    other_client = _submission(lab["b"], "SUB-002", "COC-004")
    _sample(other_client, "Wetland-other")
    # Registrations are account-scoped, but any active sampler for the client can help its crew.
    teammate = make_user("field-teammate", client=lab["a"]["client"])
    _register_browser(client, teammate)
    path = reverse("field:planned-samples")
    assert f'href="{path}"'.encode() in client.get(reverse("field:device")).content

    with django_assert_max_num_queries(20):
        response = client.get(path, {"q": "wetland", "sort": "sample"})
    assert "no-store" in response["Cache-Control"]
    assert list(response.context["page_obj"]) == samples
    assert _collection_form_path(samples[0]).encode() in response.content
    detail = reverse("client_commercial:submission-detail", args=[draft.pk])
    assert f'href="{detail}"'.encode() in response.content
    assert b"2025-01-06" in response.content

    for term in (draft.project.name, draft.number, draft.coc_reference):
        response = client.get(path, {"q": term, "sort": "sample", "page": 2})
        assert list(response.context["page_obj"]) == [last]
    response = client.get(path, {"q": other_client.coc_reference})
    assert b"No planned samples match these filters" in response.content
    assert b"Wetland-other" not in response.content
    response = client.get(path, {"q": "x" * 201})
    assert "q" in response.context["filter_form"].errors
    assert b"These filters cannot be applied" in response.content


def test_prepare_shipment_lists_the_complete_uncollected_draft_at_one_revision(
    client, lab, django_assert_max_num_queries
):
    draft = _submission(lab["a"], "SUB-001", "COC-001", revision=6)
    eligible = [_sample(draft, f"Creek-{index:02}") for index in range(26)]
    for sample in eligible:
        sample.tests.add(lab["tests"]["lead"])
    incomplete = _sample(draft, "Missing requested tests")
    collected = _sample(draft, "Already sampled", collected_at=datetime(2025, 1, 6, tzinfo=UTC))
    other = _sample(_submission(lab["a"], "SUB-002", "COC-002"), "Other draft")
    teammate = make_user("teammate", client=lab["a"]["client"])
    device = _register_browser(client, teammate)

    path = reverse("field:prepare-shipment", args=[draft.pk])
    detail = reverse("client_commercial:submission-detail", args=[draft.pk])
    assert f'href="{path}"'.encode() in client.get(detail).content
    # Include seven bulk declaration reads in the page budget, regardless of the sample count
    # (the seventh reads the kit bottles assigned to the samples). General-list filters must
    # leave both the declaration and preparation rows complete.
    with django_assert_max_num_queries(27):
        response = client.get(path, {"q": "Creek-01", "page": 2, "per_page": 25})
    assert response.status_code == 200 and "no-store" in response["Cache-Control"]
    assert response.context["shipment"] == draft
    assert response.context["field_scope"] == field_device_views.collection_scope(device)
    assert response.context["samples"] == [*eligible, incomplete]
    declaration = response.context["declaration"]
    assert declaration["draft_revision"] == draft.revision
    assert [sample["id"] for sample in declaration["samples"]] == [
        sample.pk for sample in [*eligible, incomplete, collected]
    ]
    assert declaration["samples"][-2]["tests"] == []
    assert declaration["samples"][-1]["collected_at"]
    assert b'data-field-shipment-revision="6"' in response.content
    assert response.content.count(b"data-field-plan-ready") == len(eligible)
    assert _collection_form_path(eligible[-1]).encode() in response.content
    assert b"No tests requested" in response.content
    assert b"Already sampled" in response.content
    assert b"Other draft" not in response.content
    for excluded in (collected, other):
        assert _collection_form_path(excluded).encode() not in response.content

    empty = _submission(lab["a"], "SUB-003", "COC-003")
    path = reverse("field:prepare-shipment", args=[empty.pk])
    response = client.get(path)
    assert b"No samples awaiting collection" in response.content
    assert b"No samples yet" in response.content
    assert response.context["declaration"]["samples"] == []
    assert b"data-field-prepare" in response.content
    detail = reverse("client_commercial:submission-detail", args=[empty.pk])
    assert f'href="{path}"'.encode() in client.get(detail).content


def test_prepare_shipment_requires_own_draft_and_active_registration(client, lab):
    draft = _submission(lab["a"], "SUB-002", "COC-002")
    _sample(draft, "Draft sample")
    path = reverse("field:prepare-shipment", args=[draft.pk])
    assert client.get(path).status_code == 302
    client.force_login(lab["custodian"])
    assert client.get(path).status_code == 403
    client.force_login(lab["a"]["user"])
    assert client.get(path)["Location"] == reverse("field:device")
    _register_browser(client, lab["b"]["user"])
    assert client.get(path).status_code == 404
    device = _register_browser(client, lab["a"]["user"])
    assert client.post(path).status_code == 405

    for status in (
        Submission.Status.RETURNED,
        Submission.Status.SUBMITTED,
        Submission.Status.ACCEPTED,
    ):
        Submission.objects.filter(pk=draft.pk).update(status=status)
        assert client.get(path).status_code == 404
        detail = reverse("client_commercial:submission-detail", args=[draft.pk])
        assert f'href="{path}"'.encode() not in client.get(detail).content

    Submission.objects.filter(pk=draft.pk).update(status=Submission.Status.DRAFT)
    field_devices.revoke_device(actor=lab["admin"], pk=device.pk, reason="Retired tablet")
    assert client.get(path)["Location"] == reverse("field:device")


@pytest.mark.parametrize(
    ("window", "reason"),
    [
        ("disabled", "The laboratory has disabled offline shipment access."),
        ("expired", "Offline shipment access has expired."),
        ("legacy", "Sign in again and reopen this shipment to read its declaration offline."),
    ],
)
def test_no_offline_declaration_keeps_connected_review(client, lab, settings, window, reason):
    shipment = _submission(lab["a"], "SUB-002", "COC-002")
    _sample(shipment, "Laboratory draft sample", collected_at=datetime(2025, 1, 6, tzinfo=UTC))
    signed_in = 1_750_000_000_000
    with patch("commercial.field_collection_access._current_time_ms", return_value=signed_in):
        _register_browser(client, lab["a"]["user"])
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 0 if window == "disabled" else 1
    if window == "legacy":
        session = client.session
        del session["field_collection_sign_in"]
        session.save()
    current_time = signed_in + (86_400_000 if window == "expired" else 0)
    with patch("commercial.field_collection_access._current_time_ms", return_value=current_time):
        prepare = client.get(reverse("field:prepare-shipment", args=[shipment.pk]))
    review = reverse("field:review-shipment", args=[shipment.pk])

    assert prepare.status_code == 200 and "no-store" in prepare["Cache-Control"]
    assert prepare.context["declaration"] is None
    assert reason.encode() in prepare.content
    assert b"Laboratory draft sample" not in prepare.content
    assert f'href="{review}"'.encode() in prepare.content
    assert b"Laboratory draft sample" in client.get(review).content


def test_planned_bottle_lookup_matches_the_printed_code_against_the_current_plan(client, lab):
    draft = _submission(lab["a"], "SUB-001", "COC-001", revision=7)
    target = _sample(draft, "Upstream")
    target.containers.create(description="Small glass bottles", quantity=2)
    last_group = target.containers.create(description="Plastic bottle", quantity=1)
    code = planned_labels(draft, draft_revision=7)[-1].code
    # A sample ID can have the same text as a label. The two filters remain independent.
    other = _sample(draft, code)
    _register_browser(client, lab["a"]["user"])
    path = reverse("field:planned-samples")

    result = client.get(path, {"bottle_code": code.lower(), "q": draft.coc_reference})
    assert list(result.context["page_obj"]) == [target]
    assert b"Match the label to draft revision 7." in result.content
    assert list(client.get(path, {"q": code}).context["page_obj"]) == [other]
    assert not list(client.get(path, {"bottle_code": code, "q": code}).context["page_obj"])

    last_group.delete()
    missing = client.get(path, {"bottle_code": code})
    assert b"No planned samples match these filters" in missing.content
    assert not list(missing.context["page_obj"])
    prefix = code.rsplit("-", 1)[0]
    for malformed in ("PLN", f"{prefix}-00", f"{prefix}-1", f"{prefix}-003"):
        invalid = client.get(path, {"bottle_code": malformed})
        assert "bottle_code" in invalid.context["filter_form"].errors
        assert not list(invalid.context["page_obj"])
        assert b"Enter the full code" in invalid.content


def test_planned_bottle_lookup_respects_registration_client_and_collection_state(client, lab):
    owner = lab["a"]["user"]
    drafts = [
        _submission(lab["a"], "SUB-001", "COC-001"),
        _submission(lab["b"], "SUB-002", "COC-002"),
        _submission(lab["a"], "SUB-003", "COC-003", status=Submission.Status.RETURNED),
    ]
    samples = [_sample(draft, "Field grab") for draft in drafts]
    collected = _sample(drafts[0], "Collected", collected_at=datetime(2025, 1, 6, tzinfo=UTC))
    for sample in [*samples, collected]:
        sample.containers.create(description="Glass", quantity=1)

    path = reverse("field:planned-samples")
    own_code = planned_labels(drafts[0])[0].code
    client.force_login(owner)
    assert client.get(path, {"bottle_code": own_code}).url == reverse("field:device")
    device = _register_browser(client, owner)
    for code in (
        planned_labels(drafts[1])[0].code,
        planned_labels(drafts[2])[0].code,
        planned_labels(drafts[0])[-1].code,
        f"PLN-{drafts[1].pk}-{samples[0].pk}-01",
        f"PLN-{drafts[0].pk}-{samples[0].pk}-9999999999999999999",
    ):
        response = client.get(path, {"bottle_code": code})
        assert response.context["filter_form"].is_valid()
        assert b"No planned samples match these filters" in response.content
        assert not list(response.context["page_obj"])
    field_devices.revoke_device(actor=lab["admin"], pk=device.pk, reason="Returned tablet")
    assert client.get(path, {"bottle_code": own_code}).url == reverse("field:device")


def test_collection_plan_uses_the_planned_pdf_bottle_codes_for_each_group(client, lab):
    draft = _submission(lab["a"], "SUB-001", "COC-001", revision=3)
    downstream = _sample(draft, "Downstream", position=2)
    upstream = _sample(draft, "Upstream", position=1)
    downstream.containers.create(description="Sterile plastic", quantity=2)
    # Insert the upstream groups out of primary key order to check stable numbering.
    upstream.containers.create(pk=9002, description="Amber glass", quantity=2)
    upstream.containers.create(pk=9001, description="HDPE", quantity=3, preservation="On ice")
    _register_browser(client, lab["a"]["user"])

    expected_pdf_codes = []
    for sample, groups in (
        (upstream, [("HDPE", "On ice", range(1, 4)), ("Amber glass", "", range(4, 6))]),
        (downstream, [("Sterile plastic", "", range(1, 3))]),
    ):
        sample.tests.add(lab["tests"]["lead"])
        response = client.get(_collection_form_path(sample))
        assert response.status_code == 200
        assert b"Planned bottle label codes" in response.content
        assert b"Draft revision 3. These codes identify planned bottles." in response.content
        expected = []
        for description, preservation, numbers in groups:
            codes = [f"PLN-{draft.pk}-{sample.pk}-{number:02d}" for number in numbers]
            expected.append(
                {
                    "description": description,
                    "quantity": len(numbers),
                    "preservation": preservation,
                    "bottle_codes": codes,
                }
            )
            expected_pdf_codes.extend(codes)
            assert ", ".join(codes).encode() in response.content
        assert response.context["plan"]["containers"] == expected
        assert json.loads(response.context["plan_json"])["containers"] == expected

    labels = planned_labels(draft, draft_revision=draft.revision)
    assert [label.code for label in labels] == expected_pdf_codes
    assert all(label.draft_revision == draft.revision for label in labels)
    assert planned_labels(draft)[0].heading == f"PLANNED · {draft.number} · bottle 1 of 5"


def test_composite_collection_uses_lab_local_times_and_returns_to_list(client, lab, settings):
    settings.TIME_ZONE = "America/Chicago"
    draft = _submission(lab["a"], "SUB-001", "COC-001")
    planned = _sample(draft, "Composite-1", collection_type="composite")
    planned.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(planned)
    response = client.get(path, headers={"X-VR-Form": "1"})
    assert response.status_code == 200
    assert "no-store" in response["Cache-Control"]
    assert b"No containers declared." in response.content
    assert response.context["plan"]["containers"] == []
    assert b"Enter the local date and time at the sampling site." in response.content
    assert b"Collection time zone" in response.content
    assert b'<option value="America/Chicago" selected' in response.content
    # The two collection times, then the optional readings' and preservation steps' times.
    assert response.content.count(b'data-vr-time-zone-field="time_zone"') == 2 + len(
        field_readings.TIME_FIELDS
    )
    assert response.context["form"]["collection_started_at"].value() is None
    assert response.context["form"]["collected_at"].value() is None
    assert response.context["form"]["collector_name"].value() == planned.collector_name
    assert response.context["form"]["collection_location"].value() == planned.collection_location
    assert response.context["form"]["expected_revision"].value() == draft.revision
    detail = reverse("client_commercial:submission-detail", args=[draft.pk])
    assert f'href="{detail}"'.encode() in response.content

    data = _collection_entries(draft, collection_started_at="2025-01-06 08:15")
    result = client.post(path, data, headers={"X-VR-Form": "1"})
    destination = reverse("field:planned-samples")
    assert result.status_code == 204 and result["HX-Redirect"] == destination
    planned.refresh_from_db()
    assert planned.collection_started_at == datetime(2025, 1, 6, 14, 15, tzinfo=UTC)
    assert planned.collected_at == datetime(2025, 1, 6, 15, 15, tzinfo=UTC)
    page = client.get(destination)
    assert b"Collection recorded." in page.content
    assert b"No planned samples" in page.content
    portal = client.get(detail)
    assert data["collector_name"].encode() in portal.content
    assert data["collection_location"].encode() in portal.content


def test_collection_uses_selected_site_time_after_validation_error(client, lab, settings):
    settings.TIME_ZONE = "America/Chicago"
    draft = _submission(lab["a"], "SUB-001", "COC-001")
    planned = _sample(draft, "Grab-1")
    planned.tests.add(lab["tests"]["lead"])
    device = _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(planned)
    delivery_id = uuid4()
    data = _collection_entries(
        draft,
        delivery_id=str(delivery_id),
        time_zone="America/Phoenix",
        collected_at="2025-07-06T09:15",
    )
    response = client.post(path, {**data, "collector_name": ""})
    assert set(response.context["form"].errors) == {"collector_name"}
    assert b'<option value="America/Phoenix" selected' in response.content
    assert b'value="2025-07-06T09:15"' in response.content
    assert not FieldCollectionDelivery.objects.exists()

    # The explicit site choice persists even if the laboratory time zone changes.
    settings.TIME_ZONE = "America/Denver"
    assert client.post(path, data).status_code == 302
    planned.refresh_from_db()
    assert planned.collected_at == datetime(2025, 7, 6, 16, 15, tzinfo=UTC)
    delivery = FieldCollectionDelivery.objects.get(device=device, delivery_id=delivery_id)
    assert delivery.event.after["time_zone"] == "America/Phoenix"
    assert b"Collection already recorded." in client.post(path, data, follow=True).content


def test_collection_rejects_a_missing_selection_or_unknown_site_zone(client, lab):
    draft = _submission(lab["a"], "SUB-001", "COC-001")
    planned = _sample(draft, "Grab-1")
    planned.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(planned)

    for zone in ("", "America/Invalid"):
        response = client.post(path, _collection_entries(draft, time_zone=zone))
        assert set(response.context["form"].errors) == {"time_zone"}
        assert b'name="collected_at_occurrence"' not in response.content
        assert b"Jordan Sampler" in response.content
    planned.refresh_from_db()
    assert planned.collected_at is None


@pytest.mark.parametrize(("choice", "utc_hour"), [(0, 5), (1, 6)])
def test_collection_can_record_either_occurrence_of_a_repeated_hour(
    client, lab, settings, choice, utc_hour
):
    settings.TIME_ZONE = "America/New_York"
    draft = _submission(lab["a"], "SUB-001", "COC-001")
    planned = _sample(draft, "Grab-1")
    planned.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(planned)
    assert b'name="collected_at_occurrence"' not in client.get(path).content
    data = _collection_entries(draft, time_zone="America/New_York", collected_at="2025-11-02T01:30")

    response = client.post(path, data)
    form = response.context["form"]
    occurrence = "collected_at_occurrence"
    assert response.status_code == 200 and occurrence in form.errors
    assert form["collected_at"].value() == data["collected_at"]
    assert form["collector_name"].value() == data["collector_name"]
    assert form["collection_location"].value() == data["collection_location"]
    assert f'type="radio" name="{occurrence}"'.encode() in response.content
    choices = form.fields[occurrence].choices
    assert [label for _, label in choices] == [
        "First occurrence (EDT, UTC-04:00)",
        "Second occurrence (EST, UTC-05:00)",
    ]
    planned.refresh_from_db()
    assert planned.collected_at is None

    data[occurrence] = choices[choice][0]
    wrong_time = client.post(path, {**data, "collected_at": "2025-11-02T01:45"})
    assert occurrence in wrong_time.context["form"].errors
    # Detroit's repeated hour has the same instants. A different zone still needs a new choice.
    wrong_zone = client.post(path, {**data, "time_zone": "America/Detroit"})
    assert occurrence in wrong_zone.context["form"].errors
    result = client.post(path, data)
    assert result.status_code == 302 and result.url == reverse("field:planned-samples")
    planned.refresh_from_db()
    assert planned.collected_at == datetime(2025, 11, 2, utc_hour, 30, tzinfo=UTC)


def test_composite_collection_compares_the_two_chosen_instants(client, lab, settings):
    settings.TIME_ZONE = "America/Phoenix"
    draft = _submission(lab["a"], "SUB-001", "COC-001")
    planned = _sample(draft, "Composite-1", collection_type="composite")
    planned.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(planned)
    data = _collection_entries(
        draft,
        time_zone="America/New_York",
        collection_started_at="2025-11-02T01:50",
        collected_at="2025-11-02T01:10",
    )
    prompt = client.post(path, data)
    form = prompt.context["form"]
    assert b"Collection start occurrence" in prompt.content
    assert b"Collected time occurrence" in prompt.content
    assert b"This local time occurs twice in America/New_York." in prompt.content
    start = "collection_started_at_occurrence"
    end = "collected_at_occurrence"
    assert set(form.errors) == {start, end}
    start_choices = form.fields[start].choices
    end_choices = form.fields[end].choices

    reversed_times = client.post(path, {**data, start: start_choices[1][0], end: end_choices[0][0]})
    assert reversed_times.context["form"].errors
    assert reversed_times.context["form"][start].value() == start_choices[1][0]
    assert reversed_times.context["form"][end].value() == end_choices[0][0]
    result = client.post(path, {**data, start: start_choices[0][0], end: end_choices[1][0]})
    assert result.status_code == 302 and result.url == reverse("field:planned-samples")
    planned.refresh_from_db()
    assert planned.collection_started_at == datetime(2025, 11, 2, 5, 50, tzinfo=UTC)
    assert planned.collected_at == datetime(2025, 11, 2, 6, 10, tzinfo=UTC)


@pytest.mark.parametrize("corrected_choice", ["", "America/Los_Angeles 2025-01-15T16:45:00+00:00"])
def test_collection_rejects_a_choice_that_disagrees_with_an_unambiguous_server_time(
    client, lab, corrected_choice
):
    draft = _submission(lab["a"], "SUB-001", "COC-001")
    planned = _sample(draft, "Grab-1")
    planned.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(planned)
    delivery_id = uuid4()
    data = _collection_entries(
        draft,
        delivery_id=str(delivery_id),
        time_zone="America/Los_Angeles",
        collected_at="2025-01-15T08:45",
    )

    response = client.post(
        path, {**data, "collected_at_occurrence": "America/Los_Angeles 2025-01-15T15:45:00+00:00"}
    )
    form = response.context["form"]
    assert response.status_code == 200
    assert set(form.errors) == {"collected_at"}
    assert (
        "The selected occurrence no longer matches this local time."
        in form.errors["collected_at"][0]
    )
    assert form["collected_at"].value() == data["collected_at"]
    assert form["collector_name"].value() == data["collector_name"]
    assert b'name="collected_at_occurrence"' not in response.content
    planned.refresh_from_db()
    assert planned.collected_at is None
    assert not FieldCollectionDelivery.objects.exists()

    corrected = {**data, "collected_at_occurrence": corrected_choice} if corrected_choice else data
    assert client.post(path, corrected).status_code == 302
    planned.refresh_from_db()
    assert planned.collected_at == datetime(2025, 1, 15, 16, 45, tzinfo=UTC)
    assert (
        FieldCollectionDelivery.objects.get(delivery_id=delivery_id).event.after["time_zone"]
        == data["time_zone"]
    )


def test_collection_refuses_a_nonexistent_local_time_and_keeps_the_entries(client, lab, settings):
    settings.TIME_ZONE = "America/Phoenix"
    draft = _submission(lab["a"], "SUB-001", "COC-001")
    planned = _sample(draft, "Composite-1", collection_type="composite")
    planned.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(planned)
    data = _collection_entries(
        draft,
        time_zone="America/New_York",
        collection_started_at="2025-03-09T02:15",
        collected_at="2025-03-09T02:45",
    )
    response = client.post(path, data)
    form = response.context["form"]
    assert set(form.errors) == {"collection_started_at", "collected_at"}
    assert b"The clock change skipped this local time." in response.content
    assert b'name="collection_started_at_occurrence"' not in response.content
    assert b'name="collected_at_occurrence"' not in response.content
    assert form["collection_started_at"].value() == data["collection_started_at"]
    assert form["collected_at"].value() == data["collected_at"]
    assert form["collector_name"].value() == data["collector_name"]
    assert b'<option value="America/New_York" selected' in response.content
    planned.refresh_from_db()
    assert planned.collection_started_at is None and planned.collected_at is None


@pytest.mark.django_db(transaction=True)
def test_collection_form_reads_one_draft_revision_during_a_concurrent_edit(client, lab):
    account = lab["a"]
    original_shipment = {
        "carrier": "Synthetic north route",
        "cooler_count": 0,
        "declared_seal_numbers": "0007-A\nB&08",
        "special_instructions": "North gate\nUse entrance A & B",
    }
    revised_shipment = {
        "carrier": "Synthetic south route",
        "cooler_count": 2,
        "declared_seal_numbers": "0099-C",
        "special_instructions": "South gate",
    }
    draft = _submission(account, "SUB-001", "COC-001", **original_shipment)
    sample = _sample(
        draft, "Grab-1", planned_collection_on=date(2025, 1, 6), field_notes="North bank"
    )
    test = lab["tests"]["lead"]
    sample.tests.add(test)
    sample.containers.create(description="North bottle", quantity=1, preservation="On ice")
    _register_browser(client, account["user"])

    @transaction.atomic
    def replace_plan():
        updated = submissions.update_submission(
            actor=account["user"],
            submission_id=draft.pk,
            expected_revision=draft.revision,
            project=draft.project,
            **revised_shipment,
        )
        submissions.save_sample(
            actor=account["user"],
            submission_id=draft.pk,
            expected_revision=updated.revision,
            sample_id=sample.pk,
            client_sample_id=sample.client_sample_id,
            matrix=sample.matrix,
            collection_type=sample.collection_type,
            tests=[test],
            field_notes="South bank",
            planned_collection_on=date(2025, 1, 8),
            containers=[{"description": "South bottle", "quantity": 2, "preservation": "On ice"}],
        )

    def try_edit():
        # Wait for a real database lock or a commit, independently of thread scheduling.
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '250ms'")
                replace_plan()
        except OperationalError as error:
            if not isinstance(error.__cause__, LockNotAvailable):
                raise
            return False
        return True

    edit_committed = None

    def edit_before_bottles(execute, sql, params, many, context):
        nonlocal edit_committed
        if edit_committed is None and 'FROM "commercial_submissioncontainer"' in sql:
            edit_committed = in_other_connection(try_edit)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(edit_before_bottles):
        response = client.get(_collection_form_path(sample))
    assert edit_committed is not None
    if not edit_committed:
        replace_plan()  # The reader has now released its lock.

    assert response.status_code == 200
    plan = response.context["plan"]
    assert (
        response.context["form"]["expected_revision"].value(),
        plan["shipment"],
        plan["planned_collection_on"],
        plan["notes"],
        plan["containers"][0]["description"],
    ) in [
        (draft.revision, original_shipment, "2025-01-06", "North bank", "North bottle"),
        (draft.revision + 2, revised_shipment, "2025-01-08", "South bank", "South bottle"),
    ]


def test_collection_keeps_invalid_and_stale_entries_without_overwriting_the_draft(client, lab):
    draft = _submission(lab["a"], "SUB-001", "COC-001")
    planned = _sample(draft, "Grab-1")
    planned.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(planned)
    assert "collection_started_at" not in client.get(path).context["form"].fields

    data = _collection_entries(draft)
    invalid = client.post(path, {**data, "collected_at": "2099-01-06 09:15"})
    assert "collected_at" in invalid.context["form"].errors
    assert invalid.context["form"]["collector_name"].value() == data["collector_name"]
    draft.revision += 1
    draft.save(update_fields=["revision"])

    stale = client.post(path, data)
    assert b"This submission changed since you opened this page." in stale.content
    assert stale.context["form"]["collector_name"].value() == data["collector_name"]
    assert stale.context["form"]["expected_revision"].value() == str(data["expected_revision"])

    planned.collection_type = "composite"
    planned.save(update_fields=["collection_type"])
    changed_type = client.post(path, data)
    assert "collection_started_at" in changed_type.context["form"].errors
    assert b"This submission changed since you opened this page." in changed_type.content
    assert changed_type.context["form"]["collected_at"].value() == data["collected_at"]
    planned.refresh_from_db()
    assert planned.collected_at is None
    draft.refresh_from_db()
    assert draft.revision == data["expected_revision"] + 1


def test_collection_keeps_entries_if_a_changed_plan_has_no_requested_tests(client, lab):
    draft = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(draft, "Grab-1")
    sample.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    data = _collection_entries(draft)
    assert client.get(path).status_code == 200

    sample.tests.clear()
    draft.revision += 1
    draft.save(update_fields=["revision"])
    response = client.post(path, data, headers={"X-VR-Form": "1"})

    assert b"No tests requested" in response.content
    assert b"This submission changed since you opened this page." in response.content
    assert f'value="{data["collector_name"]}"'.encode() in response.content
    assert f'value="{data["collection_location"]}"'.encode() in response.content
    assert f'value="{data["collected_at"]}"'.encode() in response.content
    assert b'type="submit"' not in response.content
    sample.refresh_from_db()
    assert sample.collected_at is None


def test_no_longer_eligible_sample_returns_to_planned_list(client, lab):
    draft = _submission(lab["a"], "SUB-001", "COC-001")
    collected = _sample(draft, "Collected-1", collected_at=datetime(2025, 1, 5, tzinfo=UTC))
    submitted = _submission(lab["a"], "SUB-002", "COC-002", status=Submission.Status.SUBMITTED)
    shipped = _sample(submitted, "Shipped-1")
    _register_browser(client, lab["a"]["user"])
    for sample in (collected, shipped):
        path = _collection_form_path(sample)
        assert client.get(path)["Location"] == reverse("field:planned-samples")
        result = client.post(path, _collection_entries(sample.submission), follow=True)
        assert (
            b"This sample is no longer awaiting collection on a draft submission." in result.content
        )
        assert not list(result.context["page_obj"])
    collected.refresh_from_db()
    shipped.refresh_from_db()
    assert collected.collected_at == datetime(2025, 1, 5, tzinfo=UTC)
    assert shipped.collected_at is None


def test_collection_refuses_another_clients_sample_and_revoked_or_unregistered_browser(client, lab):
    own = _submission(lab["a"], "SUB-001", "COC-001")
    own_sample = _sample(own, "Own draft")
    other = _submission(lab["b"], "SUB-002", "COC-002")
    other_sample = _sample(other, "Other draft")
    own_path = _collection_form_path(own_sample)
    list_path = reverse("field:planned-samples")
    registration = reverse("field:device")
    assert client.get(list_path).status_code == 302

    client.force_login(lab["a"]["user"])
    assert client.get(list_path)["Location"] == registration
    assert client.get(own_path)["Location"] == registration
    assert client.post(own_path, _collection_entries(own))["Location"] == registration
    device = _register_browser(client, lab["a"]["user"])
    for path in (
        _collection_form_path(other_sample),
        reverse("field:collect-sample", args=[own.pk, other_sample.pk]),
    ):
        assert client.get(path).status_code == 404
        assert client.post(path, _collection_entries(own)).status_code == 404

    client.force_login(lab["b"]["user"])
    assert client.get(list_path)["Location"] == registration
    client.force_login(lab["admin"])
    assert client.get(list_path).status_code == 403
    assert client.post(own_path, _collection_entries(own)).status_code == 403

    field_devices.revoke_device(actor=lab["admin"], pk=device.pk, reason="Retired tablet")
    client.force_login(lab["a"]["user"])
    response = client.get(list_path, follow=True)
    assert response.redirect_chain == [(registration, 302)]
    assert b"Registration revoked" in response.content
    assert b"Own draft" not in response.content
    assert list_path.encode() not in response.content
    assert client.get(own_path)["Location"] == registration
    assert client.post(own_path, _collection_entries(own))["Location"] == registration
    own_sample.refresh_from_db()
    assert own_sample.collected_at is None


def test_retry_uses_original_collection_type_time_zone_and_registration(client, lab, settings):
    settings.TIME_ZONE = "America/New_York"
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Field composite", collection_type="composite")
    sample.tests.add(lab["tests"]["lead"])
    device = _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    form = client.get(path).context["form"]
    delivery_id = form["delivery_id"].value()
    data = _collection_entries(
        submission, delivery_id=str(delivery_id), collection_started_at="2025-01-06 08:00"
    )
    invalid = client.post(path, {**data, "collection_location": ""}).context["form"]
    assert "collection_location" in invalid.errors
    assert invalid["delivery_id"].value() == str(delivery_id)
    assert "data-vr-new-uuid" not in str(invalid["delivery_id"])
    assert not FieldCollectionDelivery.objects.exists()
    assert client.post(path, data).status_code == 302
    receipt = FieldCollectionDelivery.objects.get(device=device, delivery_id=delivery_id)
    assert receipt.event.after["collection_started_at"] == "2025-01-06T13:00:00+00:00"

    # An exact retry confirms the first save even after a later edit and a zone change.
    settings.TIME_ZONE = "America/Chicago"
    sample.refresh_from_db()
    sample.collection_type = "grab"
    sample.collection_started_at = None
    sample.save(update_fields=["collection_type", "collection_started_at"])
    response = client.post(path, data, follow=True)
    assert b"Collection already recorded." in response.content
    assert FieldCollectionDelivery.objects.count() == 1

    changed = client.post(path, {**data, "collection_started_at": ""}, follow=True)
    assert b"already used with different collection details" in changed.content
    sample.refresh_from_db()
    assert sample.collection_started_at is None
    assert sample.collected_at == datetime(2025, 1, 6, 14, 15, tzinfo=UTC)
    field_devices.revoke_device(actor=lab["admin"], pk=device.pk, reason="Returned tablet")
    assert client.post(path, data)["Location"] == reverse("field:device")


def test_legacy_collection_form_can_correct_an_error_after_deployment(client, lab):
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Grab-1")
    sample.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    entries = _collection_entries(submission)
    invalid = client.post(path, {**entries, "collection_location": ""})
    assert "collection_location" in invalid.context["form"].errors
    assert b'name="delivery_id"' not in invalid.content
    assert b'name="time_zone"' in invalid.content
    assert client.post(path, entries).status_code == 302
    sample.refresh_from_db()
    assert sample.collection_location == entries["collection_location"]


@pytest.mark.parametrize(
    ("historical_zone", "replay_confirmed"), [("-05", True), ("Unrecognized", False)]
)
def test_legacy_retry_checks_its_original_zone_after_lab_zone_changes(
    client, lab, settings, historical_zone, replay_confirmed
):
    settings.TIME_ZONE = "Etc/GMT+5"
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Grab-1")
    sample.tests.add(lab["tests"]["lead"])
    device = _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    delivery_id = uuid4()
    data = _collection_entries(submission, delivery_id=str(delivery_id))
    assert b'<option value="Etc/GMT+5" selected' in client.get(path).content
    record_event = field_devices.record_event

    def save_legacy_zone(**kwargs):
        # Insert an event with the abbreviation Django wrote before the zone was selectable.
        kwargs["after"]["time_zone"] = historical_zone
        return record_event(**kwargs)

    with patch.object(field_devices, "record_event", side_effect=save_legacy_zone):
        assert client.post(path, data).status_code == 302

    settings.TIME_ZONE = "America/Los_Angeles"
    response = client.post(path, data, follow=True)
    if replay_confirmed:
        assert b"Collection already recorded." in response.content
        invalid = client.post(path, {**data, "collection_location": ""})
        assert set(invalid.context["form"].errors) == {"collection_location"}
        assert b'<option value="Etc/GMT+5" selected' in invalid.content
        site_zone = invalid.context["form"]["time_zone"].value()
        corrected = client.post(path, {**data, "time_zone": site_zone}, follow=True)
        assert b"Collection already recorded." in corrected.content
    else:
        assert set(response.context["form"].errors) == {"time_zone"}
    sample.refresh_from_db()
    event = FieldCollectionDelivery.objects.get(device=device, delivery_id=delivery_id).event
    assert sample.collected_at == datetime(2025, 1, 6, 14, 15, tzinfo=UTC)
    assert event.after["time_zone"] == historical_zone


def test_legacy_collection_accepts_an_occurrence_chosen_before_deployment(client, lab, settings):
    settings.TIME_ZONE = "America/New_York"
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Grab-1")
    sample.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    data = _collection_entries(
        submission,
        delivery_id=str(uuid4()),
        collected_at="2025-11-02T01:30",
        collected_at_occurrence="2025-11-02T06:30:00+00:00",
    )
    response = client.post(path, {**data, "collection_location": ""})
    form = response.context["form"]
    assert set(form.errors) == {"collection_location"}
    assert form["collected_at_occurrence"].value() == ("America/New_York 2025-11-02T06:30:00+00:00")
    assert client.post(path, data).status_code == 302
    sample.refresh_from_db()
    assert sample.collected_at == datetime(2025, 11, 2, 6, 30, tzinfo=UTC)


def test_retry_only_confirms_removed_sample_in_existing_owned_shipment(client, lab):
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Grab-1")
    sample.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    data = _collection_entries(submission, delivery_id=str(uuid4()))
    assert client.post(path, data).status_code == 302
    sample.delete()
    assert b"Collection already recorded." in client.post(path, data, follow=True).content
    assert client.get(path).status_code == 404
    assert client.post(path, {**data, "delivery_id": uuid4()}).status_code == 404
    assert not submission.samples.exists()
    submission.delete()
    assert client.post(path, data).status_code == 404


def test_invalid_delivery_identifier_does_not_save_or_enable_retry(client, lab):
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Grab-1")
    sample.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    for value in ("", "unrecognized"):
        response = client.post(path, _collection_entries(submission, delivery_id=value))
        assert "delivery_id" in response.context["form"].errors
    sample.refresh_from_db()
    assert sample.collected_at is None
    assert not FieldCollectionDelivery.objects.exists()


def test_collection_requires_csrf(lab):
    draft = _submission(lab["a"], "SUB-001", "COC-001")
    planned = _sample(draft, "Grab-1")
    planned.tests.add(lab["tests"]["lead"])
    client = Client(enforce_csrf_checks=True)
    client.force_login(lab["a"]["user"])
    device_path = reverse("field:device")
    client.get(device_path)
    token = client.cookies["csrftoken"].value
    response = client.post(device_path, {"name": "Field tablet", "csrfmiddlewaretoken": token})
    assert response.status_code == 302

    path = _collection_form_path(planned)
    assert client.get(path).status_code == 200
    assert client.post(path, _collection_entries(draft)).status_code == 403
    planned.refresh_from_db()
    assert planned.collected_at is None
