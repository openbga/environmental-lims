"""Independent observations by two registered client samplers on an accepted shipment."""

from dataclasses import dataclass

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from accounts.models import User
from core.audit import record_event
from core.models import AuditEvent
from receipt.models import Order

from . import field_devices, field_dispatch
from .models import FieldDevice, Submission, SubmissionSnapshot
from .permissions import require_client_user
from .selectors import history

RELINQUISHED = "submission.sampler_relinquished"
RECEIVED = "submission.sampler_received"
WITHDRAWN = "submission.sampler_transfer_withdrawn"
TITLES = {
    RELINQUISHED: "Bottles handed to another sampler",
    RECEIVED: "Sampler confirmed receiving bottles",
    WITHDRAWN: "Sampler withdrew a transfer",
}


def name(user):
    full = user.get_full_name()
    return f"{full} ({user.username})" if full else user.username


def partners(actor):
    require_client_user(actor)
    return (
        User.objects.filter(client_id=actor.client_id, is_active=True)
        .exclude(pk=actor.pk)
        .order_by("last_name", "first_name", "username")
    )


@dataclass
class Transfer:
    """The first observation and any subsequent decision, never an edited event."""

    offer: AuditEvent
    receipt: AuditEvent | None = None
    withdrawal: AuditEvent | None = None

    @property
    def pending(self):
        return self.receipt is None and self.withdrawal is None


def transfers(submission, snapshot_id, *, events=None, codes=None):
    """Read only an authorized declaration, optionally for a single sample at intake."""
    if events is None:
        events = history(submission).filter(action__in=TITLES, after__snapshot_id=str(snapshot_id))
    selected = set(codes) if codes is not None else None
    entries = {}
    decisions = []
    for event in events:
        data = event.after
        if event.action not in TITLES or data.get("snapshot_id") != str(snapshot_id):
            continue
        if selected is not None and selected.isdisjoint(data["bottle_codes"]):
            continue
        if event.action == RELINQUISHED:
            entries[str(event.pk)] = Transfer(event)
        else:
            decisions.append(event)
    # Resolve by the immutable reference even when server timestamps happen to tie.
    for event in decisions:
        row = entries[event.after["transfer_id"]]
        if event.action == RECEIVED:
            row.receipt = event
        else:
            row.withdrawal = event
    return list(entries.values())


def last_receivers(rows, codes):
    """Show the last confirmed account per bottle. Never constrain the next handover."""
    latest = {}
    for transfer in rows:
        if transfer.receipt:
            for code in transfer.receipt.after["bottle_codes"]:
                previous = latest.get(code)
                if not previous or transfer.receipt.occurred_at > previous.occurred_at:
                    latest[code] = transfer.receipt
    grouped = {}
    for code in codes:
        if code in latest:
            label = latest[code].after["receiver_name"]
            grouped.setdefault(label, []).append(code)
    # Template lookups prefer mapping keys, and "items" is a valid account name.
    return list(grouped.items())


def _participants(actor, other_id, browser_id):
    # Acquire both account locks in the same order even for simultaneous opposite transfers.
    require_client_user(actor)
    if actor.pk == other_id:
        raise ValidationError("Choose a different sampler. You cannot confirm your own transfer.")
    accounts = {
        account.pk: account
        for account in User.objects.select_for_update(no_key=True)
        .filter(pk__in=[actor.pk, other_id], is_active=True, client_id=actor.client_id)
        .order_by("pk")
    }
    if actor.pk not in accounts:
        raise PermissionDenied
    if other_id not in accounts:
        raise ValidationError("Choose another active sampler from your client account.")
    current = accounts[actor.pk]
    return current, accounts[other_id], field_devices._lock_active_device(current, browser_id)


def _shipment(actor, submission_id, snapshot_number):
    shipment = Submission.objects.select_for_update().get(
        pk=submission_id, client_id=actor.client_id
    )
    snapshot = shipment.snapshots.filter(outcome=SubmissionSnapshot.Outcome.ACCEPTED).last()
    if snapshot is None or snapshot.number != snapshot_number:
        raise ValidationError("Reload the shipment and check its accepted version.")
    return shipment, snapshot


def _available(shipment, snapshot, selected):
    # As for carrier dispatch, wait for direct order receipts and identity corrections too.
    if shipment.status != Submission.Status.ACCEPTED or not shipment.order_id:
        raise ValidationError("The shipment is no longer open for a transfer.")
    shipment.order = Order.objects.select_for_update(no_key=True).get(pk=shipment.order_id)
    if shipment.order.is_cancelled:
        raise ValidationError("The laboratory order has been cancelled.")
    codes = [
        code
        for _, _, available in field_dispatch.dispatch_groups(
            shipment, snapshot, lock_receipts=True
        )
        for code in available
        if code in selected
    ]
    if set(codes) != selected:
        raise ValidationError(
            "A bottle is unavailable. Check the accepted labels, collection, carrier or direct "
            "handover and laboratory receipt before recording a transfer."
        )
    return codes


