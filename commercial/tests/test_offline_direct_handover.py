import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from commercial import direct_handover, dispatch_photos, field_devices, submissions
from commercial.field_collection_access import (
    LOGIN_COOKIE,
    SCOPE_HEADER,
    STATE_HEADER,
    collection_scope,
)
from commercial.models import DispatchPhoto, FieldDevice
from core.models import AuditEvent
from receipt import services as receipt_services
from receipt.models import CustodyEvent, Sample

from .conftest import PASSWORD, make_user
from .test_concurrency import race
from .test_direct_handover import accept, handover, receive
from .test_dispatch_photos import photo_events, picture, upload
from .test_field_device_views import _register_browser
from .test_field_dispatch import deliver as deliver_dispatch
from .test_field_dispatch import receive_direct
from .test_receipt_bottle_code_views import _receive_url
from .test_submissions import accepted, add_sample, draft, receipt_data

pytestmark = pytest.mark.django_db


@pytest.fixture
def clock(monkeypatch, settings):
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 1
    now = datetime(2026, 10, 1, 12, 0, 0, 456789, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)

    def advance(**duration):
        nonlocal now
        now += timedelta(**duration)
        return now

    return advance


def urls(shipment, sample, version=1):
    args = [shipment.pk, version, sample.pk]
    return reverse("field:direct-handover", args=args), reverse(
        "field:deliver-direct-handover", args=args
    )


def browser_time(instant):
    return instant.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def saved_handover(shipment, sample, **overrides):
    snapshot = shipment.snapshots.get(outcome="accepted")
    declared = next(row for row in snapshot.data["samples"] if row["id"] == sample.pk)
    return {
        "delivery_id": str(uuid4()),
        "handed_over_at": browser_time(timezone.now()),
        "offset_minutes": 345,
        "bottle_codes": [
            code for group in declared["containers"] for code in group["bottle_codes"]
        ],
        "condition": "Caps secure",
        "seal_numbers": "007\n008",
        **overrides,
    }


def capture_headers(client, entry, device):
    headers = {SCOPE_HEADER: collection_scope(device)}
    page = client.get(entry, headers=headers)
    assert page.status_code == 200 and "no-store" in page["Cache-Control"]
    assert page.context["field_scope"] == headers[SCOPE_HEADER]
    assert page.context["field_offline_until"] > page.context["field_server_now"]
    assert page.context["field_direct_handover_login"]
    headers[direct_handover.CAPTURE_WINDOW_HEADER] = page.context["field_direct_handover_window"]
    return headers


def send(client, delivery, payload, headers):
    return client.post(delivery, payload, content_type="application/json", headers=headers)


def check_saved_print(client, entry, delivery_id, headers):
    return client.head(
        entry, {"delivery_id": delivery_id}, headers={SCOPE_HEADER: headers[SCOPE_HEADER]}
    )


def send_with_photo(client, delivery, payload, headers, content, *, kind="seal", sha256=None):
    photo = {"kind": kind, "sha256": sha256 or hashlib.sha256(content).hexdigest()}
    return client.post(
        delivery,
        {
            "handover": json.dumps({**payload, "photo": photo}),
            "uploaded": SimpleUploadedFile("evidence.png", content),
        },
        headers=headers,
    )


