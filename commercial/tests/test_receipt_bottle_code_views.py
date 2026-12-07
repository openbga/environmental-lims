from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from commercial import submissions
from core.models import AuditEvent
from core.security_headers import DEFAULT_PERMISSIONS_POLICY
from receipt.models import CustodyEvent, Sample
from receipt.services import create_order

from .conftest import CONTAINERS, sample_data
from .test_receipt_clock_confirmation import clock_check, field_collection
from .test_submissions import accepted, add_sample, current, draft, submit

pytestmark = pytest.mark.django_db

RECEIPT_CAMERA_POLICY = "camera=(self), microphone=(), geolocation=(), payment=(), usb=()"


def _receive_url(shipment, expected):
    return reverse("commercial:submission-receive", args=[shipment.pk, expected.pk])


def _receive_data(lab, shipment, expected, rows):
    return {
        "expected_revision": shipment.order.revision,
        "client_sample_id": expected.client_sample_id,
        "matrix": expected.matrix,
        "collection_type": expected.collection_type,
        "collected_at": timezone.localtime(expected.collected_at).isoformat(),
        "collector_name": expected.collector_name,
        "collection_location": expected.collection_location,
        "received_at": timezone.localtime(timezone.now() - timedelta(minutes=5)).isoformat(),
        "cooler_temperature": "4.100",
        "temperature_instrument": "IR-12",
        "coolant": Sample.Coolant.WET_ICE,
        "seal_condition": "Intact",
        "preservation_check": "pH < 2 verified",
        "current_location": "Intake cooler",
        "relinquished_by": "Courier",
        "disposition": Sample.Disposition.PROCEED,
        "tests": [lab["tests"]["lead"].pk],
        "containers-TOTAL_FORMS": len(rows),
        "containers-INITIAL_FORMS": 0,
        **{
            f"containers-{index}-{field}": value
            for index, row in enumerate(rows)
            for field, value in row.items()
        },
    }


def test_expected_receipt_references_frozen_codes_without_prefilling_them(client, lab):
    shipment = draft(lab)
    expected = submissions.save_sample(
        actor=lab["a"]["user"],
        submission_id=shipment.pk,
        expected_revision=current(shipment),
        tests=[lab["tests"]["lead"]],
        containers=[
            *CONTAINERS,
            {"description": "1 L amber glass", "preservation": "", "quantity": 1},
        ],
        **sample_data(lab),
    )
    submit(lab, shipment)
    shipment = submissions.accept_submission(
        actor=lab["pm"], submission_id=shipment.pk, snapshot_number=1
    )
    frozen = shipment.snapshots.get().data
    expected.containers.filter(description=CONTAINERS[0]["description"]).update(
        description="Live-only container description"
    )
    client.force_login(lab["custodian"])

    response = client.get(_receive_url(shipment, expected))
    assert response.status_code == 200
    assert response["Permissions-Policy"] == RECEIPT_CAMERA_POLICY
    reference = response.content.split(b'id="accepted-bottle-plan"', 1)[1].split(b"</section>", 1)[
        0
    ]
    assert f"Draft revision {frozen['draft_revision']}".encode() in reference
    assert b"Live-only container description" not in reference
    for group in frozen["samples"][0]["containers"]:
        row = next(row for row in reference.split(b"<tr>") if group["description"].encode() in row)
        assert all(code.encode() in row for code in group["bottle_codes"])
    assert b"HNO3 to pH &lt; 2" in reference
    assert b"Not stated" in reference
    assert b"record a discrepancy" in reference
    container_forms = response.context["container_formset"]
    for form in [*container_forms, container_forms.empty_form]:
        field = form["planned_bottle_code"]
        assert field.value() is None
        assert not field.field.required
        assert "data-vr-prevent-enter-submit" in field.field.widget.attrs


def test_camera_permission_is_limited_to_the_authorized_pending_receipt(client, lab):
    shipment = draft(lab)
    expected = add_sample(lab, shipment)
    submit(lab, shipment)
    url = _receive_url(shipment, expected)
    detail = reverse("commercial:submission-detail", args=[shipment.pk])
    client.force_login(lab["custodian"])
    response = client.get(url)
    assert response.status_code == 302
    assert response["Permissions-Policy"] == DEFAULT_PERMISSIONS_POLICY

    submissions.accept_submission(actor=lab["pm"], submission_id=shipment.pk, snapshot_number=1)
    assert client.get(detail)["Permissions-Policy"] == DEFAULT_PERMISSIONS_POLICY
    for actor in (lab["analyst"], lab["a"]["user"]):
        client.force_login(actor)
        response = client.get(url)
        assert response.status_code == 403
        assert response["Permissions-Policy"] == DEFAULT_PERMISSIONS_POLICY


