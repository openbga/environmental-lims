import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone

from commercial import submissions
from commercial.models import Submission
from core.models import AuditEvent
from receipt.models import Container, CustodyEvent, Order, Sample

from .conftest import CONTAINERS, sample_data

pytestmark = pytest.mark.django_db


def draft(lab, key="a", *, declared_seal_numbers=""):
    return submissions.create_submission(
        actor=lab[key]["user"],
        token=uuid.uuid4(),
        project=lab[key]["project"],
        coc_reference="COC-2026-0412",
        carrier="Courier 1Z-TEST",
        cooler_count=2,
        declared_seal_numbers=declared_seal_numbers,
    )


def current(submission):
    return Submission.objects.get(pk=submission.pk).revision


def add_sample(lab, submission, tests=("lead",), key="a", **overrides):
    return submissions.save_sample(
        actor=lab[key]["user"],
        submission_id=submission.pk,
        expected_revision=current(submission),
        tests=[lab["tests"][t] for t in tests],
        containers=CONTAINERS,
        **sample_data(lab, **overrides),
    )


def submit(lab, submission, key="a"):
    submission.refresh_from_db()
    return submissions.submit_submission(
        actor=lab[key]["user"], submission_id=submission.pk, expected_revision=submission.revision
    )


def test_clients_only_touch_their_own_submissions_and_staff_not_at_all(lab):
    sub = draft(lab)
    other = lab["b"]["user"]
    with pytest.raises(PermissionDenied):
        add_sample(lab, sub, key="b")
    with pytest.raises(PermissionDenied):
        submissions.submit_submission(actor=other, submission_id=sub.pk, expected_revision=1)
    with pytest.raises(PermissionDenied):  # another client's project
        submissions.create_submission(
            actor=other, token=uuid.uuid4(), project=lab["a"]["project"], coc_reference="X"
        )
    with pytest.raises(PermissionDenied):
        submissions.create_submission(
            actor=lab["pm"], token=uuid.uuid4(), project=lab["a"]["project"], coc_reference="X"
        )


def test_create_and_submit_are_idempotent(lab):
    token = uuid.uuid4()
    make = lambda: submissions.create_submission(  # noqa: E731
        actor=lab["a"]["user"], token=token, project=lab["a"]["project"], coc_reference="COC-1"
    )
    assert make().pk == make().pk and Submission.objects.count() == 1
    sub = Submission.objects.get()
    add_sample(lab, sub)
    sub.refresh_from_db()
    for _ in range(2):  # double click
        submissions.submit_submission(
            actor=lab["a"]["user"], submission_id=sub.pk, expected_revision=sub.revision
        )
    assert sub.snapshots.count() == 1
    assert AuditEvent.objects.filter(action="submission.submitted").count() == 1