def test_delayed_delivery_retains_device_observation_and_confirms_retry_after_receipt(
    client, lab, clock
):
    shipment = accepted(lab)
    sample = shipment.samples.get()
    entry, delivery = urls(shipment, sample)
    sampler = lab["a"]["user"]
    sampler.first_name = "".join(chr(0x1F300 + index) for index in range(79))
    sampler.last_name = "".join(chr(0x1F400 + index) for index in range(80))
    sampler.save(update_fields=["first_name", "last_name"])
    sampler_name = sampler.get_full_name()
    device_name = "".join(chr(0x1F500 + index) for index in range(80))
    auth = {"login": sampler.username, "password": PASSWORD}
    login_url = reverse("account_login")
    assert client.post(login_url, auth).status_code == 302
    device_url = reverse("field:device")
    client.get(device_url)
    assert client.post(device_url, {"name": device_name}).status_code == 302
    device = client.get(device_url).context["device"]
    headers = capture_headers(client, entry, device)
    old_login = client.cookies[LOGIN_COOKIE].value
    page = client.get(entry)
    assert page.context["field_direct_handover_login"] == old_login
    assert page.context["sampler_name"] == sampler_name
    captured = clock(minutes=2, seconds=37)
    payload = saved_handover(shipment, sample)
    assert client.head(entry, headers=headers).status_code == 204

    scope_only = {SCOPE_HEADER: headers[SCOPE_HEADER]}
    audit_count = AuditEvent.objects.count()
    recorded_at = clock(days=2)
    assert client.head(entry, headers=headers)[STATE_HEADER] == "offline-window-expired"
    pending = check_saved_print(client, entry, payload["delivery_id"], scope_only)
    assert pending.status_code == 204 and pending[STATE_HEADER] == "unconfirmed"
    assert not pending.content and "no-store" in pending["Cache-Control"]
    assert check_saved_print(client, entry, "invalid", scope_only).status_code == 400
    assert AuditEvent.objects.count() == audit_count
    expired = client.get(entry)
    assert expired.context["field_direct_handover_login"] == old_login
    assert "field_direct_handover_window" not in expired.context
    assert not expired.context["form"].is_bound
    assert client.post(reverse("account_logout")).status_code == 302
    sampler.first_name, sampler.last_name = "Renamed", "Sampler"
    sampler.save(update_fields=["first_name", "last_name"])
    FieldDevice.objects.filter(pk=device.pk).update(name="Renamed tablet")
    assert client.post(login_url, auth).status_code == 302
    assert client.cookies[LOGIN_COOKIE].value != old_login
    assert send(client, delivery, payload, headers).json() == {
        "delivery_id": payload["delivery_id"]
    }
    sender = direct_handover.handover_history(shipment)[0]
    assert sender.occurred_at == recorded_at
    assert sender.actor_id == sampler.pk
    assert sender.after["sampler_name"] == sampler_name
    assert sender.after["field_device_id"] == device.pk
    assert sender.after["field_device_name"] == device_name
    assert sender.after["snapshot_id"] == str(shipment.snapshots.get().pk)
    assert sender.after["submission_sample"] == sample.pk
    assert {key: sender.after[key] for key in payload} == payload
    assert not Sample.objects.exists() and not CustodyEvent.objects.exists()

    receipt_minute = captured.replace(second=0, microsecond=0)
    with pytest.raises(ValidationError, match="Receipt cannot be earlier"):
        receive(
            lab,
            shipment,
            sender,
            received_at=receipt_minute - timedelta(minutes=1),
            collected_at=sample.collected_at,
        )
    received = receive(
        lab, shipment, sender, received_at=receipt_minute, collected_at=sample.collected_at
    )
    assert received.received_at == receipt_minute < sender.occurred_at
    assert direct_handover.handover_history(shipment)[0].confirmation["handover_id"] == str(
        sender.pk
    )
    assert client.head(entry, headers=headers).status_code == 409

    audit_count = AuditEvent.objects.count()
    checked = check_saved_print(client, entry, payload["delivery_id"], scope_only)
    assert checked.status_code == 204 and checked[STATE_HEADER] == "recorded"
    assert AuditEvent.objects.count() == audit_count
    assert send(client, delivery, payload, scope_only).json() == {
        "delivery_id": payload["delivery_id"]
    }
    for conflicting in (
        {"delivery_id": str(uuid4())},
        {"bottle_codes": payload["bottle_codes"][:1]},
        {"condition": "Leaking"},
        {"seal_numbers": "009"},
        {"offset_minutes": 346},
        {"handed_over_at": browser_time(captured + timedelta(milliseconds=1))},
    ):
        assert send(client, delivery, {**payload, **conflicting}, headers).status_code == 409
    assert direct_handover.handover_history(shipment) == [sender]
    assert CustodyEvent.objects.count() == 1


