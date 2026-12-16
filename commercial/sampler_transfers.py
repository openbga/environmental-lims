"""Independent observations by two registered client samplers on an accepted shipment."""

from dataclasses import dataclass

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from accounts.models import User
from core.audit import record_event
from core.models import AuditEvent
from receipt.models import Order

from . import field_devices, field_dispatch
from .field_collection_access import scope_error
from .models import FieldDevice, Submission, SubmissionSnapshot
from .permissions import require_client_user
from .selectors import history

RELINQUISHED = "submission.sampler_relinquished"
RECEIVED = "submission.sampler_received"
WITHDRAWN = "submission.sampler_transfer_withdrawn"
OFFLINE_OFFER = "submission.sampler_offline_offer"
OFFLINE_RECEIPT = "submission.sampler_offline_receipt"
OFFLINE_ACTIONS = (OFFLINE_OFFER, OFFLINE_RECEIPT)
TITLES = {
    OFFLINE_OFFER: "Sampler recorded handing over bottles offline",
    OFFLINE_RECEIPT: "Sampler recorded receiving bottles offline",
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

    first: AuditEvent
    confirmation: AuditEvent | None = None
    withdrawal: AuditEvent | None = None

    @property
    def offline(self):
        return self.first.action in OFFLINE_ACTIONS

    @property
    def offer(self):
        return self.confirmation if self.first.action == OFFLINE_RECEIPT else self.first

    @property
    def receipt(self):
        return self.first if self.first.action == OFFLINE_RECEIPT else self.confirmation

    @property
    def pending(self):
        return self.confirmation is None and self.withdrawal is None

    @property
    def status(self):
        if self.confirmation:
            return "Confirmed"
        if self.withdrawal:
            return "Withdrawn"
        if self.offline:
            return "Unpaired · Awaiting receiver" if self.offer else "Unpaired · Awaiting sender"
        return "Awaiting confirmation"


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
        if "transfer_id" not in data:
            entries[str(event.pk)] = Transfer(event)
        else:
            decisions.append(event)
    # Resolve by the immutable reference even when server timestamps happen to tie.
    for event in decisions:
        row = entries[event.after["transfer_id"]]
        if event.action == WITHDRAWN:
            row.withdrawal = event
        else:
            row.confirmation = event
    return list(entries.values())


def last_receivers(rows, codes):
    """Show the last confirmed account per bottle. Never constrain the next handover."""
    latest = {}
    for transfer in rows:
        if transfer.confirmation:
            # Either sampler might have delivered the second observation.
            when = transfer.confirmation.occurred_at
            for code in transfer.receipt.after["bottle_codes"]:
                previous = latest.get(code)
                if not previous or when > previous[0]:
                    latest[code] = (when, transfer.receipt.after["receiver_name"])
    grouped = {}
    for code in codes:
        if code in latest:
            _, label = latest[code]
            grouped.setdefault(label, []).append(code)
    # Template lookups prefer mapping keys, and "items" is a valid account name.
    return list(grouped.items())


def _locked_participants(actor, other_id, browser_id):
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
    current = accounts[actor.pk]
    return current, accounts.get(other_id), field_devices._lock_active_device(current, browser_id)


def _participants(actor, other_id, browser_id):
    actor, other, device = _locked_participants(actor, other_id, browser_id)
    if other is None:
        raise ValidationError("Choose another active sampler from your client account.")
    return actor, other, device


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
        if transfer.offline:
            continue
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
        if not transfer.offline and str(transfer.offer.pk) == str(transfer_id):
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


def _separate_browser(first, device):
    if FieldDevice.objects.filter(
        pk=first.after["field_device_id"], browser_id=device.browser_id
    ).exists():
        raise ValidationError(
            "Confirm from your own registered browser, separate from the other sampler’s."
        )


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
    _separate_browser(offer, device)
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


@transaction.atomic
def deliver(
    *,
    actor,
    browser_id,
    scope,
    submission_id,
    snapshot_number,
    delivery_id,
    side,
    other_id,
    bottle_codes,
    condition,
    seal_numbers,
    handed_over_at,
    offset_minutes,
):
    """Append only this sampler's account. The second observation links to the first."""
    if side not in ("sender", "receiver"):
        raise ValidationError("Choose whether you handed over or received the bottles.")
    if not (
        isinstance(other_id, str)
        and 1 <= len(other_id) <= 19
        and other_id.isascii()
        and other_id.isdecimal()
        and not other_id.startswith("0")
        and int(other_id) < 2**63
    ):
        raise ValidationError("Choose another sampler from your client account.")
    other_id = int(other_id)
    actor, other, device = _locked_participants(actor, other_id, browser_id)
    if scope_error(device, scope):
        raise PermissionDenied
    shipment, snapshot = _shipment(actor, submission_id, snapshot_number)
    selected = field_dispatch._selected_codes(bottle_codes)
    _, timing = field_dispatch._handover_observations(delivery_id, handed_over_at, offset_minutes)
    action = OFFLINE_OFFER if side == "sender" else OFFLINE_RECEIPT
    sender, receiver = (actor.pk, other_id) if side == "sender" else (other_id, actor.pk)
    details = {
        "sender_id": sender,
        "receiver_id": receiver,
        **_observations(condition, seal_numbers),
        **timing,
    }
    # The locked device serializes retries even across shipments. An exact retry can
    # acknowledge an earlier delivery after intake or a change to the other account.
    existing = AuditEvent.objects.filter(
        object_type=Submission._meta.label_lower,
        action__in=OFFLINE_ACTIONS,
        actor=actor,
        after__field_device_id=device.pk,
        after__delivery_id=timing["delivery_id"],
    ).first()
    if existing:
        if (
            existing.action != action
            or existing.object_id != str(shipment.pk)
            or existing.after["snapshot_id"] != str(snapshot.pk)
            or set(existing.after["bottle_codes"]) != selected
            or any(existing.after[key] != value for key, value in details.items())
        ):
            raise field_dispatch.DispatchConflict(
                "This delivery identifier was already used for different transfer details."
            )
        return existing
    if other is None:
        raise ValidationError("Choose another active sampler from your client account.")

    codes = _available(shipment, snapshot, selected)
    # Only pair two independent saved entries. The connected form explicitly names
    # the offer being confirmed. Neither a timestamp nor a subset identifies a pair.
    for row in transfers(shipment, snapshot.pk):
        if not row.offline or not row.pending:
            continue
        first = row.first
        if (
            first.after["sender_id"] != sender
            or first.after["receiver_id"] != receiver
            or set(first.after["bottle_codes"]) != selected
        ):
            continue
        if first.action == action:
            raise field_dispatch.DispatchConflict(
                "You already sent this side of the transfer. Check the shipment with intake."
            )
        _separate_browser(first, device)
        details["transfer_id"] = str(first.pk)
        break

    return _record(
        actor,
        device,
        shipment,
        snapshot,
        action,
        {
            **details,
            "sender_name": name(actor if side == "sender" else other),
            "receiver_name": name(other if side == "sender" else actor),
            "bottle_codes": codes,
        },
    )