def test_submitted_snapshot_is_frozen_and_content_locked(lab):
    sub = draft(lab)
    sample = add_sample(lab, sub)
    with pytest.raises(ValidationError, match="changed"):  # page loaded before the sample was added
        submissions.submit_submission(
            actor=lab["a"]["user"], submission_id=sub.pk, expected_revision=1
        )
    sub = submit(lab, sub)
    snap = sub.snapshots.get()
    assert snap.data["draft_revision"] == sub.revision
    assert snap.data["samples"][0]["tests"][0]["label"].startswith("Lead · SYN-M (1)")
    assert snap.data["samples"][0]["containers"] == [
        {
            "description": "250 mL HDPE",
            "preservation": "HNO3 to pH < 2",
            "quantity": 2,
            "bottle_codes": [f"PLN-{sub.pk}-{sample.pk}-01", f"PLN-{sub.pk}-{sample.pk}-02"],
        }
    ]
    with pytest.raises(ValidationError, match="can no longer be edited"):
        add_sample(lab, sub, client_sample_id="LATE-1")
    # Return, correct, resubmit: version 1 stays exactly as first submitted.
    submissions.return_submission(
        actor=lab["custodian"],
        submission_id=sub.pk,
        snapshot_number=1,
        reason="Add collection time",
    )
    submissions.save_sample(
        actor=lab["a"]["user"],
        submission_id=sub.pk,
        expected_revision=current(sub),
        sample_id=sample.pk,
        tests=[lab["tests"]["lead"], lab["tests"]["copper"]],
        containers=[
            {"description": "1 L amber glass", "preservation": "", "quantity": 1},
            *CONTAINERS,
        ],
        **sample_data(lab, client_sample_id="OF001-0001-FIXED"),
    )
    sub = submit(lab, sub)
    first, second = sub.snapshots.order_by("number")
    assert first.data == snap.data
    assert second.data["draft_revision"] == sub.revision > first.data["draft_revision"]
    assert second.data["samples"][0]["containers"] == [
        {
            "description": "1 L amber glass",
            "preservation": "",
            "quantity": 1,
            "bottle_codes": [f"PLN-{sub.pk}-{sample.pk}-01"],
        },
        {
            **CONTAINERS[0],
            "bottle_codes": [f"PLN-{sub.pk}-{sample.pk}-02", f"PLN-{sub.pk}-{sample.pk}-03"],
        },
    ]
    assert first.data["samples"][0]["client_sample_id"] == "OF001-0001"
    assert second.data["samples"][0]["client_sample_id"] == "OF001-0001-FIXED"
    assert (first.outcome, first.decision_note, second.outcome) == (
        "returned",
        "Add collection time",
        "",
    )


def test_sample_rules(lab):
    sub = draft(lab)
    with pytest.raises(ValidationError, match="match the sample matrix"):
        add_sample(lab, sub, tests=("lead", "soil_lead"))
    with pytest.raises(ValidationError, match="future"):
        add_sample(lab, sub, collected_at=timezone.now() + timedelta(hours=1))
    with pytest.raises(ValidationError, match="start time"):
        add_sample(lab, sub, collection_type="composite")
    add_sample(lab, sub)
    with pytest.raises(ValidationError, match="already"):
        add_sample(lab, sub)
    with pytest.raises(ValidationError, match="Add at least one sample"):
        submissions.submit_submission(
            actor=lab["a"]["user"], submission_id=draft(lab).pk, expected_revision=1
        )


def test_accept_opens_an_order_without_recording_receipt(lab):
    sub = submit(lab, (lambda s: (add_sample(lab, s), s)[1])(draft(lab)))
    with pytest.raises(PermissionDenied):
        submissions.accept_submission(actor=lab["analyst"], submission_id=sub.pk, snapshot_number=1)
    with pytest.raises(PermissionDenied):
        submissions.accept_submission(
            actor=lab["a"]["user"], submission_id=sub.pk, snapshot_number=1
        )
    for _ in range(2):  # retried request
        submissions.accept_submission(actor=lab["pm"], submission_id=sub.pk, snapshot_number=1)
    sub.refresh_from_db()
    assert sub.status == "accepted" and sub.order.coc_reference == "COC-2026-0412"
    assert sub.order.project == lab["a"]["project"] and sub.order.created_by == lab["pm"]
    assert Order.objects.count() == 1 and Sample.objects.count() == 0
    snap = sub.snapshots.get()
    assert (snap.outcome, snap.decided_by) == ("accepted", lab["pm"])
    with pytest.raises(ValidationError, match="not awaiting"):
        submissions.return_submission(
            actor=lab["pm"], submission_id=sub.pk, snapshot_number=1, reason="late"
        )


def test_review_refuses_a_version_the_reviewer_did_not_see(lab):
    sub = submit(lab, (lambda s: (add_sample(lab, s), s)[1])(draft(lab)))
    with pytest.raises(ValidationError, match="correct"):
        submissions.return_submission(
            actor=lab["pm"], submission_id=sub.pk, snapshot_number=1, reason=" "
        )
    submissions.return_submission(
        actor=lab["pm"], submission_id=sub.pk, snapshot_number=1, reason="Fix"
    )
    submit(lab, sub)
    with pytest.raises(ValidationError, match="resubmitted"):
        submissions.accept_submission(actor=lab["pm"], submission_id=sub.pk, snapshot_number=1)


