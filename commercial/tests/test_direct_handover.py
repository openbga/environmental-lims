from datetime import timedelta
from uuid import uuid4

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone

from accounts.models import User
from commercial import direct_handover, field_devices, field_dispatch, submissions
from commercial.models import FieldDevice, Submission
from commercial.selectors import history
from core.audit import record_event
from core.models import AuditEvent
from receipt import corrections
from receipt import services as receipt_services
from receipt.models import CustodyEvent, Sample

from .conftest import make_user
from .test_concurrency import race
from .test_field_dispatch import deliver, dispatch, receive_direct
from .test_field_shipment_submission import register
from .test_submissions import accepted, add_sample, draft, receipt_data, submit

pytestmark = pytest.mark.django_db


def accept(lab, submission):
    return submissions.accept_submission(
        actor=lab["pm"],
        submission_id=submission.pk,
        snapshot_number=submit(lab, submission).snapshots.get().number,
    )


def handover(submission, sampler, device, **overrides):
    snapshot = submission.snapshots.get(outcome="accepted")
    return direct_handover.record_handover(
        **{
            "actor": sampler,
            "browser_id": device.browser_id,
            "submission_id": submission.pk,
            "snapshot_number": snapshot.number,
            "sample_id": snapshot.data["samples"][0]["id"],
            "condition": "Upright, caps intact",
            "seal_numbers": "Seal 001\nSeal 002",
            **overrides,
        }
    )


def receive(lab, submission, sender, **overrides):
    rows = [
        {"description": "250 mL HDPE", "condition": condition, "planned_bottle_code": code.lower()}
        for condition, code in zip(
            ("Cap damaged", "Intact"), reversed(sender.after["bottle_codes"]), strict=True
        )
    ]
    return submissions.receive_expected_sample(
        **{
            "actor": lab["custodian"],
            "submission_sample_id": sender.after["submission_sample"],
            "expected_revision": submission.order.revision,
            "direct_handover_id": str(sender.pk),
            **receipt_data(
                lab,
                containers=rows,
                relinquished_by=sender.after["sampler_name"],
                received_at=sender.occurred_at.replace(second=0, microsecond=0),
            ),
            **overrides,
        }
    )


def test_records_whole_sample_and_freezes_both_sides_observations(lab, monkeypatch):
    submission = accepted(lab)
    snapshot = submission.snapshots.get()
    expected = submission.samples.get()
    codes = snapshot.data["samples"][0]["containers"][0]["bottle_codes"]
    sampler = make_user("handover_sampler", client=lab["a"]["client"])
    sampler.first_name, sampler.last_name = "Field", "Sampler"
    sampler.save()
    device = register(sampler)
    observed_at = timezone.now().replace(second=37, microsecond=0) + timedelta(minutes=1)
    monkeypatch.setattr(timezone, "now", lambda: observed_at)

    assert direct_handover.available_samples(submission, snapshot) == {
        expected.pk: {"client_sample_id": expected.client_sample_id, "bottle_codes": codes}
    }
    sender = handover(submission, sampler, device, condition=" Upright, caps intact ")
    assert sender.actor == sampler
    assert sender.occurred_at == observed_at
    assert sender.after == {
        "snapshot": snapshot.number,
        "snapshot_id": str(snapshot.pk),
        "submission_sample": expected.pk,
        "client_sample_id": expected.client_sample_id,
        "bottle_codes": codes,
        "sampler_name": "Field Sampler",
        "sampler_id": sampler.pk,
        "field_device_name": device.name,
        "field_device_id": device.pk,
        "condition": "Upright, caps intact",
        "seal_numbers": "Seal 001\nSeal 002",
    }
    assert direct_handover.for_sample(submission, str(snapshot.pk), expected.pk) == sender
    assert direct_handover.available_samples(submission, snapshot) == {}
    assert not Sample.objects.exists() and not CustodyEvent.objects.exists()
    pending = direct_handover.handover_history(submission)[0]
    assert pending.confirmation is None and not pending.received_without_confirmation
    assert not list(field_dispatch.dispatch_choices(submission, snapshot))
    with pytest.raises(ValidationError, match="unavailable"):
        handover(submission, sampler, device)
    with pytest.raises(ValidationError, match="unavailable"):
        deliver(submission, sampler, device, uuid4())

    User.objects.filter(pk=sampler.pk).update(last_name="Renamed")
    FieldDevice.objects.filter(pk=device.pk).update(name="Renamed device")
    custodian = lab["custodian"]
    custodian.first_name, custodian.last_name = "Lab", "Custodian"
    custodian.save()
    sample = receive(lab, submission, sender)
    custody = CustodyEvent.objects.get(sample=sample)
    assert custody.actor == custodian and custody.relinquished_by == "Field Sampler"
    receiver = history(submission).get(action="submission.sample_received")
    assert receiver.actor == custodian
    confirmation = receiver.after["direct_handover"]
    first, second = list(sample.containers.order_by("pk"))
    assert confirmation == {
        "handover_id": str(sender.pk),
        "receiver_name": "Lab Custodian",
        "received_at": observed_at.replace(second=0).isoformat(),
        "seal_condition": "Intact",
        "bottles": {
            codes[0]: {"lab_label": second.label, "condition": "Intact"},
            codes[1]: {"lab_label": first.label, "condition": "Cap damaged"},
        },
    }
    User.objects.filter(pk=custodian.pk).update(last_name="Renamed")
    recorded = direct_handover.handover_history(submission, events=list(history(submission)))[0]
    assert recorded.after == sender.after
    assert recorded.confirmation == confirmation
    assert recorded.confirmation_received_at == sample.received_at
    assert recorded.confirmed_at == receiver.occurred_at == observed_at
    assert not recorded.received_without_confirmation