def test_capture_and_delivery_require_client_ownership_current_registration_and_csrf(client, lab):
    shipment = accepted(lab)
    sample = shipment.samples.get()
    entry, delivery = urls(shipment, sample)
    payload = saved_handover(shipment, sample)
    assert client.get(delivery).status_code == 405
    assert send(client, delivery, payload, {})[STATE_HEADER] == "sign-in-required"
    assert client.head(entry, headers={SCOPE_HEADER: "old"}).status_code == 401
    print_headers = {SCOPE_HEADER: "old"}
    denied = check_saved_print(client, entry, payload["delivery_id"], print_headers)
    assert denied.status_code == 401 and denied[STATE_HEADER] == "sign-in-required"
    client.force_login(lab["custodian"])
    assert send(client, delivery, payload, {}).status_code == 403
    assert (
        check_saved_print(client, entry, payload["delivery_id"], print_headers).status_code == 403
    )
    client.force_login(lab["a"]["user"])
    assert send(client, delivery, payload, {})[STATE_HEADER] == "registration-required"
    denied = check_saved_print(client, entry, payload["delivery_id"], print_headers)
    assert denied.status_code == 403 and denied[STATE_HEADER] == "registration-required"

    device = _register_browser(client, lab["a"]["user"])
    payload = saved_handover(shipment, sample)
    headers = capture_headers(client, entry, device)
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.cookies.update(client.cookies)
    assert send(csrf_client, delivery, payload, headers).status_code == 403
    csrf = client.cookies["csrftoken"].value
    assert send(csrf_client, delivery, payload, {**headers, "X-CSRFToken": csrf}).status_code == 200

    other = _register_browser(client, lab["b"]["user"])
    assert send(client, delivery, payload, headers)[STATE_HEADER] == "scope-mismatch"
    other_headers = {**headers, SCOPE_HEADER: collection_scope(other)}
    assert send(client, delivery, payload, other_headers).status_code == 404
    assert client.head(entry, headers=other_headers).status_code == 404
    assert (
        check_saved_print(client, entry, payload["delivery_id"], other_headers).status_code == 404
    )
    client.force_login(lab["a"]["user"])
    field_devices.revoke_device(actor=lab["admin"], pk=device.pk, reason="Test retirement")
    assert send(client, delivery, payload, headers)[STATE_HEADER] == "registration-revoked"
    assert client.head(entry, headers=headers)[STATE_HEADER] == "registration-revoked"
    denied = check_saved_print(client, entry, payload["delivery_id"], headers)
    assert denied.status_code == 403 and denied[STATE_HEADER] == "registration-revoked"
    assert len(direct_handover.handover_history(shipment)) == 1