def receipt_data(lab, **overrides):
    received = timezone.now() - timedelta(minutes=5)
    data = dict(
        matrix="water",
        collection_type="grab",
        collection_started_at=None,
        client_sample_id="OF001-0001",
        collector_name="Lab-verified collector",
        declaration_change_reason="Checked collector and collection time against the signed sheet.",
        collection_location="Outfall 001 sampling port",
        collected_at=timezone.now() - timedelta(hours=3),
        received_at=received,
        cooler_temperature=Decimal("5.4"),
        cooler_temperature_original="5.4",
        temperature_instrument="IR-12",
        seal_condition="Intact",
        preservation_check="pH < 2 verified",
        discrepancy="",
        disposition="proceed",
        disposition_note="",
        current_location="Walk-in cooler 1",
        tests=[lab["tests"]["lead"]],
        containers=[{"description": "250 mL HDPE", "condition": "Intact", "preservation": ""}],
        relinquished_by="Courier driver",
    )
    data.update(overrides)
    return data


def accepted(lab):
    sub = submit(lab, (lambda s: (add_sample(lab, s), s)[1])(draft(lab)))
    submissions.accept_submission(actor=lab["pm"], submission_id=sub.pk, snapshot_number=1)
    sub.refresh_from_db()
    return sub


def test_receipt_does_not_invent_seal_numbers_for_legacy_declaration(client, lab, monkeypatch):
    snapshot_data = submissions.declaration_data

    def legacy_data(submission):
        data = snapshot_data(submission)
        del data["declared_seal_numbers"]
        return data

    monkeypatch.setattr(submissions, "declaration_data", legacy_data)
    sub = accepted(lab)
    Submission.objects.filter(pk=sub.pk).update(declared_seal_numbers="LIVE-ONLY-SEAL")
    client.force_login(lab["custodian"])
    url = reverse("commercial:submission-receive", args=[sub.pk, sub.samples.get().pk])
    response = client.get(url)

    assert response.status_code == 200
    assert response.context["declared_seal_numbers"] == ""
    assert b"LIVE-ONLY-SEAL" not in response.content


def test_physical_receipt_uses_receiver_entries_and_links_once(lab):
    sub = accepted(lab)
    expected = sub.samples.get()
    initial, rows = submissions.prefill_receipt(expected)
    assert initial["collector_name"] == "J. Sampler" and "received_at" not in initial
    assert [r["description"] for r in rows] == ["250 mL HDPE"] * 2  # two bottles, condition unset
    assert all("planned_bottle_code" not in row for row in rows)
    with pytest.raises(PermissionDenied):
        submissions.receive_expected_sample(
            actor=lab["analyst"],
            submission_sample_id=expected.pk,
            expected_revision=sub.order.revision,
            **receipt_data(lab),
        )
    sample = submissions.receive_expected_sample(
        actor=lab["custodian"],
        submission_sample_id=expected.pk,
        expected_revision=sub.order.revision,
        **receipt_data(lab),
    )
    expected.refresh_from_db()
    assert expected.sample == sample and sample.order == sub.order
    assert sample.received_by == lab["custodian"] and sample.cooler_temperature == Decimal("5.4")
    assert sample.collector_name == "Lab-verified collector"  # the receiver's entry, not the claim
    sub.order.refresh_from_db()
    with pytest.raises(ValidationError, match="already been received"):
        submissions.receive_expected_sample(
            actor=lab["custodian"],
            submission_sample_id=expected.pk,
            expected_revision=sub.order.revision,
            **receipt_data(lab),
        )
    assert Sample.objects.count() == 1