def test_long_custody_names_use_account_usernames_without_losing_attribution(lab):
    shipment = accepted(lab)
    sampler, receiver = lab["a"]["user"], lab["custodian"]
    for actor in (sampler, receiver):
        actor.first_name, actor.last_name = "A" * 100, "B" * 100
        actor.save()
    sender = handover(shipment, sampler, register(sampler))
    sample = receive(lab, shipment, sender)
    custody = sample.custody_events.get(kind="receipt")
    assert sender.actor == sampler
    assert custody.actor == receiver
    assert custody.relinquished_by == sender.after["sampler_name"] == sampler.username
    assert custody.received_by == receiver.username
    event = direct_handover.handover_history(shipment)[0]
    assert event.confirmation["receiver_name"] == receiver.username


def test_offers_only_fully_coded_collected_samples_with_room_for_receipt(lab, monkeypatch):
    submission = draft(lab)
    ready = add_sample(lab, submission)
    partial = add_sample(lab, submission, client_sample_id="PARTIAL")
    oversized = add_sample(lab, submission, client_sample_id="OVERSIZED")
    add_sample(lab, submission, client_sample_id="UNCOLLECTED", collected_at=None)
    original = submissions.declaration_data

    def legacy_declaration(submission):
        declaration = original(submission)
        declaration["samples"][1]["containers"].append({"description": "Uncoded", "quantity": 1})
        declaration["samples"][2]["containers"].append(
            {
                "description": "Extra",
                "quantity": 19,
                "bottle_codes": [f"EXTRA-{i}" for i in range(19)],
            }
        )
        return declaration

    monkeypatch.setattr(submissions, "declaration_data", legacy_declaration)
    submission = accept(lab, submission)
    snapshot = submission.snapshots.get()
    sampler = lab["a"]["user"]
    device = register(sampler)
    assert set(direct_handover.available_samples(submission, snapshot)) == {ready.pk}
    for sample in (partial, oversized):
        with pytest.raises(ValidationError, match="unavailable"):
            handover(submission, sampler, device, sample_id=sample.pk)
    dispatch(
        submission,
        sampler,
        device,
        bottle_codes=snapshot.data["samples"][0]["containers"][0]["bottle_codes"][:1],
    )
    assert direct_handover.available_samples(submission, snapshot) == {}
    with pytest.raises(ValidationError, match="unavailable"):
        handover(submission, sampler, device)