def test_capture_window_and_retry_bind_to_exact_sample_version_actor_and_device(client, lab, clock):
    shipment = draft(lab)
    sample = add_sample(lab, shipment)
    sibling = add_sample(lab, shipment, client_sample_id="SIBLING")
    shipment = accept(lab, shipment)
    entry, delivery = urls(shipment, sample)
    sibling_entry, sibling_delivery = urls(shipment, sibling)
    device = _register_browser(client, lab["a"]["user"])
    headers = capture_headers(client, entry, device)
    payload = saved_handover(shipment, sample)
    sibling_payload = saved_handover(shipment, sibling, delivery_id=payload["delivery_id"])
    wrong_sample = send(client, sibling_delivery, sibling_payload, headers)
    assert (
        wrong_sample.status_code == 409
        and "matching offline capture window" in wrong_sample.json()["error"]
    )
    assert send(client, delivery, payload, {SCOPE_HEADER: headers[SCOPE_HEADER]}).status_code == 409
    token = headers[direct_handover.CAPTURE_WINDOW_HEADER]
    invalid = {**headers, direct_handover.CAPTURE_WINDOW_HEADER: f"{token}changed"}
    assert send(client, delivery, payload, invalid).status_code == 409

    other_registrations = []
    for actor in (lab["a"]["user"], make_user("second_direct_sampler", client=lab["a"]["client"])):
        another = Client()
        another_device = _register_browser(another, actor)
        copied = {**headers, SCOPE_HEADER: collection_scope(another_device)}
        assert send(another, delivery, payload, copied).status_code == 409
        other_registrations.append((another, copied))

    assert send(client, delivery, payload, headers).status_code == 200
    for another, copied in other_registrations:
        denied = check_saved_print(another, entry, payload["delivery_id"], headers)
        assert denied.status_code == 403 and denied[STATE_HEADER] == "scope-mismatch"
        checked = check_saved_print(another, entry, payload["delivery_id"], copied)
        assert checked.status_code == 204 and checked[STATE_HEADER] == "unconfirmed"

    sibling_headers = capture_headers(client, sibling_entry, device)
    assert send(client, sibling_delivery, sibling_payload, sibling_headers).status_code == 409
    checked = check_saved_print(client, sibling_entry, payload["delivery_id"], headers)
    assert checked.status_code == 204 and checked[STATE_HEADER] == "unconfirmed"
    wrong_version, wrong_version_delivery = urls(shipment, sample, version=2)
    assert (
        check_saved_print(client, wrong_version, payload["delivery_id"], headers).status_code == 404
    )
    assert send(client, wrong_version_delivery, payload, headers).status_code == 409
    other_shipment = accepted(lab)
    other_sample = other_shipment.samples.get()
    other_entry, other_shipment_delivery = urls(other_shipment, other_sample)
    checked = check_saved_print(client, other_entry, payload["delivery_id"], headers)
    assert checked.status_code == 204 and checked[STATE_HEADER] == "unconfirmed"
    foreign_sample, _ = urls(shipment, other_sample)
    assert (
        check_saved_print(client, foreign_sample, payload["delivery_id"], headers).status_code
        == 404
    )
    assert send(client, other_shipment_delivery, payload, headers).status_code == 409
    assert len(direct_handover.handover_history(shipment)) == 1


def test_first_delivery_rejects_impossible_chronology_and_accepts_same_millisecond_boundary(
    client, lab, clock
):
    device = _register_browser(client, lab["a"]["user"])
    signed_in = timezone.now()
    clock(minutes=1)
    shipment = draft(lab)
    sample = add_sample(lab, shipment, collected_at=timezone.now())
    accepted_at = clock(minutes=1)
    shipment = accept(lab, shipment)
    entry, delivery = urls(shipment, sample)
    headers = capture_headers(client, entry, device)
    for instant, error in (
        (signed_in - timedelta(milliseconds=1), "outside the original offline capture window"),
        (signed_in + timedelta(seconds=20), "earlier than collection or shipment acceptance"),
        (accepted_at - timedelta(milliseconds=1), "earlier than collection or shipment acceptance"),
        (accepted_at + timedelta(minutes=1), "later than the laboratory"),
        (signed_in + timedelta(days=1), "outside the original offline capture window"),
    ):
        payload = saved_handover(shipment, sample, handed_over_at=browser_time(instant))
        denied = send(client, delivery, payload, headers)
        assert denied.status_code == 409 and error in denied.json()["error"]
    assert not direct_handover.handover_history(shipment)
    assert send(client, delivery, saved_handover(shipment, sample), headers).status_code == 200


@pytest.mark.parametrize("change", ("carrier", "direct", "receipt", "independent", "cancel"))
def test_first_delivery_rechecks_eligibility_under_shipment_and_order_locks(
    client, lab, clock, change
):
    shipment = accepted(lab)
    sample = shipment.samples.get()
    entry, delivery = urls(shipment, sample)
    sampler = lab["a"]["user"]
    device = _register_browser(client, sampler)
    headers = capture_headers(client, entry, device)
    payload = saved_handover(shipment, sample)
    if change == "carrier":
        # Identical identifiers on different types of handover are independent.
        deliver_dispatch(
            shipment,
            sampler,
            device,
            payload["delivery_id"],
            bottle_codes=payload["bottle_codes"][:1],
        )
    elif change == "direct":
        handover(shipment, sampler, device)
    elif change == "receipt":
        submissions.receive_expected_sample(
            actor=lab["custodian"],
            submission_sample_id=sample.pk,
            expected_revision=shipment.order.revision,
            **receipt_data(lab),
        )
    elif change == "independent":
        receive_direct(lab, shipment, sample.client_sample_id)
    else:
        receipt_services.cancel_order(
            actor=lab["pm"],
            order_id=shipment.order_id,
            expected_revision=shipment.order.revision,
            reason="Cancelled pickup",
            via_submission=True,
        )
    assert client.head(entry, headers=headers).status_code == 409
    audit_count = AuditEvent.objects.count()
    checked = check_saved_print(client, entry, payload["delivery_id"], headers)
    assert checked.status_code == 204 and checked[STATE_HEADER] == "unconfirmed"
    assert AuditEvent.objects.count() == audit_count
    assert send(client, delivery, payload, headers).status_code == 409
    assert len(direct_handover.handover_history(shipment)) == int(change == "direct")