def test_scanned_codes_link_only_the_entered_physical_rows_to_their_assigned_labels(lab):
    sub = accepted(lab)
    expected = sub.samples.get()
    snapshot = sub.snapshots.get()
    before_receipt = snapshot.data
    first, second = before_receipt["samples"][0]["containers"][0]["bottle_codes"]
    expected.containers.update(quantity=1)  # The accepted second bottle is still eligible.
    sample = submissions.receive_expected_sample(
        actor=lab["custodian"],
        submission_sample_id=expected.pk,
        expected_revision=sub.order.revision,
        **receipt_data(
            lab,
            containers=[
                {"description": "Glass", "condition": "Good", "planned_bottle_code": second},
                {"description": "Unlabelled", "condition": "Good"},
                {"description": "Extra", "condition": "Good", "planned_bottle_code": "  "},
                {
                    "description": "HDPE",
                    "condition": "Dented",
                    "planned_bottle_code": f"  {first.lower()} ",
                },
            ],
        ),
    )
    event = AuditEvent.objects.get(action="submission.sample_received", object_id=str(sub.pk))
    assert event.actor == lab["custodian"]
    assert event.after["snapshot"] == snapshot.number
    assert event.after["planned_bottle_links"] == [
        {"planned_code": second, "lab_label": sample.containers.get(description="Glass").label},
        {"planned_code": first, "lab_label": sample.containers.get(description="HDPE").label},
    ]
    assert sample.containers.count() == 4
    snapshot.refresh_from_db()
    assert snapshot.data == before_receipt


def test_invalid_bottle_codes_leave_the_receipt_and_order_untouched(lab):
    sub = draft(lab)
    expected = add_sample(lab, sub)
    other = add_sample(lab, sub, client_sample_id="SECOND")
    submit(lab, sub)
    sub = submissions.accept_submission(actor=lab["pm"], submission_id=sub.pk, snapshot_number=1)
    codes = {
        row["id"]: row["containers"][0]["bottle_codes"][0]
        for row in sub.snapshots.get().data["samples"]
    }
    order_revision = sub.order.revision
    bottle = {"description": "HDPE", "condition": "Good"}
    for invalid, message in (
        (codes[other.pk], "accepted declaration"),
        (codes[expected.pk].removesuffix("01") + "1", "accepted declaration"),
        (f"  {codes[expected.pk].lower()}  ", "already entered"),
    ):
        with pytest.raises(ValidationError, match=message):
            submissions.receive_expected_sample(
                actor=lab["custodian"],
                submission_sample_id=expected.pk,
                expected_revision=order_revision,
                **receipt_data(
                    lab,
                    containers=[
                        {**bottle, "planned_bottle_code": codes[expected.pk]},
                        {**bottle, "planned_bottle_code": invalid},
                    ],
                ),
            )
        sub.order.refresh_from_db()
        expected.refresh_from_db()
        assert sub.order.revision == order_revision and expected.sample_id is None
        assert not Sample.objects.exists() and not Container.objects.exists()
        assert not CustodyEvent.objects.exists()
        assert not AuditEvent.objects.filter(
            action__in=("sample.received", "submission.sample_received")
        ).exists()


def test_legacy_snapshot_without_bottle_codes_allows_only_unlinked_receipt(lab, monkeypatch):
    declaration_data = submissions.declaration_data

    def legacy_data(submission):
        data = declaration_data(submission)
        del data["samples"][0]["containers"][0]["bottle_codes"]
        return data

    monkeypatch.setattr(submissions, "declaration_data", legacy_data)
    sub = accepted(lab)
    expected = sub.samples.get()
    receipt = dict(
        actor=lab["custodian"],
        submission_sample_id=expected.pk,
        expected_revision=sub.order.revision,
    )
    data = receipt_data(lab)
    data["containers"][0]["planned_bottle_code"] = f"PLN-{sub.pk}-{expected.pk}-01"
    with pytest.raises(ValidationError, match="accepted declaration"):
        submissions.receive_expected_sample(**receipt, **data)
    del data["containers"][0]["planned_bottle_code"]
    sample = submissions.receive_expected_sample(**receipt, **data)
    assert sample.containers.count() == 1
    assert (
        AuditEvent.objects.get(action="submission.sample_received").after["planned_bottle_links"]
        == []
    )


