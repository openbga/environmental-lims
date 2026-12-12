from uuid import uuid4

import pytest
from django.core.exceptions import PermissionDenied, ValidationError

from accounts.models import User
from commercial import field_devices, field_dispatch, submissions
from commercial.field_collection_access import collection_scope
from commercial.models import Submission
from core.models import AuditEvent
from receipt import corrections
from receipt import services as receipt_services
from receipt.models import CustodyEvent, Sample

from .conftest import make_user
from .test_concurrency import race
from .test_field_shipment_submission import register
from .test_submissions import accepted, add_sample, draft, receipt_data, submit

pytestmark = pytest.mark.django_db


def dispatch(submission, sampler, device, **changes):
    snapshot = submission.snapshots.get(outcome="accepted")
    codes = snapshot.data["samples"][0]["containers"][0]["bottle_codes"]
    return field_dispatch.record_dispatch(
        **{
            "actor": sampler,
            "browser_id": device.browser_id,
            "submission_id": submission.pk,
            "snapshot_number": snapshot.number,
            "bottle_codes": codes,
            "carrier": "Example Carrier",
            "tracking": "000ab-12",
            "condition": "Upright, caps intact",
            "seal_numbers": "000A\n000B",
            **changes,
        }
    )


def deliver(submission, sampler, device, delivery_id, **changes):
    snapshot = submission.snapshots.get(outcome="accepted")
    return field_dispatch.deliver_dispatch(
        **{
            "actor": sampler,
            "browser_id": device.browser_id,
            "scope": collection_scope(device),
            "submission_id": submission.pk,
            "snapshot_number": snapshot.number,
            "delivery_id": str(delivery_id),
            "handed_over_at": "2026-01-02T03:04:05.678Z",
            "offset_minutes": 345,
            "bottle_codes": snapshot.data["samples"][0]["containers"][0]["bottle_codes"],
            "carrier": "Example Carrier",
            "tracking": "000ab-12",
            "condition": "Upright, caps intact",
            "seal_numbers": "000A\n000B",
            **changes,
        }
    )


def receive(lab, submission, sample_id):
    return submissions.receive_expected_sample(
        actor=lab["custodian"],
        submission_sample_id=sample_id,
        expected_revision=submission.order.revision,
        **receipt_data(lab),
    )


def test_partial_dispatch_preserves_version_attribution_and_each_bottles_first_handover(lab):
    submission = accepted(lab)
    snapshot = submission.snapshots.get()
    sample = snapshot.data["samples"][0]
    container = sample["containers"][0]
    first, second = container["bottle_codes"]
    assert list(field_dispatch.dispatch_choices(submission, snapshot)) == [
        (code, f"{code} · {sample['client_sample_id']} · 250 mL HDPE · HNO3 to pH < 2")
        for code in [first, second]
    ]
    # A sampler working for this client can relinquish bottles collected by a colleague.
    actor = make_user("dispatch_sampler", client=lab["a"]["client"])
    actor.first_name = "Field"
    actor.last_name = "Sampler"
    actor.save()
    device = register(actor)
    event = dispatch(submission, actor, device, bottle_codes=[second])
    assert event.actor == actor
    assert event.occurred_at >= snapshot.decided_at
    assert event.after == {
        "snapshot": 1,
        "snapshot_id": str(snapshot.pk),
        "sampler_name": "Field Sampler",
        "sampler_id": actor.pk,
        "field_device_name": device.name,
        "field_device_id": device.pk,
        "bottle_codes": [second],
        "carrier": "Example Carrier",
        "tracking": "000ab-12",
        "condition": "Upright, caps intact",
        "seal_numbers": "000A\n000B",
    }
    actor.last_name = "Renamed"
    actor.save()
    with pytest.raises(ValidationError, match="unavailable"):
        dispatch(submission, actor, device, bottle_codes=[first, second], tracking="new")
    assert [c for c, _ in field_dispatch.dispatch_choices(submission, snapshot)] == [first]
    last = dispatch(submission, actor, device, bottle_codes=[first], seal_numbers="")
    assert [e.pk for e in field_dispatch.dispatch_events(submission)] == [last.pk, event.pk]
    assert (
        field_dispatch.dispatch_events(submission).get(pk=event.pk).after["sampler_name"]
        == "Field Sampler"
    )
    assert last.after["seal_numbers"] == ""
    assert not list(field_dispatch.dispatch_choices(submission, snapshot))
    assert not Sample.objects.exists() and not CustodyEvent.objects.exists()
    assert submission.snapshots.get().data == snapshot.data


