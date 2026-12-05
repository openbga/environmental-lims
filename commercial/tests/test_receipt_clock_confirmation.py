from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from django.core.exceptions import PermissionDenied, ValidationError

from commercial import field_devices, submissions
from commercial.models import FieldCollectionDelivery
from core.audit import record_event
from core.models import AuditEvent
from receipt.models import CustodyEvent, Sample

from .conftest import CONTAINERS, sample_data
from .test_submissions import add_sample, current, draft, receipt_data, submit

pytestmark = pytest.mark.django_db
COLLECTED = datetime(2025, 11, 2, 6, 30, tzinfo=UTC)
STARTED = COLLECTED - timedelta(hours=1)
CHECKED_MS = 1_762_065_000_000


def clock_check(offset_ms=360_000, elapsed_ms=24):
    return {
        "server_now": CHECKED_MS,
        "sent_ms": CHECKED_MS + offset_ms,
        "received_ms": CHECKED_MS + offset_ms + elapsed_ms,
        "elapsed_ms": elapsed_ms,
        "low_ms": offset_ms - 100,
        "high_ms": offset_ms + elapsed_ms + 100,
    }


def field_collection(lab, expected, *, check=None, start=None, dispatch=None):
    actor = lab["a"]["user"]
    device = field_devices.register_device(actor=actor, browser_id=uuid4(), name="Field tablet")
    delivery_id = uuid4()
    assert (
        field_devices.deliver_collection(
            actor=actor,
            browser_id=device.browser_id,
            delivery_id=delivery_id,
            submission_id=expected.submission_id,
            sample_id=expected.pk,
            expected_revision=current(expected.submission),
            collection_started_at=start,
            collected_at=COLLECTED,
            collector_name=expected.collector_name,
            collection_location=expected.collection_location,
            time_zone="America/New_York",
            collection_clock_check=check,
            delivery_clock=dispatch,
        )
        == "recorded"
    )
    expected.refresh_from_db()
    return FieldCollectionDelivery.objects.get(delivery_id=delivery_id)


def accept(lab, shipment, *, version=1):
    submit(lab, shipment)
    return submissions.accept_submission(
        actor=lab["pm"], submission_id=shipment.pk, snapshot_number=version
    )


def confirmation(lab, shipment, expected):
    return submissions.receipt_clock_confirmation(
        actor=lab["custodian"], submission=shipment, expected=expected
    )


def receive(lab, shipment, expected, **overrides):
    actor = overrides.pop("actor", lab["custodian"])
    return submissions.receive_expected_sample(
        actor=actor,
        submission_sample_id=expected.pk,
        expected_revision=shipment.order.revision,
        **receipt_data(
            lab,
            client_sample_id=expected.client_sample_id,
            collector_name=expected.collector_name,
            collection_location=expected.collection_location,
            **{
                "collection_type": expected.collection_type,
                "collection_started_at": expected.collection_started_at,
                "collected_at": expected.collected_at,
                "declaration_change_reason": "",
                **overrides,
            },
        ),
    )


@pytest.mark.parametrize(
    ("offset_ms", "threshold", "required"),
    [
        (300_101, 5, True),
        (300_100, 5, False),
        (300_099, 5, False),
        (-300_125, 5, True),
        (-300_124, 5, False),
        (-300_123, 5, False),
        (101, 0, True),
        (-125, 0, True),
        (100, 0, False),
        (-124, 0, False),
        (-12, 0, False),
        (360_000, 10, False),
    ],
)
def test_only_a_range_wholly_beyond_the_configured_limit_counts(
    lab, settings, offset_ms, threshold, required
):
    settings.FIELD_CLOCK_CONFIRMATION_MINUTES = threshold
    shipment = draft(lab)
    expected = add_sample(lab, shipment, collected_at=None)
    check = clock_check(offset_ms)
    delivery = field_collection(lab, expected, check=check)
    shipment = accept(lab, shipment)
    assert confirmation(lab, shipment, expected) == (
        {
            "source_event_id": str(delivery.event_id),
            "threshold_minutes": threshold,
            "clock_check": check,
        }
        if required
        else None
    )


@pytest.mark.parametrize("corrected_end", [COLLECTED, COLLECTED - timedelta(minutes=2)])
def test_custodian_confirmation_is_attributed_without_adjusting_receipt_times(lab, corrected_end):
    shipment = draft(lab)
    expected = add_sample(lab, shipment, collected_at=None, collection_type="composite")
    delivery = field_collection(lab, expected, check=clock_check(), start=STARTED)
    shipment = accept(lab, shipment)
    snapshot = shipment.snapshots.get()
    before_receipt = snapshot.data
    assert confirmation(lab, shipment, expected)["source_event_id"] == str(delivery.event_id)

    for actor in (lab["b"]["user"], lab["analyst"]):
        with pytest.raises(PermissionDenied):
            submissions.receipt_clock_confirmation(
                actor=actor, submission=shipment, expected=expected
            )
        with pytest.raises(PermissionDenied):
            receive(lab, shipment, expected, actor=actor, collection_time_confirmed=True)

    order_revision = shipment.order.revision
    for unconfirmed in (False, "true"):
        with pytest.raises(ValidationError) as exc:
            receive(
                lab,
                shipment,
                expected,
                collection_time_confirmed=unconfirmed,
                declaration_change_reason="Checked the signed sheet.",
            )
        assert "collection_time_confirmed" in exc.value.message_dict

    if corrected_end != COLLECTED:
        with pytest.raises(ValidationError) as exc:
            receive(
                lab, shipment, expected, collection_time_confirmed=True, collected_at=corrected_end
            )
        assert "declaration_change_reason" in exc.value.message_dict

    shipment.order.refresh_from_db()
    expected.refresh_from_db()
    assert expected.sample_id is None and shipment.order.revision == order_revision
    assert not Sample.objects.exists() and not CustodyEvent.objects.exists()
    assert not AuditEvent.objects.filter(
        action__in=["sample.received", "submission.sample_received"]
    ).exists()

    reason = "Checked the signed sheet." if corrected_end != COLLECTED else ""
    evidence = confirmation(lab, shipment, expected)
    sample = receive(
        lab,
        shipment,
        expected,
        collection_time_confirmed=True,
        collected_at=corrected_end,
        declaration_change_reason=reason,
    )
    event = AuditEvent.objects.get(action="submission.sample_received")
    assert event.actor == lab["custodian"] and event.reason == reason
    assert event.after["snapshot"] == snapshot.number
    assert event.after["sample_id"] == str(sample.pk)
    assert event.after["collection_time_confirmation"] == evidence
    assert (sample.collection_started_at, sample.collected_at) == (STARTED, corrected_end)
    assert len(event.after["declaration_changes"]) == (1 if reason else 0)
    snapshot.refresh_from_db()
    expected.refresh_from_db()
    assert snapshot.data == before_receipt and expected.collected_at == COLLECTED
    assert confirmation(lab, shipment, expected) is None