def _observations(condition, seal_numbers):
    return {
        "condition": field_dispatch._observation(
            "condition", "bottle condition", condition, max_length=160
        ),
        "seal_numbers": field_dispatch._observation(
            "seal_numbers", "observed seal numbers", seal_numbers, max_length=500, required=False
        ),
    }


def _record(actor, device, shipment, snapshot, action, details, *, reason=""):
    return record_event(
        actor=actor,
        action=action,
        obj=shipment,
        reason=reason,
        after={
            "snapshot": snapshot.number,
            "snapshot_id": str(snapshot.pk),
            "sampler_name": name(actor),
            "field_device_name": device.name,
            "field_device_id": device.pk,
            **details,
        },
    )


@transaction.atomic
def relinquish(
    *,
    actor,
    browser_id,
    submission_id,
    snapshot_number,
    receiver_id,
    bottle_codes,
    condition,
    seal_numbers="",
):
    actor, receiver, device = _participants(actor, receiver_id, browser_id)
    shipment, snapshot = _shipment(actor, submission_id, snapshot_number)
    selected = field_dispatch._selected_codes(bottle_codes)
    codes = _available(shipment, snapshot, selected)
    for transfer in transfers(shipment, snapshot.pk):
        offer = transfer.offer.after
        if (
            transfer.pending
            and offer["sender_id"] == actor.pk
            and offer["receiver_id"] == receiver.pk
            and set(offer["bottle_codes"]) == selected
        ):
            raise ValidationError(
                "These bottles are already awaiting confirmation from this sampler."
            )
    return _record(
        actor,
        device,
        shipment,
        snapshot,
        RELINQUISHED,
        {
            "sender_id": actor.pk,
            "sender_name": name(actor),
            "receiver_id": receiver.pk,
            "receiver_name": name(receiver),
            "bottle_codes": codes,
            **_observations(condition, seal_numbers),
        },
    )


def _pending(shipment, snapshot, transfer_id):
    for transfer in transfers(shipment, snapshot.pk):
        if str(transfer.offer.pk) == str(transfer_id):
            if not transfer.pending:
                raise ValidationError("This transfer was already confirmed or withdrawn.")
            return transfer.offer
    raise AuditEvent.DoesNotExist


def _reference(offer):
    return {
        "transfer_id": str(offer.pk),
        **{
            key: offer.after[key]
            for key in ("sender_id", "sender_name", "receiver_id", "receiver_name", "bottle_codes")
        },
    }


@transaction.atomic
def confirm(
    *, actor, browser_id, submission_id, snapshot_number, transfer_id, condition, seal_numbers=""
):
    require_client_user(actor)
    # Read the immutable offer to determine lock order. Verify the decision again under lock.
    owned = Submission.objects.get(pk=submission_id, client_id=actor.client_id)
    offer = history(owned).get(pk=transfer_id, action=RELINQUISHED, after__snapshot=snapshot_number)
    if actor.pk != offer.after["receiver_id"]:
        raise ValidationError("Only the named receiving sampler can confirm this transfer.")
    actor, _, device = _participants(actor, offer.actor_id, browser_id)
    shipment, snapshot = _shipment(actor, submission_id, snapshot_number)
    offer = _pending(shipment, snapshot, transfer_id)
    if FieldDevice.objects.filter(
        pk=offer.after["field_device_id"], browser_id=device.browser_id
    ).exists():
        raise ValidationError(
            "Confirm from your own registered browser, separate from the sender’s."
        )
    _available(shipment, snapshot, set(offer.after["bottle_codes"]))
    return _record(
        actor,
        device,
        shipment,
        snapshot,
        RECEIVED,
        {
            **_reference(offer),
            "receiver_name": name(actor),
            **_observations(condition, seal_numbers),
        },
    )


@transaction.atomic
def withdraw(*, actor, browser_id, submission_id, snapshot_number, transfer_id, reason):
    actor = field_devices._lock_client_actor(actor)
    device = field_devices._lock_active_device(actor, browser_id)
    shipment, snapshot = _shipment(actor, submission_id, snapshot_number)
    offer = _pending(shipment, snapshot, transfer_id)
    if actor.pk != offer.actor_id:
        raise ValidationError(
            "Only the sampler who handed over the bottles can withdraw the transfer."
        )
    reason = field_dispatch._observation(
        "reason", "a reason for withdrawal", reason, max_length=500
    )
    return _record(actor, device, shipment, snapshot, WITHDRAWN, _reference(offer), reason=reason)
