import hashlib
import json
from uuid import uuid4

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django.utils.timezone import now

from commercial import dispatch_photos, field_devices, field_dispatch, submissions
from commercial.field_collection_access import (
    GRANT_COOKIE,
    LOGIN_COOKIE,
    SCOPE_HEADER,
    STATE_HEADER,
    collection_scope,
)
from commercial.models import DispatchPhoto, SubmissionContainer, SubmissionSample
from core.security_headers import DEFAULT_PERMISSIONS_POLICY
from receipt.models import CustodyEvent, Sample

from .conftest import PASSWORD, sample_data
from .test_dispatch_photos import photo_events, picture
from .test_field_device_views import _register_browser
from .test_field_dispatch import receive
from .test_submissions import accepted, add_sample, draft, submit

pytestmark = pytest.mark.django_db


def accept(lab, shipment):
    submit(lab, shipment)
    return submissions.accept_submission(
        actor=lab["custodian"], submission_id=shipment.pk, snapshot_number=1
    )


def dispatch_urls(shipment):
    return (
        reverse("field:carrier-dispatch", args=[shipment.pk, 1]),
        reverse("client_commercial:submission-detail", args=[shipment.pk]),
        reverse("commercial:submission-detail", args=[shipment.pk]),
    )


def observed(codes):
    return {
        "bottle_codes": codes,
        "carrier": "Example courier",
        "tracking": "000TEST-7",
        "condition": "Caps secure",
        "seal_numbers": "007\n008",
    }


def saved_handover(codes, **changes):
    return {
        **observed(codes),
        "delivery_id": str(uuid4()),
        "handed_over_at": "2026-01-02T03:04:05.678Z",
        "offset_minutes": 345,
        **changes,
    }


def delivery_url(shipment, snapshot_number=1):
    return reverse("field:deliver-carrier-dispatch", args=[shipment.pk, snapshot_number])


def post_delivery(client, shipment, device, payload, *, snapshot_number=1):
    return client.post(
        delivery_url(shipment, snapshot_number),
        payload,
        content_type="application/json",
        headers={SCOPE_HEADER: collection_scope(device)},
    )


def test_dispatch_view_requires_client_ownership_accepted_version_and_registration(client, lab):
    shipment = draft(lab)
    add_sample(lab, shipment)
    entry, detail, _ = dispatch_urls(shipment)
    device_url = reverse("field:device")

    assert client.get(entry).status_code == 302
    client.force_login(lab["a"]["user"])
    assert client.get(entry).status_code == 404
    accept(lab, shipment)
    unregistered = client.get(entry)
    assert unregistered["Location"] == device_url
    assert unregistered["Permissions-Policy"] == DEFAULT_PERMISSIONS_POLICY
    assert client.post(entry)["Location"] == device_url
    _register_browser(client, lab["b"]["user"])
    assert client.get(entry).status_code == client.post(entry).status_code == 404
    assert client.get(detail).status_code == 404
    client.force_login(lab["custodian"])
    assert client.get(entry).status_code == client.post(entry).status_code == 403

    device = _register_browser(client, lab["a"]["user"])
    assert client.get(reverse("field:carrier-dispatch", args=[shipment.pk, 2])).status_code == 404
    field_devices.revoke_device(actor=lab["admin"], pk=device.pk, reason="Test retirement")
    assert client.get(entry)["Location"] == client.post(entry)["Location"] == device_url
    assert not field_dispatch.dispatch_events(shipment).exists()


