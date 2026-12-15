"""Two registered client samplers independently record a change of possession."""

from uuid import uuid4

import pytest
from django.core.exceptions import PermissionDenied, ValidationError

from accounts.models import User
from commercial import field_devices
from commercial import sampler_transfers as transfers
from commercial.custody_pdf import custody_sheet_bytes
from commercial.models import Submission
from core.models import AuditEvent

from .conftest import make_user
from .test_concurrency import race
from .test_direct_handover import handover
from .test_field_dispatch import dispatch, receive, receive_direct
from .test_field_shipment_submission import register
from .test_submissions import accepted, draft

pytestmark = pytest.mark.django_db


@pytest.fixture
def pair(lab):
    shipment = accepted(lab)
    first = lab["a"]["user"]
    second = make_user("second_sampler", client=first.client)
    return shipment, register(first, "Creek tablet"), register(second, "North phone")


def offer(pair, **changes):
    shipment, sender, receiver = pair
    snapshot = shipment.snapshots.get()
    return transfers.relinquish(
        **{
            "actor": sender.owner,
            "browser_id": sender.browser_id,
            "submission_id": shipment.pk,
            "snapshot_number": snapshot.number,
            "receiver_id": receiver.owner_id,
            "bottle_codes": snapshot.data["samples"][0]["containers"][0]["bottle_codes"],
            "condition": "Upright",
            "seal_numbers": "000-A\n000-B",
            **changes,
        }
    )


def decide(pair, event, *, withdraw=False, **changes):
    shipment, sender, receiver = pair
    device = sender if withdraw else receiver
    action = transfers.withdraw if withdraw else transfers.confirm
    return action(
        **{
            "actor": device.owner,
            "browser_id": device.browser_id,
            "submission_id": shipment.pk,
            "snapshot_number": event.after["snapshot"],
            "transfer_id": event.pk,
            **({"reason": "Wrong sampler"} if withdraw else {"condition": "Caps dry"}),
            **changes,
        }
    )


def test_transfer_preserves_the_declaration_and_tracks_the_last_receiver_per_bottle(pair):
    shipment, sender, receiver = pair
    snapshot = shipment.snapshots.get()
    data = snapshot.data
    sheet = custody_sheet_bytes(snapshot, persist=True)
    first, second = data["samples"][0]["containers"][0]["bottle_codes"]
    start = offer(pair, bottle_codes=[second, first])
    assert start.actor == sender.owner
    assert start.after["field_device_name"] == sender.name
    assert start.after["bottle_codes"] == [first, second]
    [row] = transfers.transfers(shipment, snapshot.pk)
    assert row.pending and not transfers.last_receivers([row], [first, second])
    with pytest.raises(ValidationError, match="already awaiting"):
        offer(pair)
    end = decide(pair, start)
    assert end.actor == receiver.owner and end.occurred_at >= start.occurred_at
    assert end.after["condition"] == "Caps dry"
    assert end.after["field_device_name"] == receiver.name
    assert end.after["transfer_id"] == str(start.pk)
    [reordered] = transfers.transfers(shipment, snapshot.pk, events=[end, start])
    assert reordered.offer == start and reordered.receipt == end
    with pytest.raises(ValidationError, match="already confirmed"):
        decide(pair, start)
    with pytest.raises(ValidationError):
        decide(pair, start, withdraw=True)
    reverse = shipment, receiver, sender
    onward = offer(reverse, bottle_codes=[second])
    decide(reverse, onward)
    records = transfers.transfers(shipment, snapshot.pk)
    assert len(records) == 2
    assert dict(transfers.last_receivers(records, [first, second])) == {
        transfers.name(receiver.owner): [first],
        transfers.name(sender.owner): [second],
    }
    # The last receiver informs intake without becoming an extra carrier gate.
    dispatch(shipment, sender.owner, sender)
    snapshot.refresh_from_db()
    assert snapshot.data == data
    assert custody_sheet_bytes(snapshot, persist=True) == sheet