def test_handover_rechecks_account_active_registration_ownership_and_version(lab):
    submission = accepted(lab)
    sampler = lab["a"]["user"]
    device = register(sampler)
    other = lab["b"]["user"]
    with pytest.raises(Submission.DoesNotExist):
        handover(submission, other, register(other))
    for changes in ({"actor": lab["pm"]}, {"actor": other}, {"browser_id": uuid4()}):
        with pytest.raises(PermissionDenied):
            handover(submission, sampler, device, **changes)
    for changes in ({"snapshot_number": 2}, {"condition": " "}, {"seal_numbers": "00\x0001"}):
        with pytest.raises(ValidationError):
            handover(submission, sampler, device, **changes)
    User.objects.filter(pk=sampler.pk).update(is_active=False)
    with pytest.raises(PermissionDenied):
        handover(submission, sampler, device)
    User.objects.filter(pk=sampler.pk).update(is_active=True)
    field_devices.revoke_device(actor=lab["pm"], pk=device.pk, reason="Replaced tablet")
    with pytest.raises(PermissionDenied):
        handover(submission, sampler, device)
    assert direct_handover.handover_history(submission) == []


def test_direct_receipts_original_and_current_id_close_only_this_order(lab):
    submission = draft(lab)
    original = add_sample(lab, submission, client_sample_id="ORIGINAL")
    current = add_sample(lab, submission, client_sample_id="CURRENT")
    elsewhere = add_sample(lab, submission, client_sample_id="ELSEWHERE")
    submission = accept(lab, submission)
    direct = receive_direct(lab, submission, " original ")
    corrections.correct_sample(
        actor=lab["custodian"],
        sample_id=direct.pk,
        expected_revision=direct.revision,
        section="identity",
        reason="Checked field sheet",
        client_sample_id="current",
    )
    receive_direct(lab, accepted(lab), "ELSEWHERE")
    snapshot = submission.snapshots.get()
    assert set(direct_handover.available_samples(submission, snapshot)) == {elsewhere.pk}
    sampler = lab["a"]["user"]
    device = register(sampler)
    for sample in (original, current):
        with pytest.raises(ValidationError, match="unavailable"):
            handover(submission, sampler, device, sample_id=sample.pk)

    receipt_services.cancel_order(
        actor=lab["pm"],
        order_id=(other := accepted(lab)).order_id,
        expected_revision=other.order.revision,
        reason="Cancelled pickup",
        via_submission=True,
    )
    with pytest.raises(ValidationError, match="unavailable"):
        handover(other, sampler, device)


def test_selected_confirmation_rejects_foreign_scope_mismatches_and_early_receipt(lab):
    shipment = draft(lab)
    expected = add_sample(lab, shipment)
    sibling = add_sample(lab, shipment, client_sample_id="SIBLING")
    shipment = accept(lab, shipment)
    sampler = lab["a"]["user"]
    device = register(sampler)
    sender = handover(shipment, sampler, device)
    other = handover(accepted(lab), sampler, device)
    wrong_version = record_event(
        actor=sampler,
        action=direct_handover.DIRECT_HANDOVER_ACTION,
        obj=shipment,
        after={**sender.after, "snapshot": 2, "snapshot_id": str(uuid4())},
    )
    assert direct_handover.for_sample(shipment, sender.after["snapshot_id"], sibling.pk) is None
    assert other not in direct_handover.handover_history(
        shipment, events=[sender, wrong_version, other]
    )
    for changes, field in (
        ({"direct_handover_id": "not-a-uuid"}, "direct_handover_id"),
        ({"direct_handover_id": other.pk}, "direct_handover_id"),
        ({"direct_handover_id": wrong_version.pk}, "direct_handover_id"),
        (
            {"submission_sample_id": sibling.pk, "containers": receipt_data(lab)["containers"]},
            "direct_handover_id",
        ),
        ({"containers": receipt_data(lab)["containers"]}, "direct_handover_id"),
        ({"received_at": sender.occurred_at - timedelta(minutes=1)}, "received_at"),
        ({"relinquished_by": "Someone else"}, "relinquished_by"),
    ):
        with pytest.raises(ValidationError) as exc:
            receive(lab, shipment, sender, **changes)
        assert field in exc.value.message_dict
    with pytest.raises(PermissionDenied):
        receive(lab, shipment, sender, actor=lab["analyst"])

    sampler.client = None
    sampler.save()
    sampler.groups.set(lab["custodian"].groups.all())
    with pytest.raises(ValidationError, match="different person"):
        receive(lab, shipment, sender, actor=sampler)
    assert not Sample.objects.exists() and not CustodyEvent.objects.exists()
    assert shipment.samples.get(pk=expected.pk).sample_id is None