def test_scoped_dispatch_preparation_requires_owned_version_and_active_registration(
    client, lab, settings
):
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 7
    shipment = accepted(lab)
    entry, _, _ = dispatch_urls(shipment)
    codes = shipment.snapshots.get().data["samples"][0]["containers"][0]["bottle_codes"]
    device = _register_browser(client, lab["a"]["user"])
    headers = {SCOPE_HEADER: collection_scope(device), "X-VR-Form": "1"}

    prepared = client.get(entry, headers=headers)
    assert prepared.status_code == 200 and "no-store" in prepared["Cache-Control"]
    assert not prepared.context["form"].is_bound
    assert prepared.context["field_scope"] == headers[SCOPE_HEADER]
    assert set(dict(prepared.context["form"].fields["bottle_codes"].choices)) == set(codes)

    other = _register_browser(client, lab["b"]["user"])
    mismatch = client.get(entry, headers=headers)
    assert mismatch.status_code == 403 and mismatch[STATE_HEADER] == "scope-mismatch"
    assert client.get(entry, headers={SCOPE_HEADER: collection_scope(other)}).status_code == 404
    assert Client().get(entry, headers=headers)[STATE_HEADER] == "sign-in-required"

    client.force_login(lab["custodian"])
    assert client.get(entry, headers=headers).status_code == 403
    client.force_login(lab["a"]["user"])
    field_devices.revoke_device(actor=lab["admin"], pk=device.pk, reason="Test retirement")
    revoked = client.head(entry, headers=headers)
    assert revoked.status_code == 403 and revoked[STATE_HEADER] == "registration-revoked"


def test_saved_handover_print_check_tracks_only_the_original_delivery(client, lab, settings):
    shipment = accepted(lab)
    snapshot = shipment.snapshots.get()
    device = _register_browser(client, lab["a"]["user"])
    scope = {SCOPE_HEADER: collection_scope(device)}
    code = snapshot.data["samples"][0]["containers"][0]["bottle_codes"][0]
    handover = saved_handover([code])
    path = reverse(
        "field:carrier-dispatch",
        args=[shipment.pk, snapshot.number],
        query={"delivery_id": handover["delivery_id"]},
    )

    assert client.head(path, headers=scope)[STATE_HEADER] == "unconfirmed"
    assert not field_dispatch.dispatch_events(shipment).exists()
    assert post_delivery(client, shipment, device, handover).status_code == 200
    # Keep the answer meaningful after receipt or expiration of the capture period.
    receive(lab, shipment, shipment.samples.get().pk)
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 0
    checked = client.head(path, headers=scope)
    assert checked.status_code == 204 and checked[STATE_HEADER] == "recorded"
    assert not checked.content and "no-store" in checked["Cache-Control"]
    pending = reverse(
        "field:carrier-dispatch",
        args=[shipment.pk, snapshot.number],
        query={"delivery_id": uuid4()},
    )
    assert client.head(pending, headers=scope)[STATE_HEADER] == "unconfirmed"
    assert field_dispatch.dispatch_events(shipment).count() == 1
    assert (
        client.head(path.replace(handover["delivery_id"], "invalid"), headers=scope).status_code
        == 400
    )

    other_browser = Client()
    other_device = _register_browser(other_browser, lab["a"]["user"])
    assert other_browser.head(path, headers=scope)[STATE_HEADER] == "scope-mismatch"
    own_scope = {SCOPE_HEADER: collection_scope(other_device)}
    assert other_browser.head(path, headers=own_scope)[STATE_HEADER] == "unconfirmed"
    other_client = _register_browser(other_browser, lab["b"]["user"])
    assert (
        other_browser.head(path, headers={SCOPE_HEADER: collection_scope(other_client)}).status_code
        == 404
    )
    assert Client().head(path, headers=scope).status_code == 401
    field_devices.revoke_device(actor=lab["admin"], pk=device.pk, reason="Test retirement")
    assert client.head(path, headers=scope)[STATE_HEADER] == "registration-revoked"


