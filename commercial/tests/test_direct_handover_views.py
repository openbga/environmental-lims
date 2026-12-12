from urllib.parse import urlencode

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import User
from commercial import direct_handover, field_devices, field_dispatch, submissions
from commercial.field_collection_access import SCOPE_HEADER, STATE_HEADER, collection_scope
from receipt.models import CustodyEvent, Sample

from .conftest import make_user
from .test_direct_handover import handover
from .test_dispatch_photos import picture, upload
from .test_field_device_views import _register_browser
from .test_field_dispatch import dispatch
from .test_receipt_clock_confirmation import accept
from .test_submissions import accepted, add_sample, draft, receipt_data, submit

pytestmark = pytest.mark.django_db


def _entry(shipment, snapshot_number, sample_id):
    return reverse("field:direct-handover", args=[shipment.pk, snapshot_number, sample_id])


def _history_panel(response):
    _, panel = response.content.split(b'id="direct-handovers-heading"', 1)
    return panel.split(b"</section>", 1)[0]


@pytest.mark.parametrize("concurrent_change", ["revocation", "client reassignment"])
def test_direct_handover_requires_owned_accepted_sample_and_active_registered_browser(
    client, lab, monkeypatch, concurrent_change
):
    shipment = draft(lab)
    sample = add_sample(lab, shipment)
    entry = _entry(shipment, 1, sample.pk)

    assert client.get(entry).status_code == 302
    client.force_login(lab["a"]["user"])
    assert client.get(entry).status_code == 404
    submit(lab, shipment)
    submissions.accept_submission(
        actor=lab["custodian"], submission_id=shipment.pk, snapshot_number=1
    )

    unregistered = client.get(entry)
    assert unregistered.status_code == 200
    assert b"Active field device required" in unregistered.content
    assert b'id="id_condition"' not in unregistered.content
    assert b"Active field device required" in client.post(entry, {"condition": "Dry"}).content
    _register_browser(client, lab["b"]["user"])
    assert client.get(entry).status_code == client.post(entry).status_code == 404
    client.force_login(lab["custodian"])
    assert client.get(entry).status_code == client.post(entry).status_code == 403

    strict_client = Client(enforce_csrf_checks=True)
    strict_client.force_login(lab["a"]["user"])
    device_url = reverse("field:device")
    strict_client.get(device_url)
    token = strict_client.cookies["csrftoken"].value
    assert (
        strict_client.post(
            device_url, {"name": "Field tablet", "csrfmiddlewaretoken": token}
        ).status_code
        == 302
    )
    assert strict_client.post(entry, {"condition": "Dry"}).status_code == 403
    device = strict_client.get(device_url).context["device"]
    assert strict_client.get(_entry(shipment, 2, sample.pk)).status_code == 404
    assert strict_client.get(_entry(shipment, 1, sample.pk + 1)).status_code == 404
    original_record = direct_handover.record_handover

    def change_access_before_record(**handover):
        if concurrent_change == "revocation":
            field_devices.revoke_device(actor=lab["admin"], pk=device.pk, reason="Test retirement")
        else:
            User.objects.filter(pk=lab["a"]["user"].pk).update(client=lab["b"]["client"])
        return original_record(**handover)

    monkeypatch.setattr(direct_handover, "record_handover", change_access_before_record)
    denied = strict_client.post(entry, {"condition": "Dry", "csrfmiddlewaretoken": token})
    if concurrent_change == "revocation":
        assert b"Active field device required" in denied.content
        scope = collection_scope(device)
        marker = f'data-field-revoked data-scope="{scope}"'.encode()
        assert marker in denied.content and marker in strict_client.get(entry).content
        for read in (strict_client.get, strict_client.head):
            revoked = read(entry, headers={SCOPE_HEADER: scope, "X-VR-Form": "1"})
            assert revoked.status_code == 403 and revoked[STATE_HEADER] == "registration-revoked"
    else:
        assert denied.status_code == 403 and b"data-field-revoked" not in denied.content
    assert not direct_handover.handover_history(shipment)