@pytest.mark.parametrize("independent_order_receipt", [False, True])
def test_an_independent_receipt_remains_possible_without_confirmation(
    lab, independent_order_receipt
):
    submission = accepted(lab)
    sampler = lab["a"]["user"]
    sender = handover(submission, sampler, register(sampler))
    if independent_order_receipt:
        sample = receive_direct(lab, submission, sender.after["client_sample_id"])
        submission.order.refresh_from_db()
        original_revision = submission.order.revision
        assert direct_handover.has_independent_receipt(submission, sender)
        with pytest.raises(ValidationError, match="independent laboratory receipt"):
            receive(lab, submission, sender)
        assert list(Sample.objects.all()) == [sample]
        assert CustodyEvent.objects.count() == 1
        assert submission.samples.get().sample_id is None
        submission.order.refresh_from_db()
        assert submission.order.revision == original_revision
        assert not history(submission).filter(action="submission.sample_received").exists()
    else:
        sample = receive(
            lab,
            submission,
            sender,
            direct_handover_id=None,
            relinquished_by="Paper courier",
            containers=receipt_data(lab)["containers"],
            discrepancy="Second bottle missing",
            disposition_note="Qualified after consulting the client.",
        )
        assert sample.discrepancy == "Second bottle missing"
        assert (
            "direct_handover"
            not in history(submission).get(action="submission.sample_received").after
        )
    recorded = direct_handover.handover_history(submission)[0]
    assert recorded.confirmation is None and recorded.received_without_confirmation


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("carrier", [False, True])
def test_concurrent_handover_attempts_across_accounts_have_one_winner(lab, carrier):
    submission = accepted(lab)
    sampler = lab["a"]["user"]
    other = make_user("second_handover_sampler", client=sampler.client)
    device, other_device = register(sampler), register(other)
    other_handover = dispatch if carrier else handover
    results = race(
        lambda: handover(submission, sampler, device),
        lambda: other_handover(submission, other, other_device),
    )
    assert sum(isinstance(result, AuditEvent) for result in results) == 1
    assert sum(isinstance(result, ValidationError) for result in results) == 1
    assert (
        len(direct_handover.handover_history(submission))
        + field_dispatch.dispatch_events(submission).count()
        == 1
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("independent_order_receipt", [False, True])
def test_racing_receipt_allows_handover_only_if_recorded_first(lab, independent_order_receipt):
    submission = accepted(lab)
    expected = submission.samples.get()
    sampler = lab["a"]["user"]
    device = register(sampler)
    recorded, received = race(
        lambda: handover(submission, sampler, device),
        lambda: (
            receive_direct(lab, submission, expected.client_sample_id)
            if independent_order_receipt
            else submissions.receive_expected_sample(
                actor=lab["custodian"],
                submission_sample_id=expected.pk,
                expected_revision=submission.order.revision,
                **receipt_data(lab),
            )
        ),
    )
    assert isinstance(received, Sample)
    if isinstance(recorded, AuditEvent):
        assert recorded.occurred_at <= AuditEvent.objects.get(action="sample.received").occurred_at
        assert direct_handover.handover_history(submission)[0].received_without_confirmation
    else:
        assert isinstance(recorded, ValidationError)
        assert direct_handover.handover_history(submission) == []