@pytest.mark.parametrize(
    "invalid_check",
    [
        {"low_ms": 500_001},
        {"high_ms": 299_999},
        {"elapsed_ms": True},
        {"sent_ms": "1762065360000"},
        {"server_now": 10**20},
        {"received_ms": None},
    ],
)
def test_malformed_connected_evidence_does_not_require_confirmation(lab, invalid_check):
    shipment = draft(lab)
    expected = add_sample(lab, shipment, collected_at=None)
    field_collection(lab, expected, check={**clock_check(), **invalid_check})
    shipment = accept(lab, shipment)
    assert confirmation(lab, shipment, expected) is None
    receive(lab, shipment, expected)
    assert (
        "collection_time_confirmation"
        not in AuditEvent.objects.get(action="submission.sample_received").after
    )


def test_dispatch_clock_and_a_siblings_connected_check_do_not_apply(lab):
    shipment = draft(lab)
    checked = add_sample(lab, shipment, collected_at=None)
    expected = add_sample(lab, shipment, client_sample_id="Unchecked sample", collected_at=None)
    field_collection(lab, checked, check=clock_check())
    field_collection(
        lab,
        expected,
        dispatch={
            "device_sent_at": "2025-11-02T06:42:00.000Z",
            "device_utc_offset_minutes": 0,
            "server_received_at": "2025-11-02T06:30:00.000Z",
            "difference_ms": 720_000,
        },
    )
    shipment = accept(lab, shipment)
    assert confirmation(lab, shipment, checked)
    assert confirmation(lab, shipment, expected) is None
    receive(lab, shipment, expected, collection_time_confirmed=True)
    assert (
        "collection_time_confirmation"
        not in AuditEvent.objects.get(action="submission.sample_received").after
    )


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (STARTED - timedelta(hours=1), COLLECTED),
        (STARTED, COLLECTED + timedelta(hours=1)),
    ],
)
def test_accepting_a_revised_declaration_requires_both_composite_instants_to_match(lab, start, end):
    shipment = draft(lab)
    expected = add_sample(lab, shipment, collected_at=None, collection_type="composite")
    field_collection(lab, expected, check=clock_check(), start=STARTED)
    submit(lab, shipment)
    submissions.return_submission(
        actor=lab["pm"], submission_id=shipment.pk, snapshot_number=1, reason="Review field times."
    )
    submissions.save_sample(
        actor=lab["a"]["user"],
        submission_id=shipment.pk,
        expected_revision=current(shipment),
        sample_id=expected.pk,
        tests=[lab["tests"]["lead"]],
        containers=CONTAINERS,
        **sample_data(
            lab,
            collection_type="composite",
            collection_started_at=start,
            collected_at=end,
        ),
    )
    shipment = accept(lab, shipment, version=2)
    expected.refresh_from_db()
    assert confirmation(lab, shipment, expected) is None
    assert receive(lab, shipment, expected).collected_at == end


def test_already_accepted_version_ignores_later_same_sample_clock_evidence(lab):
    shipment = draft(lab)
    expected = add_sample(lab, shipment, collected_at=None)
    original = field_collection(lab, expected, check=clock_check())
    shipment = accept(lab, shipment)
    # Simulate a later recorded check with the same sample and times. A matching instant
    # alone cannot associate it with the already submitted version.
    later_id = uuid4()
    later_event = record_event(
        actor=lab["a"]["user"],
        action="submission.sample_collected",
        obj=shipment,
        after={
            **original.event.after,
            "delivery_id": str(later_id),
            "revision": shipment.revision + 1,
            "collection_clock_check": clock_check(0),
        },
    )
    FieldCollectionDelivery.objects.create(
        device=original.device, delivery_id=later_id, event=later_event
    )
    assert confirmation(lab, shipment, expected)["source_event_id"] == str(original.event_id)


def test_latest_field_collection_is_used_even_if_an_older_one_supplied_a_clock_check(lab):
    shipment = draft(lab)
    expected = add_sample(lab, shipment, collected_at=None)
    field_collection(lab, expected, check=clock_check())
    submissions.save_sample(
        actor=lab["a"]["user"],
        submission_id=shipment.pk,
        expected_revision=current(shipment),
        sample_id=expected.pk,
        tests=[lab["tests"]["lead"]],
        containers=CONTAINERS,
        **sample_data(lab, collected_at=None),
    )
    field_collection(lab, expected)
    shipment = accept(lab, shipment)
    assert confirmation(lab, shipment, expected) is None
    receive(lab, shipment, expected)