def test_dispatch_uses_only_frozen_collected_bottles_still_awaiting_receipt(lab, monkeypatch):
    submission = draft(lab)
    ready = add_sample(lab, submission)
    add_sample(lab, submission, client_sample_id="UNCOLLECTED", collected_at=None)
    add_sample(lab, submission, client_sample_id="OLDER-PAPER")
    declaration = submissions.declaration_data

    def legacy_declaration(sub):
        data = declaration(sub)
        data["samples"][2]["containers"][0].pop("bottle_codes")
        return data

    monkeypatch.setattr(submissions, "declaration_data", legacy_declaration)
    submit(lab, submission)
    actor = lab["a"]["user"]
    device = register(actor)
    submission.refresh_from_db()
    assert not list(field_dispatch.dispatch_choices(submission, submission.snapshots.get()))
    submission = submissions.accept_submission(
        actor=lab["pm"], submission_id=submission.pk, snapshot_number=1
    )
    snapshot = submission.snapshots.get()
    first, second = snapshot.data["samples"][0]["containers"][0]["bottle_codes"]
    assert [c for c, _ in field_dispatch.dispatch_choices(submission, snapshot)] == [first, second]
    for changes in (
        {"bottle_codes": [first, first]},
        {"bottle_codes": [first, "PLN-99999-99999-01"]},
        {"bottle_codes": [snapshot.data["samples"][1]["containers"][0]["bottle_codes"][0]]},
        {"bottle_codes": []},
        {"snapshot_number": 2},
        {"carrier": "   "},
        {"tracking": ""},
        {"condition": "x" * 161},
        {"seal_numbers": "X\x00Y"},
    ):
        with pytest.raises(ValidationError):
            dispatch(submission, actor, device, **changes)
    received = receive(lab, submission, ready.pk)
    with pytest.raises(ValidationError, match="unavailable"):
        dispatch(submission, actor, device)
    assert not list(field_dispatch.dispatch_choices(submission, snapshot))
    assert not field_dispatch.dispatch_events(submission).exists()
    assert CustodyEvent.objects.filter(sample=received).count() == 1


def test_dispatch_refuses_inactive_changed_or_foreign_registration_and_shipment(lab):
    submission = accepted(lab)
    actor = lab["a"]["user"]
    device = register(actor)
    other = lab["b"]["user"]
    with pytest.raises(Submission.DoesNotExist):
        dispatch(submission, other, register(other))
    for changes in ({"actor": lab["pm"]}, {"actor": other}, {"browser_id": uuid4()}):
        with pytest.raises(PermissionDenied):
            dispatch(submission, actor, device, **changes)
    for values in ({"is_active": False}, {"is_active": True, "client": lab["b"]["client"]}):
        User.objects.filter(pk=actor.pk).update(**values)
        with pytest.raises(PermissionDenied):
            dispatch(submission, actor, device)
    User.objects.filter(pk=actor.pk).update(client=lab["a"]["client"])
    field_devices.revoke_device(actor=lab["pm"], pk=device.pk, reason="Replaced tablet")
    with pytest.raises(PermissionDenied):
        dispatch(submission, actor, device)
    assert not field_dispatch.dispatch_events(submission).exists()


def receive_direct(lab, submission, client_sample_id):
    # The order receipt form can receive an additional sample without selecting an expected one.
    data = receipt_data(lab, client_sample_id=client_sample_id)
    data.pop("declaration_change_reason")
    submission.order.refresh_from_db()
    return receipt_services.receive_order_sample(
        actor=lab["custodian"],
        order_id=submission.order_id,
        expected_revision=submission.order.revision,
        **data,
    )


def test_direct_receipt_matches_current_and_original_ids_only_on_its_own_order(lab):
    submission = draft(lab)
    for name in ("ORIGINAL-ID", "CORRECTED-ID", "OTHER-ORDER"):
        add_sample(lab, submission, client_sample_id=name)
    submit(lab, submission)
    submission = submissions.accept_submission(
        actor=lab["pm"], submission_id=submission.pk, snapshot_number=1
    )
    snapshot = submission.snapshots.get()
    actor = lab["a"]["user"]
    device = register(actor)
    direct = receive_direct(lab, submission, " original-id ")
    corrections.correct_sample(
        actor=lab["custodian"],
        sample_id=direct.pk,
        expected_revision=direct.revision,
        section="identity",
        reason="Checked field sheet",
        client_sample_id="corrected-id",
    )
    receive_direct(lab, submission, "EXTRA-SAMPLE")
    other = accepted(lab)
    receive_direct(lab, other, "OTHER-ORDER")
    _, _, remaining = snapshot.data["samples"]
    remaining_codes = remaining["containers"][0]["bottle_codes"]
    assert [
        code for code, _ in field_dispatch.dispatch_choices(submission, snapshot)
    ] == remaining_codes
    with pytest.raises(ValidationError, match="unavailable"):
        dispatch(submission, actor, device)
    dispatch(submission, actor, device, bottle_codes=remaining_codes)
    assert not submission.samples.filter(sample__isnull=False).exists()


def test_explicit_expected_sample_link_takes_precedence_over_received_name(lab):
    submission = draft(lab)
    first = add_sample(lab, submission, client_sample_id="FIRST")
    add_sample(lab, submission, client_sample_id="OF001-0001")
    submit(lab, submission)
    submission = submissions.accept_submission(
        actor=lab["pm"], submission_id=submission.pk, snapshot_number=1
    )
    snapshot = submission.snapshots.get()
    # Staff receive FIRST using the second declared ID, with a reason. The explicit link
    # identifies which sample was received; matching text alone cannot receive its sibling.
    receive(lab, submission, first.pk)
    remaining_codes = snapshot.data["samples"][1]["containers"][0]["bottle_codes"]
    assert [
        code for code, _ in field_dispatch.dispatch_choices(submission, snapshot)
    ] == remaining_codes