def test_scoped_dispatch_recheck_retires_expired_or_unavailable_work(client, lab, settings):
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 7
    shipment = accepted(lab)
    entry, _, _ = dispatch_urls(shipment)
    device_path = reverse("field:device")
    login = client.post(
        reverse("account_login"), {"login": lab["a"]["user"].username, "password": PASSWORD}
    )
    assert login.status_code == 302
    client.get(device_path)
    assert client.post(device_path, {"name": "Recovery tablet"}).status_code == 302
    device = client.get(device_path).context["device"]
    headers = {SCOPE_HEADER: collection_scope(device)}
    available = client.head(entry, headers=headers)
    assert available.status_code == 204 and not available.content
    assert "no-store" in available["Cache-Control"]
    grant = client.cookies[GRANT_COOKIE].value
    marker = client.cookies[LOGIN_COOKIE].value
    assert grant.startswith(marker + "." + headers[SCOPE_HEADER] + ".")

    settings.FIELD_OFFLINE_CAPTURE_DAYS = 0
    for check in (client.get, client.head):
        client.cookies[GRANT_COOKIE] = grant
        response = check(entry, headers=headers)
        assert response.status_code == 409 and response[STATE_HEADER] == "offline-window-expired"
        expired = response.cookies[GRANT_COOKIE]
        assert expired.value == "" and expired["max-age"] == 0
        assert expired["path"] == device_path
        assert LOGIN_COOKIE not in response.cookies and client.cookies[LOGIN_COOKIE].value == marker
    assert client.get(entry).status_code == 200

    # Delivery still uses the same active registration and the original saved identifier.
    first = shipment.snapshots.get().data["samples"][0]["containers"][0]["bottle_codes"][0]
    handover = saved_handover([first])
    sent = post_delivery(client, shipment, device, handover)
    assert sent.status_code == 200 and sent.json() == {"delivery_id": handover["delivery_id"]}
    assert not sent.cookies[GRANT_COOKIE].value and LOGIN_COOKIE not in sent.cookies

    settings.FIELD_OFFLINE_CAPTURE_DAYS = 7
    reopened = client.head(entry, headers=headers)
    assert reopened.status_code == 204 and reopened.cookies[GRANT_COOKIE].value == grant
    receive(lab, shipment, shipment.samples.get().pk)
    assert client.get(entry, headers=headers).status_code == 409
    assert client.head(entry, headers=headers).status_code == 409
    assert field_dispatch.dispatch_events(shipment).count() == 1


def test_dispatch_form_shows_unavailable_bottles_and_keeps_handover_details(client, lab):
    shipment = draft(lab)
    sample = add_sample(lab, shipment)
    accept(lab, shipment)
    first, second = [f"PLN-{shipment.pk}-{sample.pk}-{n}" for n in ["01", "02"]]
    entry, detail, staff = dispatch_urls(shipment)
    _register_browser(client, lab["a"]["user"])
    submission_page = client.get(detail)
    assert f'href="{entry}"'.encode() in submission_page.content
    assert submission_page["Permissions-Policy"] == DEFAULT_PERMISSIONS_POLICY
    ready = client.get(entry)
    assert ready.status_code == 200 and "no-store" in ready["Cache-Control"]
    assert (
        ready["Permissions-Policy"]
        == "camera=(self), microphone=(), geolocation=(), payment=(), usb=()"
    )
    options = dict(ready.context["form"].fields["bottle_codes"].choices)
    assert set(options) == {first, second} and sample.client_sample_id in options[first]

    # Another tab dispatched the bottles after the sampler opened this form.
    assert client.post(entry, observed([first, second]))["Location"] == detail
    refused = client.post(entry, observed([first, second]))
    assert refused.status_code == 200
    assert refused["Permissions-Policy"] == DEFAULT_PERMISSIONS_POLICY
    form = refused.context["form"]
    assert not form.has_choices and first in form.errors["bottle_codes"][0]
    assert form["condition"].value() == "Caps secure" and b"Caps secure" in refused.content
    assert b"Record carrier dispatch</button>" not in refused.content
    assert field_dispatch.dispatch_events(shipment).count() == 1
    empty = client.get(entry)
    assert empty["Permissions-Policy"] == DEFAULT_PERMISSIONS_POLICY
    assert b"No bottles available for dispatch" in empty.content
    client_detail = client.get(detail).content
    assert f'href="{entry}"'.encode() not in client_detail
    assert b"000TEST-7" in client_detail and b"007\n008" in client_detail
    client.force_login(lab["custodian"])
    assert b"000TEST-7" in client.get(staff).content
    client.force_login(lab["analyst"])
    assert client.get(staff).status_code == 403