def test_delivery_refuses_invalid_fields_incomplete_codes_and_ambiguous_json(client, lab, clock):
    shipment = accepted(lab)
    sample = shipment.samples.get()
    entry, delivery = urls(shipment, sample)
    device = _register_browser(client, lab["a"]["user"])
    headers = capture_headers(client, entry, device)
    payload = saved_handover(shipment, sample)
    codes = payload["bottle_codes"]
    for changes, expected_status, error in (
        ({"bottle_codes": codes[:1]}, 409, "every planned bottle code"),
        ({"bottle_codes": [codes[0], codes[0]]}, 400, "only once"),
        ({"bottle_codes": [code.lower() for code in codes]}, 409, "every planned bottle code"),
        ({"handed_over_at": "2026-12-09T12:00Z"}, 400, "milliseconds"),
        ({"offset_minutes": True}, 400, "UTC offset"),
        ({"delivery_id": "invalid"}, 400, "delivery identifier"),
        ({"condition": " "}, 400, "bottle condition"),
        ({"seal_numbers": "\ud801"}, 400, "observed seal"),
    ):
        response = send(client, delivery, {**payload, **changes}, headers)
        assert response.status_code == expected_status and error in response.json()["error"]
    for invalid in (b'{"delivery_id":0,"delivery_id":1}', b"[" * 2000, b" " * 16385):
        assert send(client, delivery, invalid, headers).status_code == 400
    assert send(client, delivery, {**payload, "photo": None}, headers).status_code == 400
    assert not direct_handover.handover_history(shipment)


def test_photo_delivery_keeps_the_original_with_the_pending_handover_and_reconciles_after_receipt(
    client, lab, clock
):
    shipment = accepted(lab)
    sample = shipment.samples.get()
    entry, delivery = urls(shipment, sample)
    device = _register_browser(client, lab["a"]["user"])
    headers = capture_headers(client, entry, device)
    payload = saved_handover(shipment, sample)
    content = picture(size=(100, 100), compress_level=0)  # Larger than the 16 KiB text limit.
    checksum = hashlib.sha256(content).hexdigest()
    photo = {"kind": "seal", "sha256": checksum}
    confirmation = {"delivery_id": payload["delivery_id"], "photo": photo}

    clock(hours=1)
    result = send_with_photo(client, delivery, payload, headers, content, sha256=checksum.upper())
    assert result.status_code == 200 and result.json() == confirmation
    (sender,) = direct_handover.handover_history(shipment)
    assert sender.after["photo"] == photo and sender.after["submission_sample"] == sample.pk
    assert sender.after["handed_over_at"] == payload["handed_over_at"]
    assert sender.confirmation is None
    assert not Sample.objects.exists() and not CustodyEvent.objects.exists()
    original = DispatchPhoto.objects.with_content().get(dispatch=sender, device=device)
    assert bytes(original.content) == content and original.content_type == "image/png"
    audit = photo_events().get()
    assert audit.actor_id == sender.actor_id and audit.after["photo_id"] == str(original.pk)

    intake = Client()
    intake.force_login(lab["custodian"])
    detail = intake.get(_receive_url(shipment, sample))
    download = reverse(
        "commercial:dispatch-photo-download", args=[shipment.pk, sender.pk, original.pk]
    )
    assert download.encode() in detail.content
    assert not detail.context["form"]["direct_handover_id"].value()
    assert intake.get(download).content == content

    receive(lab, shipment, sender, collected_at=sample.collected_at)
    retry_headers = {SCOPE_HEADER: headers[SCOPE_HEADER]}
    assert send_with_photo(client, delivery, payload, retry_headers, content).json() == confirmation
    assert send(client, delivery, payload, headers).status_code == 409
    assert (
        send_with_photo(client, delivery, payload, headers, content, kind="label").status_code
        == 409
    )
    assert send_with_photo(client, delivery, payload, headers, picture("red")).status_code == 409
    assert (
        send_with_photo(
            client, delivery, payload, headers, picture("red"), sha256=checksum
        ).status_code
        == 400
    )

    field_devices.revoke_device(actor=lab["admin"], pk=device.pk, reason="Retired")
    denied = send_with_photo(client, delivery, payload, headers, content)
    assert denied.status_code == 403 and denied[STATE_HEADER] == "registration-revoked"
    assert direct_handover.handover_history(shipment) == [sender]
    assert list(DispatchPhoto.objects.all()) == [original] and list(photo_events()) == [audit]
    assert CustodyEvent.objects.count() == 1