@pytest.mark.parametrize("legacy", [False, True])
def test_changed_collection_facts_require_an_attributed_reason_in_the_receipt_transaction(
    lab, legacy, monkeypatch
):
    sub = draft(lab)
    declared_end = datetime.fromisoformat("2020-11-01T01:30:00.123456-05:00")
    expected = add_sample(
        lab,
        sub,
        source_type="groundwater",
        sample_type="field_duplicate",
        collection_type="composite",
        collection_started_at=declared_end.astimezone(UTC) - timedelta(hours=2),
        collected_at=declared_end,
    )
    if legacy:
        # Recreate the stored representation before source and sample type had stable keys.
        snapshot_data = submissions.declaration_data

        def legacy_data(submission):
            data = snapshot_data(submission)
            sample = data["samples"][0]
            del sample["source_type"], sample["sample_type"], sample["collection_type_label"]
            return data

        monkeypatch.setattr(submissions, "declaration_data", legacy_data)
    submit(lab, sub)
    submissions.return_submission(
        actor=lab["pm"], submission_id=sub.pk, snapshot_number=1, reason="Confirm the declaration."
    )
    submit(lab, sub)
    sub = submissions.accept_submission(actor=lab["pm"], submission_id=sub.pk, snapshot_number=2)
    accepted = sub.snapshots.get(number=2)
    original = accepted.data
    data = receipt_data(
        lab,
        client_sample_id="REVISED-001",
        matrix="soil",
        source_type="",
        sample_type="sample",
        collection_type="grab",
        collection_started_at=None,
        # The same wall-clock time one hour earlier at the fall DST transition.
        collected_at=datetime.fromisoformat("2020-11-01T01:30:00.123456-04:00"),
        collection_location="Synthetic soil plot",
        tests=[lab["tests"]["soil_lead"]],
        disposition_note="Shipment inspected.",
        declaration_change_reason="  ",
    )
    receipt = dict(
        actor=lab["custodian"],
        submission_sample_id=expected.pk,
        expected_revision=sub.order.revision,
    )
    with pytest.raises(ValidationError) as error:
        submissions.receive_expected_sample(**receipt, **data)
    message = error.value.message_dict["declaration_change_reason"][0]
    assert "Client sample ID" in message and "Sample source" in message
    assert "Composite started at" in message and "Collected / composite ended at" in message
    sub.order.refresh_from_db()
    expected.refresh_from_db()
    assert sub.order.revision == receipt["expected_revision"] and expected.sample_id is None
    assert not Sample.objects.exists() and not CustodyEvent.objects.exists()
    assert not AuditEvent.objects.filter(
        action__in=("sample.received", "submission.sample_received")
    ).exists()

    data["declaration_change_reason"] = "  Reconciled with the signed field record.  "
    sample = submissions.receive_expected_sample(**receipt, **data)
    event = AuditEvent.objects.get(action="submission.sample_received", object_id=str(sub.pk))
    assert (
        event.actor == lab["custodian"]
        and event.reason == "Reconciled with the signed field record."
    )
    assert event.after["sample_id"] == str(sample.pk) and event.after["snapshot"] == 2
    diffs = {d["field"]: (d["declared"], d["received"]) for d in event.after["declaration_changes"]}
    assert set(diffs) == {
        "client_sample_id",
        "matrix",
        "source_type",
        "sample_type",
        "collection_type",
        "collection_started_at",
        "collected_at",
        "collector_name",
        "collection_location",
    }
    assert diffs["client_sample_id"] == ("OF001-0001", "REVISED-001")
    assert diffs["source_type"] == ("Groundwater", "")
    assert diffs["sample_type"] == ("Field duplicate", "Field sample")
    assert diffs["matrix"] == ("Water", "Soil") and diffs["collection_type"] == (
        "Composite",
        "Grab",
    )
    assert diffs["collection_started_at"][1] == ""
    assert datetime.fromisoformat(diffs["collected_at"][0]) == declared_end
    assert datetime.fromisoformat(diffs["collected_at"][1]) == sample.collected_at
    accepted.refresh_from_db()
    assert accepted.data == original
    assert sample.disposition_note == "Shipment inspected." and sample.discrepancy == ""