@pytest.mark.parametrize("offline", [False, True])
def test_large_accepted_version_lists_and_accepts_all_available_bottles(client, lab, offline):
    shipment = draft(lab)
    samples = SubmissionSample.objects.bulk_create(
        [
            SubmissionSample(
                submission=shipment, position=n, **sample_data(lab, client_sample_id=f"SYN-{n}")
            )
            for n in range(1, 52)
        ]
    )
    SubmissionContainer.objects.bulk_create(
        [
            SubmissionContainer(sample=sample, quantity=20, description="HDPE", preservation="Cold")
            for sample in samples
        ]
    )
    through = SubmissionSample.tests.through
    through.objects.bulk_create(
        [
            through(submissionsample_id=sample.pk, testdefinition_id=lab["tests"]["lead"].pk)
            for sample in samples
        ]
    )
    accept(lab, shipment)
    entry, detail, staff = dispatch_urls(shipment)
    device = _register_browser(client, lab["a"]["user"])
    page = client.get(entry)
    codes = [f"PLN-{shipment.pk}-{sample.pk}-{n:02d}" for sample in samples for n in range(1, 21)]
    assert len(codes) == 1020
    assert b"<summary>Available bottles</summary>" in page.content
    assert b"SYN-51" in page.content and codes[-1].encode() in page.content
    assert page.context["form"]["bottle_codes"].widget_type == "textarea"
    limit = page.context["form"].fields["bottle_codes"].max_length
    oversized = client.post(entry, observed("X" * (limit + 1)))
    assert oversized.context["form"].errors["bottle_codes"]
    too_many = client.post(entry, observed("X\n" * (len(codes) + 1)))
    assert "only once" in too_many.context["form"].errors["bottle_codes"][0]
    assert not field_dispatch.dispatch_events(shipment).exists()
    if offline:
        payload = saved_handover(codes)
        response = post_delivery(client, shipment, device, payload)
        assert response.status_code == 200 and response.json() == {
            "delivery_id": payload["delivery_id"]
        }
    else:
        assert client.post(entry, observed("\r\n".join(codes) + "\r\n"))["Location"] == detail
    assert field_dispatch.dispatch_events(shipment).get().after["bottle_codes"] == codes
    client_history = client.get(detail)
    client.force_login(lab["custodian"])
    for view in (client_history, client.get(staff)):
        assert b"<summary>Show 1020 bottle codes</summary>" in view.content
        assert all(f">{code}</span>".encode() in view.content for code in codes)