def test_cancelled_order_blocks_dispatch_even_when_submission_still_shows_accepted(lab):
    submission = accepted(lab)
    actor = lab["a"]["user"]
    device = register(actor)
    receipt_services.cancel_order(
        actor=lab["pm"],
        order_id=submission.order_id,
        expected_revision=submission.order.revision,
        reason="Pickup cancelled",
        via_submission=True,
    )
    # Simulate the independent order state without changing the client's accepted declaration.
    submission.refresh_from_db()
    assert submission.status == Submission.Status.ACCEPTED
    assert not list(field_dispatch.dispatch_groups(submission, submission.snapshots.get()))
    with pytest.raises(ValidationError, match="unavailable"):
        dispatch(submission, actor, device)


def test_cancelled_shipment_keeps_dispatch_history_and_refuses_more(lab):
    submission = accepted(lab)
    actor = lab["a"]["user"]
    device = register(actor)
    snapshot = submission.snapshots.get()
    first, second = snapshot.data["samples"][0]["containers"][0]["bottle_codes"]
    event = dispatch(submission, actor, device, bottle_codes=[first])
    submission = submissions.cancel_expected_submission(
        actor=lab["pm"],
        submission_id=submission.pk,
        expected_revision=submission.revision,
        reason="Carrier reported shipment lost",
    )
    assert not list(field_dispatch.dispatch_choices(submission, snapshot))
    with pytest.raises(ValidationError, match="accepted version"):
        dispatch(submission, actor, device, bottle_codes=[second])
    assert list(field_dispatch.dispatch_events(submission)) == [event]


@pytest.mark.django_db(transaction=True)
def test_overlapping_dispatches_from_different_client_accounts_have_one_winner(lab):
    submission = accepted(lab)
    actor = lab["a"]["user"]
    other = make_user("second_sampler", client=actor.client)
    device, other_device = register(actor), register(other)
    results = race(
        lambda: dispatch(submission, actor, device),
        lambda: dispatch(submission, other, other_device),
    )
    assert sum(isinstance(result, ValidationError) for result in results) == 1
    assert sum(isinstance(result, AuditEvent) for result in results) == 1
    assert field_dispatch.dispatch_events(submission).count() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("direct", [False, True])
def test_receipt_and_dispatch_race_only_allows_handover_before_receipt(lab, direct):
    submission = accepted(lab)
    actor = lab["a"]["user"]
    device = register(actor)
    sample_id = submission.samples.get().pk
    recorded, received = race(
        lambda: dispatch(submission, actor, device),
        lambda: (
            receive_direct(lab, submission, "OF001-0001")
            if direct
            else receive(lab, submission, sample_id)
        ),
    )
    assert isinstance(received, Sample)
    receipt = AuditEvent.objects.get(action="sample.received")
    if isinstance(recorded, AuditEvent):
        assert field_dispatch.dispatch_events(submission).get().occurred_at <= receipt.occurred_at
    else:
        assert isinstance(recorded, ValidationError)
        assert not field_dispatch.dispatch_events(submission).exists()


@pytest.mark.django_db(transaction=True)
def test_concurrent_equivalent_deliveries_confirm_one_event(lab):
    submission = accepted(lab)
    sampler = lab["a"]["user"]
    device = register(sampler)
    delivery_id = uuid4()
    first, second = race(
        lambda: deliver(submission, sampler, device, delivery_id),
        lambda: deliver(submission, sampler, device, delivery_id),
    )
    assert first == second == field_dispatch.dispatch_events(submission).get()
    assert first.after["delivery_id"] == str(delivery_id)


@pytest.mark.django_db(transaction=True)
def test_concurrent_reuse_of_delivery_id_on_other_shipment_is_refused(lab):
    first, second = accepted(lab), accepted(lab)
    sampler = lab["a"]["user"]
    device = register(sampler)
    delivery_id = uuid4()
    results = race(
        lambda: deliver(first, sampler, device, delivery_id),
        lambda: deliver(second, sampler, device, delivery_id),
    )
    assert sum(isinstance(result, field_dispatch.DispatchConflict) for result in results) == 1
    assert sum(isinstance(result, AuditEvent) for result in results) == 1
    assert AuditEvent.objects.filter(action=field_dispatch.DISPATCH_ACTION).count() == 1


def test_delivery_rechecks_original_scope_inside_transaction(lab):
    submission = accepted(lab)
    sampler = lab["a"]["user"]
    device = register(sampler)
    with pytest.raises(PermissionDenied):
        deliver(submission, sampler, device, uuid4(), scope="changed")
    assert not field_dispatch.dispatch_events(submission).exists()