def test_portal_launch_and_dialog_show_the_accepted_bottles_and_keep_validation_input(client, lab):
    shipment = accepted(lab)
    sample = shipment.samples.get()
    snapshot = shipment.snapshots.get()
    codes = snapshot.data["samples"][0]["containers"][0]["bottle_codes"]
    entry = _entry(shipment, snapshot.number, sample.pk)
    detail = reverse("client_commercial:submission-detail", args=[shipment.pk])
    sampler = lab["a"]["user"]
    sampler.first_name = "A" * 100
    sampler.last_name = "B" * 100
    sampler.save(update_fields=["first_name", "last_name"])
    device = _register_browser(client, sampler)
    header = {"X-VR-Form": "1"}

    page = client.get(detail)
    assert b"Available for direct handover" in page.content
    assert entry.encode() in page.content
    scoped = {**header, SCOPE_HEADER: collection_scope(device)}
    dialog = client.get(entry, headers=scoped)
    assert dialog.status_code == 200 and "no-store" in dialog["Cache-Control"]
    assert b"<!doctype html>" not in dialog.content and b"data-vr-form-page" in dialog.content
    assert b"Accepted version 1" in dialog.content
    assert dialog.context["sampler_name"] == sampler.get_username()
    for label in [sample.client_sample_id, device.name, *codes]:
        assert label.encode() in dialog.content
    assert b"data-field-handover " not in dialog.content
    assert b"data-field-offline" not in dialog.content
    assert b"Prepare handover for offline use" in dialog.content
    assert b'data-bound="false"' in dialog.content
    assert dialog.context["field_direct_handover_window"]
    assert client.head(entry, headers=scoped).status_code == 204
    assert list(dialog.context["form"].fields) == [
        "condition",
        "seal_numbers",
        "photo_kind",
        "photo_file",
    ]

    invalid = client.post(entry, {"condition": " ", "seal_numbers": "000-A"}, headers=header)
    assert invalid.status_code == 200
    assert b'data-bound="true"' in invalid.content
    assert "condition" in invalid.context["form"].errors
    assert invalid.context["form"]["seal_numbers"].value() == "000-A"
    assert not direct_handover.handover_history(shipment)

    # A normal POST must never silently drop a selected photo or record just the handover.
    for request in (
        {"data": {"condition": "Dry", "photo_kind": "seal"}},
        {"data": {"condition": "Dry", "photo_file": SimpleUploadedFile("seal.png", picture())}},
        {
            "data": urlencode({"condition": "Dry", "photo_file": "seal.png"}),
            "content_type": "application/x-www-form-urlencoded",
        },
    ):
        blocked = client.post(entry, headers=header, **request)
        assert blocked.status_code == 200
        assert "Save the handover on this device" in str(blocked.context["form"].non_field_errors())
        assert not direct_handover.handover_history(shipment)

    field_dispatch.record_dispatch(
        actor=lab["a"]["user"],
        browser_id=device.browser_id,
        submission_id=shipment.pk,
        snapshot_number=snapshot.number,
        bottle_codes=codes[:1],
        carrier="Test carrier",
        tracking="T-01",
        condition="Dry",
    )
    unavailable = client.get(detail)
    assert entry.encode() not in unavailable.content
    assert b"No samples are available for direct handover" in unavailable.content
    assert client.get(entry, headers=scoped).status_code == 409
    assert client.head(entry, headers=scoped).status_code == 409
    stale = client.post(entry, {"condition": "Dry"})
    assert b"This sample is unavailable for direct handover" in stale.content
    assert not direct_handover.handover_history(shipment)


def test_photo_upload_context_and_metadata_follow_the_recorded_handover_version(client, lab):
    shipment = draft(lab)
    expected = add_sample(lab, shipment)
    carrier_sample = add_sample(lab, shipment, client_sample_id="To be dispatched")
    submit(lab, shipment)
    submissions.return_submission(
        actor=lab["custodian"],
        submission_id=shipment.pk,
        snapshot_number=1,
        reason="Confirm shipment contents",
    )
    shipment = accept(lab, shipment, version=2)
    sampler = lab["a"]["user"]
    device = _register_browser(client, sampler)
    sender = handover(shipment, sampler, device, sample_id=expected.pk)
    add_url = reverse("field:add-dispatch-photo", args=[shipment.pk, sender.pk])
    portal = reverse("client_commercial:submission-detail", args=[shipment.pk])
    staff = reverse("commercial:submission-detail", args=[shipment.pk])

    page = client.get(portal)
    assert add_url.encode() in _history_panel(page)
    assert b"dispatch-photos.js" in page.content
    assert b"No photos recorded." in _history_panel(page)
    for headers in ({}, {"X-VR-Form": "1"}):
        page = client.get(add_url, headers=headers)
        assert page.status_code == 200
        assert b"Add handover photo" in page.content
        assert b"Accepted version 2" in page.content
        assert b"Bottles handed over" in page.content
        for value in (expected.client_sample_id, device.name, *sender.after["bottle_codes"]):
            assert value.encode() in page.content
        assert carrier_sample.client_sample_id.encode() not in page.content
        assert (b"<!doctype html>" not in page.content) == bool(headers)

    direct_photo, _ = upload((shipment, sampler, device, sender), kind="label")
    snapshot = shipment.snapshots.get(number=2)
    carrier_bottles = next(
        sample["containers"][0]["bottle_codes"]
        for sample in snapshot.data["samples"]
        if sample["id"] == carrier_sample.pk
    )
    carrier = dispatch(shipment, sampler, device, snapshot_number=2, bottle_codes=carrier_bottles)
    carrier_photo, _ = upload((shipment, sampler, device, carrier), kind="seal")
    for url, actor, namespace in (
        (portal, sampler, "client_commercial"),
        (staff, lab["custodian"], "commercial"),
    ):
        client.force_login(actor)
        with CaptureQueriesContext(connection) as queries:
            page = client.get(url)
        photo_queries = [q["sql"] for q in queries if '"commercial_dispatchphoto"' in q["sql"]]
        assert len(photo_queries) == 1 and '"content"' not in photo_queries[0]
        assert page.content.count(b"Handover photos (1)") == 2
        panel = _history_panel(page)
        direct_download = reverse(
            f"{namespace}:dispatch-photo-download", args=[shipment.pk, sender.pk, direct_photo.pk]
        )
        carrier_download = reverse(
            f"{namespace}:dispatch-photo-download", args=[shipment.pk, carrier.pk, carrier_photo.pk]
        )
        assert direct_download.encode() in panel and b"Download bottle label" in panel
        assert b"Uploaded " in panel
        assert carrier_download.encode() in page.content and carrier_download.encode() not in panel
        assert (add_url.encode() in panel) == (actor == sampler)

    older_version = client.get(staff, {"s": 1})
    assert direct_download.encode() not in older_version.content
    assert carrier_download.encode() not in older_version.content
    client.force_login(make_user("colleague", client=shipment.client))
    panel = _history_panel(client.get(portal))
    assert b"Download bottle label" in panel and add_url.encode() not in panel