def test_equivalent_instants_and_completing_missing_facts_allow_receipt(lab):
    sub = draft(lab)
    started = datetime.fromisoformat("2020-11-01T01:30:00.123456-04:00")
    ended = datetime.fromisoformat("2020-11-01T01:30:00.123456-05:00")
    expected = add_sample(
        lab, sub, collection_type="composite", collection_started_at=started, collected_at=ended
    )
    submit(lab, sub)
    sub = submissions.accept_submission(actor=lab["pm"], submission_id=sub.pk, snapshot_number=1)
    sample = submissions.receive_expected_sample(
        actor=lab["custodian"],
        submission_sample_id=expected.pk,
        expected_revision=sub.order.revision,
        **receipt_data(
            lab,
            source_type="surface_water",
            collection_type="composite",
            collection_started_at=started.astimezone(UTC),
            collected_at=ended.astimezone(UTC),
            collector_name=expected.collector_name,
            declaration_change_reason="",
        ),
    )
    event = AuditEvent.objects.get(action="submission.sample_received")
    assert event.after["declaration_changes"] == [] and event.reason == ""
    assert sample.source_type == "surface_water"
    assert sample.collected_at == ended and sample.collection_started_at == started


def test_receipt_is_refused_before_acceptance_and_on_stale_order(lab):
    sub = submit(lab, (lambda s: (add_sample(lab, s), s)[1])(draft(lab)))
    expected = sub.samples.get()
    with pytest.raises(ValidationError, match="not been accepted"):
        submissions.receive_expected_sample(
            actor=lab["custodian"],
            submission_sample_id=expected.pk,
            expected_revision=1,
            **receipt_data(lab),
        )
    submissions.accept_submission(actor=lab["pm"], submission_id=sub.pk, snapshot_number=1)
    with pytest.raises(ValidationError, match="Order changed"):
        submissions.receive_expected_sample(
            actor=lab["custodian"],
            submission_sample_id=expected.pk,
            expected_revision=99,
            **receipt_data(lab),
        )
    assert Sample.objects.count() == 0


def test_planned_labels_say_planned_and_never_use_lab_identifiers(lab):
    from commercial.labels import planned_labels

    sub = submit(lab, (lambda s: (add_sample(lab, s), s)[1])(draft(lab)))
    labels = planned_labels(sub)
    assert len(labels) == 2  # one sample, two declared bottles
    for label in labels:
        assert label.heading.startswith("PLANNED") and label.code.startswith("PLN-")
        assert "Not received" in label.detail and not label.code.startswith("VR-")
        assert len(label.code) <= 40
    assert len({label.code for label in labels}) == 2
    assert not Sample.objects.exists()


def test_declared_shipment_and_sample_designation_carry_into_intake(lab):
    sub = draft(lab)
    with pytest.raises(ValidationError, match="belongs to the sample matrix"):
        add_sample(lab, sub, source_type="sludge")
    add_sample(
        lab,
        sub,
        source_type="groundwater",
        sample_type="field_duplicate",
        field_notes="Synthetic: slight sheen.",
    )
    submit(lab, sub)
    declared = sub.snapshots.get().data["samples"][0]
    assert (declared["source_label"], declared["sample_type_label"]) == (
        "Groundwater",
        "Field duplicate",
    )
    submissions.accept_submission(actor=lab["pm"], submission_id=sub.pk, snapshot_number=1)
    sub.refresh_from_db()
    # The order opens with what the client declared about the shipment; intake can edit it.
    assert (sub.order.carrier_tracking, sub.order.cooler_count) == ("Courier 1Z-TEST", 2)
    initial, _ = submissions.prefill_receipt(sub.samples.get())
    assert (initial["source_type"], initial["sample_type"], initial["remarks"]) == (
        "groundwater",
        "field_duplicate",
        "Synthetic: slight sheen.",
    )