def test_delivery_preserves_handover_and_confirms_only_equivalent_retry_after_receipt(
    client, lab, settings
):
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 7
    shipment = accepted(lab)
    snapshot = shipment.snapshots.get()
    sample = shipment.samples.get()
    device = _register_browser(client, lab["a"]["user"])
    page = client.get(dispatch_urls(shipment)[0])
    assert page.context["field_scope"] == collection_scope(device)
    assert page.context["field_offline_until"] > page.context["field_server_now"]
    assert page.context["field_dispatch_max_bytes"] == 1024 * 1024
    codes = snapshot.data["samples"][0]["containers"][0]["bottle_codes"]
    payload = saved_handover(codes[::-1], tracking=" 000TEST-7 ", seal_numbers=" 007\n008 ")
    started = now()

    response = post_delivery(client, shipment, device, payload)
    assert response.status_code == 200
    confirmation = {"delivery_id": payload["delivery_id"]}
    assert response.json() == confirmation
    event = field_dispatch.dispatch_events(shipment).get()
    assert event.actor == lab["a"]["user"]
    assert started <= event.occurred_at <= now()
    assert event.after == {
        **observed(codes),
        "delivery_id": payload["delivery_id"],
        "handed_over_at": "2026-01-02T03:04:05.678Z",
        "offset_minutes": 345,
        "snapshot": snapshot.number,
        "snapshot_id": str(snapshot.pk),
        "sampler_id": lab["a"]["user"].pk,
        "sampler_name": lab["a"]["user"].get_username(),
        "field_device_id": device.pk,
        "field_device_name": device.name,
    }
    assert not Sample.objects.exists() and not CustodyEvent.objects.exists()

    receive(lab, shipment, sample.pk)
    equivalent = {**payload, **observed(codes)}
    assert post_delivery(client, shipment, device, equivalent).json() == confirmation
    for changes in (
        {"tracking": "000TEST-8"},
        {"bottle_codes": codes[:1]},
        {"handed_over_at": "2026-01-02T03:04:05.679Z"},
        {"offset_minutes": 346},
        {"delivery_id": str(uuid4())},
    ):
        response = post_delivery(client, shipment, device, {**payload, **changes})
        assert response.status_code == 409
        assert set(response.json()) == {"error"}
    assert post_delivery(client, shipment, device, payload, snapshot_number=2).status_code == 409
    assert field_dispatch.dispatch_events(shipment).get().after == event.after
    assert shipment.snapshots.get().data == snapshot.data
    assert CustodyEvent.objects.count() == 1


def test_delivery_requires_csrf_and_current_authorized_registration(client, lab, settings):
    shipment = accepted(lab)
    payload = saved_handover(
        shipment.snapshots.get().data["samples"][0]["containers"][0]["bottle_codes"]
    )
    url = delivery_url(shipment)
    assert client.get(url).status_code == 405
    assert client.post(url).status_code == 401
    client.force_login(lab["custodian"])
    assert client.post(url).status_code == 403

    device = _register_browser(client, lab["a"]["user"])
    detail = dispatch_urls(shipment)[0]
    client.get(detail)
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.cookies.update(client.cookies)
    assert post_delivery(csrf_client, shipment, device, payload).status_code == 403
    csrf_token = csrf_client.cookies[settings.CSRF_COOKIE_NAME].value
    assert (
        csrf_client.post(
            url,
            payload,
            content_type="application/json",
            headers={SCOPE_HEADER: collection_scope(device), "X-CSRFToken": csrf_token},
        ).status_code
        == 200
    )

    other = _register_browser(client, lab["b"]["user"])
    assert post_delivery(client, shipment, other, payload).status_code == 404
    mismatch = post_delivery(client, shipment, device, payload)
    assert mismatch.status_code == 403 and mismatch[STATE_HEADER] == "scope-mismatch"
    client.force_login(lab["a"]["user"])
    field_devices.revoke_device(actor=lab["admin"], pk=device.pk, reason="Test retirement")
    revoked = post_delivery(client, shipment, device, payload)
    assert revoked.status_code == 403 and revoked[STATE_HEADER] == "registration-revoked"
    assert revoked.json() == {"error": "The laboratory revoked this browser registration."}
    mismatch = post_delivery(client, shipment, other, payload)
    assert mismatch.status_code == 403 and mismatch[STATE_HEADER] == "scope-mismatch"
    assert field_dispatch.dispatch_events(shipment).count() == 1


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"delivery_id": "missing"}, "delivery identifier"),
        ({"tracking": 42}, "tracking number"),
        ({"condition": "x" * 161}, "bottle condition"),
        ({"seal_numbers": "\ud801"}, "observed seal numbers"),
        ({"carrier": " "}, "carrier"),
        ({"bottle_codes": []}, "at least one bottle"),
        ({"bottle_codes": ["0001", "0001"]}, "only once"),
        ({"bottle_codes": [1]}, "accepted declaration"),
        ({"offset_minutes": True}, "UTC offset"),
        ({"offset_minutes": -841}, "UTC offset"),
        ({"handed_over_at": "2026-02-30T00:00:00.000Z"}, "valid device time"),
        ({"handed_over_at": "2026-01-02T03:04:05Z"}, "milliseconds"),
        (
            {"handed_over_at": "0001-01-01T00:00:00.000Z", "offset_minutes": -1},
            "valid device time",
        ),
        (
            {"handed_over_at": "9999-12-31T23:59:59.999Z", "offset_minutes": 1},
            "valid device time",
        ),
    ],
)
def test_delivery_refuses_invalid_fields_without_recording(client, lab, changes, message):
    shipment = accepted(lab)
    device = _register_browser(client, lab["a"]["user"])
    codes = shipment.snapshots.get().data["samples"][0]["containers"][0]["bottle_codes"]
    response = post_delivery(client, shipment, device, saved_handover(codes, **changes))
    assert response.status_code == 400 and message in response.json()["error"]
    assert not field_dispatch.dispatch_events(shipment).exists()