@pytest.mark.parametrize("outcome", ["confirmed", "received", "cancelled"])
def test_direct_handover_history_reflects_the_outcome_on_both_details(client, lab, outcome):
    shipment = accepted(lab)
    sample = shipment.samples.get()
    snapshot = shipment.snapshots.get()
    bottles = snapshot.data["samples"][0]["containers"][0]["bottle_codes"]
    entry = _entry(shipment, snapshot.number, sample.pk)
    detail = reverse("client_commercial:submission-detail", args=[shipment.pk])
    staff_detail = reverse("commercial:submission-detail", args=[shipment.pk])
    _register_browser(client, lab["a"]["user"])

    recorded = client.post(
        entry,
        urlencode(
            {
                "condition": "Secure caps",
                "seal_numbers": "001-A\n001-B",
                "bottle_codes": "FAKE",
                "photo_file": "",
            }
        ),
        content_type="application/x-www-form-urlencoded",
        headers={"X-VR-Form": "1"},
    )
    assert recorded.status_code == 204 and recorded["HX-Redirect"] == detail
    assert not Sample.objects.filter(order=shipment.order).exists()
    assert not CustodyEvent.objects.exists()
    handover = direct_handover.handover_history(shipment)[0]
    assert handover.after["bottle_codes"] == bottles
    pending = client.get(detail)
    assert b"Handover recorded. Laboratory confirmation is pending." in pending.content
    assert not pending.context["handover_samples"]
    assert b"data-field-direct-handover-retirements" in pending.content
    assert f'data-sample-id="{sample.pk}" data-snapshot-number="{snapshot.number}"'.encode() in (
        pending.content
    )
    panel = _history_panel(pending)
    assert b"Pending laboratory confirmation" in panel
    assert b"Secure caps" in panel
    assert b"001-A\n001-B" in panel
    assert entry.encode() not in panel
    assert b"This sample is unavailable" in client.post(entry, {"condition": "Retry"}).content
    assert len(direct_handover.handover_history(shipment)) == 1

    staff = Client()
    staff.force_login(lab["custodian"])
    staff_pending = staff.get(staff_detail)
    assert b"Pending laboratory confirmation" in _history_panel(staff_pending)
    assert b"Direct handover recorded" in staff_pending.content
    assert client.get(staff_detail).status_code == 403
    if outcome == "cancelled":
        submissions.cancel_expected_submission(
            actor=lab["custodian"],
            submission_id=shipment.pk,
            expected_revision=shipment.revision,
            reason="Test cancellation",
        )
        for response in (client.get(detail), staff.get(staff_detail)):
            panel = _history_panel(response)
            assert b"Shipment cancelled before receipt" in panel
            assert b"Pending laboratory confirmation" not in panel
        return

    expected_containers = [
        {
            "description": "250 mL HDPE",
            "condition": "Dry at intake",
            "preservation": "",
            "planned_bottle_code": code,
        }
        for code in bottles
    ]
    received = submissions.receive_expected_sample(
        actor=lab["custodian"],
        submission_sample_id=sample.pk,
        expected_revision=shipment.order.revision,
        direct_handover_id=handover.pk if outcome == "confirmed" else None,
        **receipt_data(
            lab,
            relinquished_by=handover.after["sampler_name"],
            received_at=handover.occurred_at,
            containers=expected_containers,
        ),
    )
    for response in (client.get(detail), staff.get(staff_detail)):
        panel = _history_panel(response)
        assert b"Pending laboratory confirmation" not in panel
        assert b"Secure caps" in panel
        assert b"001-A\n001-B" in panel
        assert handover.after["sampler_name"].encode() in panel
        assert all(code.encode() in panel for code in bottles)
        if outcome == "confirmed":
            assert b"Confirmed by laboratory" in panel
            assert b"Confirmed at" in panel
            assert b"Received at" in panel
            assert b"Dry at intake" in panel
            assert b"Seal condition at receipt" in panel
            assert lab["custodian"].get_username().encode() in panel
            assert all(
                label.encode() in panel
                for label in received.containers.values_list("label", flat=True)
            )
        else:
            assert b"Received without direct confirmation" in panel
            assert b"Conditions at receipt" not in panel