def test_only_the_original_sender_may_withdraw_a_pending_transfer(pair):
    shipment, sender, receiver = pair
    start = offer(pair)
    with pytest.raises(ValidationError):
        decide(pair, start, withdraw=True, actor=receiver.owner, browser_id=receiver.browser_id)
    with pytest.raises(ValidationError):
        decide(pair, start, withdraw=True, reason="  ")
    event = decide(pair, start, withdraw=True)
    assert event.actor_id == sender.owner_id and event.reason == "Wrong sampler"
    with pytest.raises(ValidationError):
        decide(pair, start)
    assert transfers.transfers(shipment, shipment.snapshots.get().pk)[0].withdrawal == event
    assert offer(pair).pk != start.pk


def test_only_registered_distinct_accounts_and_available_bottles(pair, lab):
    shipment, sender, receiver = pair
    other = lab["b"]["user"]
    for bad in (sender.owner_id, other.pk, lab["pm"].pk):
        with pytest.raises(ValidationError):
            offer(pair, receiver_id=bad)
    for values in (
        {"condition": " "},
        {"snapshot_number": 2},
        {"bottle_codes": []},
        {"bottle_codes": ["wrong"]},
        {"bottle_codes": ["a", "a"]},
        {"submission_id": draft(lab).pk},
    ):
        with pytest.raises(ValidationError):
            offer(pair, **values)
    with pytest.raises(PermissionDenied):
        offer(pair, browser_id=uuid4())
    with pytest.raises(Submission.DoesNotExist):
        offer(pair, submission_id=draft(lab, "b").pk)
    User.objects.filter(pk=receiver.owner_id).update(is_active=False)
    with pytest.raises(ValidationError):
        offer(pair)
    User.objects.filter(pk=receiver.owner_id).update(is_active=True)
    start = offer(pair)
    with pytest.raises(ValidationError, match="named receiving"):
        decide(pair, start, actor=sender.owner, browser_id=sender.browser_id)
    shared = field_devices.register_device(
        actor=receiver.owner, browser_id=sender.browser_id, name="Shared tablet"
    )
    with pytest.raises(ValidationError, match="own registered"):
        decide(pair, start, browser_id=shared.browser_id)
    with pytest.raises(Submission.DoesNotExist):
        decide(pair, start, actor=other, browser_id=register(other).browser_id)
    field_devices.revoke_device(actor=lab["pm"], pk=receiver.pk, reason="Lost phone")
    with pytest.raises(PermissionDenied):
        decide(pair, start)
    assert AuditEvent.objects.filter(action__in=transfers.TITLES).count() == 1


@pytest.mark.parametrize("change", ["carrier", "direct", "receipt", "order receipt"])
def test_receipt_or_handover_can_proceed_while_pending_and_then_refuses_the_transfer(
    pair, lab, change
):
    shipment, sender, receiver = pair
    start = offer(pair)
    if change == "carrier":
        dispatch(shipment, sender.owner, sender, bottle_codes=start.after["bottle_codes"][:1])
    elif change == "direct":
        handover(shipment, sender.owner, sender)
    elif change == "receipt":
        receive(lab, shipment, shipment.samples.get().pk)
    else:
        receive_direct(lab, shipment, shipment.samples.get().client_sample_id)
    with pytest.raises(ValidationError, match="unavailable"):
        decide(pair, start)
    with pytest.raises(ValidationError, match="unavailable"):
        offer((shipment, receiver, sender))
    [record] = transfers.transfers(shipment, shipment.snapshots.get().pk)
    assert record.pending


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("competing", ["confirmation", "withdrawal", "receipt"])
def test_only_one_decision_can_win_and_confirmation_cannot_follow_receipt(pair, lab, competing):
    shipment, _, _ = pair
    start = offer(pair)
    sample = shipment.samples.get()

    def compete():
        if competing == "receipt":
            return receive(lab, shipment, sample.pk)
        return decide(pair, start, withdraw=competing == "withdrawal")

    outcomes = race(lambda: decide(pair, start), compete)
    events = AuditEvent.objects.filter(
        object_id=str(shipment.pk), object_type="commercial.submission"
    )
    if competing == "receipt":
        receipt = events.get(action="submission.sample_received")
        assert not events.filter(
            action=transfers.RECEIVED, occurred_at__gt=receipt.occurred_at
        ).exists()
    else:
        assert sum(isinstance(value, ValidationError) for value in outcomes) == 1
        assert events.filter(action__in=[transfers.RECEIVED, transfers.WITHDRAWN]).count() == 1
