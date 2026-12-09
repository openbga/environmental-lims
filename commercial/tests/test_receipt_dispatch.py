from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from commercial import field_dispatch, submissions
from core.audit import record_event
from receipt.models import CustodyEvent

from .test_dispatch_photos import upload
from .test_field_dispatch import dispatch
from .test_field_shipment_submission import register
from .test_receipt_bottle_code_views import _receive_data, _receive_url
from .test_receipt_clock_confirmation import accept
from .test_submissions import accepted, add_sample, draft

pytestmark = pytest.mark.django_db


def test_receipt_shows_only_handovers_for_its_sample_and_version(client, lab):
    shipment = draft(lab)
    expected = add_sample(lab, shipment)
    add_sample(lab, shipment, client_sample_id="SIBLING")
    shipment = accept(lab, shipment)
    snapshot = shipment.snapshots.get()
    first, second = snapshot.data["samples"][0]["containers"][0]["bottle_codes"]
    sibling_codes = snapshot.data["samples"][1]["containers"][0]["bottle_codes"]
    sampler = lab["a"]["user"]
    device = register(sampler)

    client.force_login(lab["custodian"])
    url = _receive_url(shipment, expected)
    sibling = dispatch(
        shipment, sampler, device, bottle_codes=sibling_codes[:1], tracking="Sibling tracking"
    )
    sibling_photo, _ = upload((shipment, sampler, device, sibling), kind="cooler")
    sibling_url = reverse(
        "commercial:dispatch-photo-download", args=[shipment.pk, sibling.pk, sibling_photo.pk]
    )
    page = client.get(url)
    assert page.context["form"]["relinquished_by"].value() is None
    assert page.context["receipt_handover"] is None
    assert b'id="receipt-carrier-dispatches"' not in page.content

    shared = dispatch(
        shipment, sampler, device, bottle_codes=[first, sibling_codes[1]], tracking="Run 1"
    )
    photo, _ = upload((shipment, sampler, device, shared), kind="seal")
    photo_url = reverse(
        "commercial:dispatch-photo-download", args=[shipment.pk, shared.pk, photo.pk]
    )
    record_event(
        actor=sampler,
        action=field_dispatch.DISPATCH_ACTION,
        obj=shipment,
        after={
            "snapshot_id": str(uuid4()),
            "carrier": "Different version carrier",
            "tracking": "Different version tracking",
            "bottle_codes": [first],
        },
    )
    page = client.get(url)
    assert page.context["receipt_handover"]["carrier"] is None
    assert page.context["receipt_handover"]["dispatches"][0]["codes"] == [first]
    assert page.context["form"]["relinquished_by"].value() is None
    for value in ("Run 1", "Upright, caps intact", "000A\n000B", photo_url):
        assert value.encode() in page.content
    for unrelated in ("Different version", "Sibling tracking", sibling_url, *sibling_codes):
        assert unrelated.encode() not in page.content

    dispatch(shipment, sampler, device, bottle_codes=[second], tracking="Run 2", seal_numbers="")
    with CaptureQueriesContext(connection) as queries:
        page = client.get(url, headers={"X-VR-Form": "1"})
    photo_queries = [q["sql"] for q in queries if '"commercial_dispatchphoto"' in q["sql"]]
    assert len(photo_queries) == 1 and '"content"' not in photo_queries[0]
    assert page.context["form"]["relinquished_by"].value() == "Example Carrier"
    assert b"Run 1" in page.content and b"Run 2" in page.content
    assert b"No photos recorded." in page.content and b"Not recorded" in page.content
    assert photo_url.encode() in page.content
    assert not CustodyEvent.objects.exists()
    for actor in (lab["analyst"], sampler, lab["b"]["user"]):
        client.force_login(actor)
        forbidden = client.get(url)
        assert forbidden.status_code == 403
        assert b"Example Carrier" not in forbidden.content
        assert client.get(photo_url).status_code == 403


def test_receipt_leaves_relinquisher_blank_for_multiple_carriers(client, lab):
    shipment = accepted(lab)
    expected = shipment.samples.get()
    codes = shipment.snapshots.get().data["samples"][0]["containers"][0]["bottle_codes"]
    sampler = lab["a"]["user"]
    device = register(sampler)
    for code, carrier in zip(codes, ("Carrier East", "Carrier West"), strict=True):
        dispatch(shipment, sampler, device, bottle_codes=[code], carrier=carrier)
    client.force_login(lab["custodian"])
    page = client.get(_receive_url(shipment, expected))
    assert page.context["form"]["relinquished_by"].value() is None
    assert b"Carrier East" in page.content and b"Carrier West" in page.content


def test_uncoded_declared_bottle_prevents_handover_default(client, lab, monkeypatch):
    declaration_data = submissions.declaration_data

    def partial_labels(submission):
        data = declaration_data(submission)
        data["samples"][0]["containers"].append(
            {"description": "Extra bottle", "preservation": "", "quantity": 1}
        )
        return data

    monkeypatch.setattr(submissions, "declaration_data", partial_labels)
    shipment = accepted(lab)
    sampler = lab["a"]["user"]
    dispatch(shipment, sampler, register(sampler))
    client.force_login(lab["custodian"])
    page = client.get(_receive_url(shipment, shipment.samples.get()))
    assert page.context["form"]["relinquished_by"].value() is None
    assert b"Example Carrier" in page.content


def test_receipt_saves_staff_entry_and_keeps_dispatch_evidence_on_errors(client, lab):
    shipment = accepted(lab)
    expected = shipment.samples.get()
    sampler = lab["a"]["user"]
    event = dispatch(shipment, sampler, register(sampler))
    url = _receive_url(shipment, expected)
    client.force_login(lab["custodian"])
    bottle = {"description": "1 L amber glass", "condition": "Intact"}
    data = _receive_data(lab, shipment, expected, [bottle])
    data["relinquished_by"] = ""
    page = client.post(url, data)
    assert page.context["form"].errors["relinquished_by"]
    assert page.context["form"]["relinquished_by"].value() == ""
    assert b"Example Carrier" in page.content
    data["relinquished_by"] = "Driver on custody sheet"
    page = client.post(url, {**data, "seal_condition": ""})
    assert page.context["form"].errors["seal_condition"]
    assert page.context["form"]["relinquished_by"].value() == "Driver on custody sheet"
    assert page.context["form"]["seal_condition"].value() == ""
    assert b"000A\n000B" in page.content
    assert not CustodyEvent.objects.exists()
    assert client.post(url, data).status_code == 302
    assert CustodyEvent.objects.get().relinquished_by == "Driver on custody sheet"
    assert field_dispatch.dispatch_events(shipment).get().after == event.after