def test_invalid_photo_or_failed_photo_audit_rolls_back_and_a_later_attachment_stays_separate(
    client, lab, monkeypatch
):
    shipment = accepted(lab)
    sample = shipment.samples.get()
    entry, delivery = urls(shipment, sample)
    sampler = lab["a"]["user"]
    device = _register_browser(client, sampler)
    headers = capture_headers(client, entry, device)
    payload = saved_handover(shipment, sample)
    content = picture()

    for supplied, metadata, error in (
        (b"Unreadable", {}, "still JPEG or PNG"),
        (content, {"sha256": "0" * 64}, "does not match"),
        (content, {"kind": "sample"}, "photo kind"),
    ):
        denied = send_with_photo(client, delivery, payload, headers, supplied, **metadata)
        assert denied.status_code == 400 and error in denied.json()["error"]
        assert not direct_handover.handover_history(shipment)
        assert not DispatchPhoto.objects.exists() and not photo_events().exists()

    def failed_audit(**event):
        raise RuntimeError("Photo audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(dispatch_photos, "record_event", failed_audit)
        with pytest.raises(RuntimeError, match="Photo audit unavailable"):
            send_with_photo(client, delivery, payload, headers, content)
    assert not direct_handover.handover_history(shipment)
    assert not DispatchPhoto.objects.exists() and not photo_events().exists()

    original_ack = {"delivery_id": payload["delivery_id"]}
    assert send(client, delivery, payload, headers).json() == original_ack
    (sender,) = direct_handover.handover_history(shipment)
    photo, _ = upload((shipment, sampler, device, sender), content, kind="seal")
    assert send_with_photo(client, delivery, payload, headers, content).status_code == 409
    assert send(client, delivery, payload, headers).json() == original_ack
    assert list(DispatchPhoto.objects.all()) == [photo] and photo_events().count() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("include_photo", [False, True])
def test_concurrent_delivery_retries_create_one_observation(client, lab, clock, include_photo):
    shipment = accepted(lab)
    sample = shipment.samples.get()
    sampler = lab["a"]["user"]
    device = _register_browser(client, sampler)
    entry, _ = urls(shipment, sample)
    headers = capture_headers(client, entry, device)
    payload = saved_handover(shipment, sample)

    content = picture()
    if include_photo:
        payload["photo"] = {"kind": "seal", "sha256": hashlib.sha256(content).hexdigest()}

    def deliver():
        return direct_handover.deliver_handover(
            actor=sampler,
            browser_id=device.browser_id,
            scope=headers[SCOPE_HEADER],
            capture_window=headers[direct_handover.CAPTURE_WINDOW_HEADER],
            submission_id=shipment.pk,
            snapshot_number=1,
            sample_id=sample.pk,
            uploaded=SimpleUploadedFile("seal.png", content) if include_photo else None,
            **payload,
        )

    first, retry = race(deliver, deliver)
    assert first == retry
    assert direct_handover.handover_history(shipment) == [first]
    assert DispatchPhoto.objects.count() == photo_events().count() == int(include_photo)