def test_invalid_codes_stay_on_containers_and_only_kept_matches_enter_history(client, lab):
    shipment = draft(lab)
    expected = add_sample(lab, shipment, collected_at=None)
    field_collection(lab, expected, check=clock_check())
    other = add_sample(lab, shipment, client_sample_id="OTHER-01")
    submit(lab, shipment)
    shipment = submissions.accept_submission(
        actor=lab["pm"], submission_id=shipment.pk, snapshot_number=1
    )
    snapshot = shipment.snapshots.get().data
    codes = {
        sample["id"]: sample["containers"][0]["bottle_codes"] for sample in snapshot["samples"]
    }
    first, second = codes[expected.pk]
    unrelated = codes[other.pk][0]
    repeated = f"  {second.lower()}  "
    rows = [
        {"description": "1 L amber glass", "condition": "Intact", "planned_bottle_code": second},
        {
            "description": "250 mL plastic (HDPE)",
            "condition": "Intact",
            "planned_bottle_code": repeated,
        },
        {
            "description": "500 mL plastic (HDPE)",
            "condition": "Intact",
            "planned_bottle_code": unrelated,
        },
        {"planned_bottle_code": unrelated, "DELETE": "on"},
        {},
    ]
    client.force_login(lab["custodian"])
    url = _receive_url(shipment, expected)
    response = client.post(
        url, _receive_data(lab, shipment, expected, rows), headers={"X-VR-Form": "1"}
    )
    assert response.status_code == 200
    assert response["Permissions-Policy"] == RECEIPT_CAMERA_POLICY
    formset = response.context["container_formset"]
    assert not formset[0].errors
    assert "already entered" in formset[1].errors["planned_bottle_code"][0]
    assert "accepted declaration" in formset[2].errors["planned_bottle_code"][0]
    assert formset[1]["planned_bottle_code"].value() == repeated
    assert formset[2]["planned_bottle_code"].value() == unrelated
    assert 'aria-invalid="true"' in formset[1]["planned_bottle_code"].as_widget()
    assert not Sample.objects.exists() and not CustodyEvent.objects.exists()
    assert not AuditEvent.objects.filter(action="submission.sample_received").exists()

    rows[0]["planned_bottle_code"] = repeated
    rows[1]["planned_bottle_code"] = ""
    rows[2]["planned_bottle_code"] = first
    data = _receive_data(lab, shipment, expected, rows)
    change_reason = "Used the collector from the signed custody record."
    data.update(
        collection_time_confirmed="on",
        collector_name="Collector named on the form",
        declaration_change_reason=change_reason,
    )
    response = client.post(url, data, headers={"X-VR-Form": "1"})
    detail = reverse("commercial:submission-detail", args=[shipment.pk])
    assert response.status_code == 204 and response["HX-Redirect"] == detail
    assert response["Permissions-Policy"] == DEFAULT_PERMISSIONS_POLICY
    already_received = client.get(url)
    assert already_received.status_code == 302
    assert already_received["Permissions-Policy"] == DEFAULT_PERMISSIONS_POLICY
    sample = Sample.objects.get()
    labels = dict(sample.containers.values_list("description", "label"))
    assert len(labels) == 3
    links = AuditEvent.objects.get(action="submission.sample_received").after[
        "planned_bottle_links"
    ]
    assert links == [
        {"planned_code": second, "lab_label": labels[rows[0]["description"]]},
        {"planned_code": first, "lab_label": labels[rows[2]["description"]]},
    ]

    response = client.get(detail)
    event_html = response.content.split(b"Submission sample received", 1)[1].split(
        b'class="vr-history-item"', 1
    )[0]
    assert b"Planned bottle links" in event_html
    assert b"Collection time confirmed" in event_html
    assert change_reason.encode() in event_html
    for link in links:
        assert (
            f"{link['planned_code']}</span> linked to lab label "
            f'<span class="vr-id">{link["lab_label"]}'.encode()
        ) in event_html
    assert labels[rows[1]["description"]].encode() not in event_html


def test_legacy_expected_receipt_and_regular_intake_show_no_bottle_code_field(
    client, lab, monkeypatch
):
    declaration_data = submissions.declaration_data

    def legacy_data(submission):
        data = declaration_data(submission)
        del data["samples"][0]["containers"][0]["bottle_codes"]
        return data

    monkeypatch.setattr(submissions, "declaration_data", legacy_data)
    shipment = accepted(lab)
    expected = shipment.samples.get()
    ordinary_order = create_order(
        actor=lab["custodian"], project=lab["a"]["project"], coc_reference="LOCAL-ONLY"
    )
    client.force_login(lab["custodian"])
    url = _receive_url(shipment, expected)
    for form_url in (url, reverse("receipt:order-add-sample", args=[ordinary_order.pk])):
        response = client.get(form_url)
        assert response.status_code == 200
        assert response["Permissions-Policy"] == DEFAULT_PERMISSIONS_POLICY
        assert b'id="accepted-bottle-plan"' not in response.content
        assert b"planned_bottle_code" not in response.content
        assert b"data-receipt-camera-start" not in response.content

    code = f"PLN-{shipment.pk}-{expected.pk}-01"
    bottle = {"description": "250 mL plastic (HDPE)", "condition": "Intact"}
    refused = client.post(
        url, _receive_data(lab, shipment, expected, [{**bottle, "planned_bottle_code": code}])
    )
    assert refused.status_code == 200
    assert b"The accepted declaration has no planned bottle codes." in refused.content
    assert not Sample.objects.exists()

    response = client.post(
        url,
        _receive_data(
            lab, shipment, expected, [bottle, {"planned_bottle_code": code, "DELETE": "on"}]
        ),
    )
    assert response.status_code == 302
    assert Sample.objects.get().containers.count() == 1
    response = client.get(reverse("commercial:submission-detail", args=[shipment.pk]))
    assert b"Submission sample received" in response.content
    assert b"<div>Planned bottle links</div>" not in response.content