def test_delivery_rejects_ambiguous_and_oversized_json(client, lab):
    shipment = accepted(lab)
    device = _register_browser(client, lab["a"]["user"])
    for data, message in (
        (b'{"delivery_id":"first","delivery_id":"second"}', "valid"),
        (b"[" * 2000, "valid"),
        (b" " * (1024 * 1024 + 1), "too large"),
    ):
        response = post_delivery(client, shipment, device, data)
        assert response.status_code == 400 and message in response.json()["error"]
    assert not field_dispatch.dispatch_events(shipment).exists()


def post_pair(client, shipment, device, payload, content, **metadata):
    photo = {"kind": "seal", "sha256": hashlib.sha256(content).hexdigest(), **metadata}
    return client.post(
        delivery_url(shipment),
        {
            "handover": json.dumps({**payload, "photo": photo}),
            "uploaded": SimpleUploadedFile("seal.jpg", content),
        },
        headers={SCOPE_HEADER: collection_scope(device)},
    )


def test_paired_delivery_preserves_original_and_confirms_exact_retry_after_receipt(client, lab):
    shipment = accepted(lab)
    device = _register_browser(client, lab["a"]["user"])
    codes = shipment.snapshots.get().data["samples"][0]["containers"][0]["bottle_codes"]
    payload = saved_handover(codes)
    # The 1 MiB handover limit applies to the text part only.
    content = picture(size=(700, 700), compress_level=0)
    checksum = hashlib.sha256(content).hexdigest()
    photo = {"kind": "seal", "sha256": checksum}
    confirmed = {"delivery_id": payload["delivery_id"], "photo": photo}

    response = post_pair(client, shipment, device, payload, content, sha256=checksum.upper())
    assert response.status_code == 200 and response.json() == confirmed
    event = field_dispatch.dispatch_events(shipment).get()
    assert event.after["photo"] == photo
    original = DispatchPhoto.objects.with_content().get(dispatch=event, device=device)
    assert bytes(original.content) == content and original.content_type == "image/png"
    audit = photo_events().get()
    assert audit.after["photo_id"] == str(original.pk) and audit.actor == event.actor
    assert not CustodyEvent.objects.exists()

    receive(lab, shipment, shipment.samples.get().pk)
    assert post_pair(client, shipment, device, payload, content).json() == confirmed
    assert post_delivery(client, shipment, device, payload).status_code == 409
    assert post_pair(client, shipment, device, payload, content, kind="label").status_code == 409
    assert post_pair(client, shipment, device, payload, picture("red")).status_code == 409
    tampered = post_pair(client, shipment, device, payload, picture("red"), sha256=checksum)
    assert tampered.status_code == 400 and "does not match" in tampered.json()["error"]
    field_devices.revoke_device(actor=lab["admin"], pk=device.pk, reason="Retired")
    denied = post_pair(client, shipment, device, payload, content)
    assert denied.status_code == 403 and denied[STATE_HEADER] == "registration-revoked"
    assert list(field_dispatch.dispatch_events(shipment)) == [event]
    assert list(DispatchPhoto.objects.all()) == [original]
    assert list(photo_events()) == [audit]


def test_rejected_photo_rolls_back_handover_and_photo_free_delivery_stays_photo_free(
    client, lab, monkeypatch
):
    shipment = accepted(lab)
    device = _register_browser(client, lab["a"]["user"])
    codes = shipment.snapshots.get().data["samples"][0]["containers"][0]["bottle_codes"]
    payload = saved_handover(codes)
    content = picture()
    for supplied, metadata, error in (
        (b"not an image", {}, "still JPEG or PNG"),
        (content, {"sha256": "0" * 64}, "does not match"),
        (content, {"kind": "other"}, "photo kind"),
    ):
        response = post_pair(client, shipment, device, payload, supplied, **metadata)
        assert response.status_code == 400 and error in response.json()["error"]
        assert not field_dispatch.dispatch_events(shipment).exists()
        assert not DispatchPhoto.objects.exists() and not photo_events().exists()

    def failed_audit(**event):
        raise RuntimeError("Photo audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(dispatch_photos, "record_event", failed_audit)
        with pytest.raises(RuntimeError, match="Photo audit unavailable"):
            post_pair(client, shipment, device, payload, content)
    assert not field_dispatch.dispatch_events(shipment).exists()
    assert not DispatchPhoto.objects.exists() and not photo_events().exists()

    assert post_delivery(client, shipment, device, payload).json() == {
        "delivery_id": payload["delivery_id"]
    }
    assert post_pair(client, shipment, device, payload, content).status_code == 409
    assert not DispatchPhoto.objects.exists() and not photo_events().exists()

    # A later online attachment doesn't become part of a legacy client's delivery.
    event = field_dispatch.dispatch_events(shipment).get()
    dispatch_photos.add_dispatch_photo(
        actor=lab["a"]["user"],
        browser_id=device.browser_id,
        submission_id=shipment.pk,
        dispatch_id=event.pk,
        kind="seal",
        sha256=hashlib.sha256(content).hexdigest(),
        uploaded=SimpleUploadedFile("seal.png", content),
    )
    assert post_pair(client, shipment, device, payload, content).status_code == 409
    assert post_delivery(client, shipment, device, payload).json() == {
        "delivery_id": payload["delivery_id"]
    }
    assert DispatchPhoto.objects.count() == photo_events().count() == 1


def test_pair_requires_exactly_one_metadata_part_and_one_photo(client, lab):
    shipment = accepted(lab)
    device = _register_browser(client, lab["a"]["user"])
    codes = shipment.snapshots.get().data["samples"][0]["containers"][0]["bottle_codes"]
    content = picture()
    payload = saved_handover(codes)
    photo = {"kind": "seal", "sha256": hashlib.sha256(content).hexdigest()}
    combined = {**payload, "photo": photo}
    text = json.dumps(combined)
    upload = SimpleUploadedFile("seal.png", content)
    assert post_delivery(client, shipment, device, combined).status_code == 400
    for data in (
        {"handover": text},
        {"uploaded": upload},
        {"handover": json.dumps(payload), "uploaded": upload},
        {"handover": json.dumps({**payload, "photo": None}), "uploaded": upload},
        {"handover": json.dumps({**payload, "photo": {**photo, "extra": 1}}), "uploaded": upload},
        {"handover": text.replace('"kind":', '"kind":"label","kind":'), "uploaded": upload},
        {"handover": text + " " * (1024 * 1024), "uploaded": upload},
        {"handover": [text, text], "uploaded": upload},
        {"handover": text, "uploaded": [upload, SimpleUploadedFile("second.png", content)]},
        {"handover": text, "uploaded": upload, "extra": "ambiguous"},
    ):
        upload.seek(0)
        response = client.post(
            delivery_url(shipment), data, headers={SCOPE_HEADER: collection_scope(device)}
        )
        assert response.status_code == 400
    assert not field_dispatch.dispatch_events(shipment).exists()
    assert not DispatchPhoto.objects.exists() and not photo_events().exists()
