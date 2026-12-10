"""Record a sampler's handover of a whole sample to laboratory intake."""

from collections import defaultdict
from uuid import UUID

from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from core.audit import record_event
from core.models import AuditEvent
from receipt.models import Order
from receipt.services import custody_name

from . import field_collection_clock, field_devices, field_dispatch, submissions
from .field_collection_access import scope_error
from .models import Submission, SubmissionSnapshot
from .selectors import history

DIRECT_HANDOVER_ACTION = "submission.direct_handover"
RECEIPT_ACTION = "submission.sample_received"
CAPTURE_WINDOW_HEADER = "X-Field-Direct-Handover-Window"
_CAPTURE_WINDOW_SALT = "commercial.direct_handover.capture_window"


class DeliveryConflict(ValidationError):
    """The saved handover conflicts with the authorized capture window or shipment."""


def available_samples(submission, snapshot, *, lock_receipts=False):
    """Offer whole samples from the accepted version of an authorized shipment."""
    available_codes = defaultdict(list)
    for sample, _, codes in field_dispatch.dispatch_groups(
        submission, snapshot, lock_receipts=lock_receipts
    ):
        available_codes[sample["id"]].extend(codes)
    if not available_codes:
        return {}

    available = {}
    for sample in snapshot.data.get("samples", []):
        containers = sample.get("containers", [])
        if any(len(group.get("bottle_codes", ())) != group.get("quantity") for group in containers):
            continue
        codes = [code for group in containers for code in group.get("bottle_codes", ())]
        # The normal receipt records at most 20 physical containers per sample.
        if (
            not 1 <= len(codes) <= 20
            or not all(isinstance(code, str) and code.strip() for code in codes)
            or len(codes) != len(set(codes))
            or codes != available_codes.get(sample["id"])
        ):
            continue
        available[sample["id"]] = {
            "client_sample_id": sample["client_sample_id"],
            "bottle_codes": codes,
        }
    return available


def issue_capture_window(
    *, scope, snapshot, sample_id, verified_at, offline_until, sampler_name, device_name
):
    """Bind the sign-in window and names shown on the form to the frozen sample."""
    return signing.Signer(salt=_CAPTURE_WINDOW_SALT).sign_object(
        [scope, str(snapshot.pk), sample_id, verified_at, offline_until, sampler_name, device_name],
        compress=True,
    )


def _check_capture_window(token, scope, snapshot, sample_id, instant):
    invalid = "This saved handover does not have a matching offline capture window."
    if not token or len(token) > 4096:
        raise DeliveryConflict(invalid)
    try:
        window = signing.Signer(salt=_CAPTURE_WINDOW_SALT).unsign_object(token)
    except signing.BadSignature as exc:
        raise DeliveryConflict(invalid) from exc
    if (
        not isinstance(window, list)
        or len(window) != 7
        or window[:3] != [scope, str(snapshot.pk), sample_id]
    ):
        raise DeliveryConflict(invalid)
    signed_in, ends = map(field_collection_clock.checked_at, window[3:5])
    if signed_in is None or ends is None or not signed_in <= instant < ends:
        raise DeliveryConflict("The device time is outside the original offline capture window.")
    if instant > timezone.now():
        raise DeliveryConflict("The device handover time is later than the laboratory’s time.")
    declaration = next(row for row in snapshot.data["samples"] if row["id"] == sample_id)
    collected = submissions._declared_instant(declaration["collected_at"])
    for earliest in (collected, snapshot.decided_at):
        # The browser records milliseconds. Server and declaration times can be more precise.
        if earliest and instant < earliest.replace(microsecond=earliest.microsecond // 1000 * 1000):
            raise DeliveryConflict(
                "The device handover time is earlier than collection or shipment acceptance."
            )
    return window[5], window[6]


def _registered_delivery(actor, device, delivery_id):
    return AuditEvent.objects.filter(
        object_type=Submission._meta.label_lower,
        action=DIRECT_HANDOVER_ACTION,
        actor=actor,
        after__field_device_id=device.pk,
        after__delivery_id=delivery_id,
    )


def delivery_recorded(*, actor, device, shipment, snapshot, sample_id, delivery_id):
    """Check for this registration's saved handover of the authorized sample version."""
    return (
        _registered_delivery(actor, device, str(delivery_id))
        .filter(
            object_id=str(shipment.pk),
            after__snapshot_id=str(snapshot.pk),
            after__submission_sample=sample_id,
        )
        .exists()
    )


def deliver_handover(
    *,
    scope,
    capture_window,
    delivery_id,
    handed_over_at,
    offset_minutes,
    bottle_codes,
    photo=None,
    uploaded=None,
    **handover,
):
    """Record a saved handover or confirm its previous delivery from this registration."""
    instant, delivery = field_dispatch._handover_observations(
        delivery_id, handed_over_at, offset_minutes
    )
    return record_handover(
        **handover,
        _delivery_scope=scope,
        _capture_window=capture_window,
        _delivery=delivery,
        _observed_at=instant,
        _bottle_codes=field_dispatch._selected_codes(bottle_codes),
        _photo=photo,
        _uploaded=uploaded,
    )


@transaction.atomic
def record_handover(
    *,
    actor,
    browser_id,
    submission_id,
    snapshot_number,
    sample_id,
    condition,
    seal_numbers="",
    _delivery_scope="",
    _capture_window="",
    _delivery=None,
    _observed_at=None,
    _bottle_codes=None,
    _photo=None,
    _uploaded=None,
):
    """Record the sampler's observation without creating a laboratory receipt."""
    from . import dispatch_photos

    actor = field_devices._lock_client_actor(actor)
    device = field_devices._lock_active_device(actor, browser_id)
    if _delivery is not None and scope_error(device, _delivery_scope):
        raise PermissionDenied("Reopen this sample from the original browser registration.")
    submission = Submission.objects.select_for_update().get(
        pk=submission_id, client_id=actor.client_id
    )
    accepted = submission.snapshots.filter(outcome=SubmissionSnapshot.Outcome.ACCEPTED)
    snapshot = accepted.filter(number=snapshot_number).first()
    observations = {
        "condition": field_dispatch._observation(
            "condition", "bottle condition", condition, max_length=160
        ),
        "seal_numbers": field_dispatch._observation(
            "seal_numbers", "observed seal numbers", seal_numbers, max_length=500, required=False
        ),
    }
    event = None
    if _delivery is not None:
        observations.update(_delivery)
        if _photo is not None or _uploaded is not None:
            observations["photo"], content = dispatch_photos.read_delivery_photo(_photo, _uploaded)
        # The registration lock serializes retries even when a delivery ID is reused on a sibling.
        event = _registered_delivery(actor, device, _delivery["delivery_id"]).first()
        if event is not None and (
            snapshot is None
            or event.object_id != str(submission.pk)
            or event.after["snapshot_id"] != str(snapshot.pk)
            or event.after["submission_sample"] != sample_id
            or set(event.after["bottle_codes"]) != _bottle_codes
            or ("photo" in event.after) != ("photo" in observations)
            or any(event.after[key] != value for key, value in observations.items())
        ):
            raise DeliveryConflict(
                "This delivery identifier was already used for a different direct handover."
            )
    if event is None:
        event = _record_new_handover(
            actor,
            device,
            submission,
            snapshot,
            sample_id,
            observations,
            scope=_delivery_scope,
            capture_window=_capture_window,
            observed_at=_observed_at,
            bottle_codes=_bottle_codes,
        )
    if "photo" in observations:
        dispatch_photos.store_locked_photo(
            actor=actor,
            device=device,
            submission=submission,
            dispatch=event,
            kind=observations["photo"]["kind"],
            content=content,
            checksum=observations["photo"]["sha256"],
        )
    return event


def _record_new_handover(
    actor,
    device,
    submission,
    snapshot,
    sample_id,
    observations,
    *,
    scope,
    capture_window,
    observed_at,
    bottle_codes,
):
    if (
        submission.status != Submission.Status.ACCEPTED
        or snapshot is None
        or not submission.order_id
        or submission.snapshots.filter(
            outcome=SubmissionSnapshot.Outcome.ACCEPTED, number__gt=snapshot.number
        ).exists()
    ):
        raise DeliveryConflict(
            "Reload the shipment and check the accepted version before handover."
        )

    # As in dispatch, keep the submission and order locked through the audit insert.
    submission.order = Order.objects.select_for_update(no_key=True).get(pk=submission.order_id)
    sample = available_samples(submission, snapshot, lock_receipts=True).get(sample_id)
    if sample is None:
        raise DeliveryConflict({"sample_id": "This sample is unavailable for direct handover."})
    sampler_name, device_name = custody_name(actor), device.name
    if bottle_codes is not None:
        if set(sample["bottle_codes"]) != bottle_codes:
            raise DeliveryConflict("The saved handover must match every planned bottle code.")
        sampler_name, device_name = _check_capture_window(
            capture_window, scope, snapshot, sample_id, observed_at
        )
    return record_event(
        actor=actor,
        action=DIRECT_HANDOVER_ACTION,
        obj=submission,
        after={
            "snapshot": snapshot.number,
            "snapshot_id": str(snapshot.pk),
            "submission_sample": sample_id,
            **sample,
            "sampler_name": sampler_name,
            "sampler_id": actor.pk,
            "field_device_name": device_name,
            "field_device_id": device.pk,
            **observations,
        },
    )


def for_sample(submission, snapshot_id, sample_id):
    """Read the observation for an authorized shipment's exact sample and version."""
    if snapshot_id is None:
        return None
    return (
        history(submission)
        .filter(
            action=DIRECT_HANDOVER_ACTION,
            after__snapshot_id=str(snapshot_id),
            after__submission_sample=sample_id,
        )
        .first()
    )


def validate_confirmation(
    *, submission, snapshot, sample_id, handover_id, actor, relinquished_by, received_at, codes
):
    """Check an explicitly selected handover against the receiver's physical observations."""
    try:
        handover_id = UUID(str(handover_id))
    except ValueError as exc:
        raise ValidationError({"direct_handover_id": "Select a valid direct handover."}) from exc
    handover = for_sample(submission, snapshot.pk, sample_id)
    if handover is None or handover.pk != handover_id:
        raise ValidationError(
            {"direct_handover_id": "The selected handover does not belong to this accepted sample."}
        )
    if handover.actor_id == actor.pk:
        raise ValidationError(
            {"direct_handover_id": "A different person must confirm the sampler’s handover."}
        )
    if (
        not isinstance(relinquished_by, str)
        or relinquished_by.strip() != handover.after["sampler_name"]
    ):
        raise ValidationError(
            {"relinquished_by": "Enter the sampler’s name as recorded on the direct handover."}
        )
    if not set(handover.after["bottle_codes"]).issubset(codes):
        raise ValidationError(
            {
                "direct_handover_id": "Match every signed bottle code to a container before "
                "confirming this handover."
            }
        )
    observed_at = (
        parse_datetime(handover.after["handed_over_at"])
        if "handed_over_at" in handover.after
        else handover.occurred_at
    )
    # The receipt input displays and accepts minutes, while the handover is more precise.
    if received_at < observed_at.replace(second=0, microsecond=0):
        raise ValidationError(
            {"received_at": "Receipt cannot be earlier than the direct handover."}
        )
    return handover


def has_independent_receipt(submission, handover, *, lock=False):
    """Check for an unlinked physical receipt on the same order."""
    if not submission.order_id:
        return False
    identifiers = field_dispatch._direct_receipt_identifiers(submission.order_id, lock=lock)
    return handover.after["client_sample_id"].strip().casefold() in identifiers


def receipt_confirmation(submission, handover, sample, actor, containers_by_code):
    """Freeze the saved observations, with the order still locked and expected sample linked."""
    if has_independent_receipt(submission, handover, lock=True):
        raise ValidationError(
            {"direct_handover_id": "This sample already has an independent laboratory receipt."}
        )
    bottles = {
        code: {
            "condition": containers_by_code[code].condition,
            "lab_label": containers_by_code[code].label,
        }
        for code in handover.after["bottle_codes"]
    }
    if any(not bottle["condition"].strip() for bottle in bottles.values()):
        raise ValidationError(
            {"direct_handover_id": "Record the condition of each signed bottle before confirming."}
        )
    return {
        "handover_id": str(handover.pk),
        "receiver_name": custody_name(actor),
        "received_at": sample.received_at.isoformat(),
        "seal_condition": sample.seal_condition,
        "bottles": bottles,
    }


def handover_history(submission, *, events=None):
    """Read the sender observations and their receipt status on an authorized shipment."""
    if events is None:
        events = list(
            history(submission)
            .filter(action__in=(DIRECT_HANDOVER_ACTION, RECEIPT_ACTION))
            .order_by("-occurred_at", "-id")
        )
    else:
        events = [
            event
            for event in events
            if event.object_type == submission._meta.label_lower
            and event.object_id == str(submission.pk)
        ]
    handovers = [event for event in events if event.action == DIRECT_HANDOVER_ACTION]
    if not handovers:
        return []
    receipts = {
        event.after["submission_sample"]: event
        for event in events
        if event.action == RECEIPT_ACTION
    }
    independent_ids = (
        field_dispatch._direct_receipt_identifiers(submission.order_id, lock=False)
        if submission.order_id
        else set()
    )
    for event in handovers:
        receipt = receipts.get(event.after["submission_sample"])
        confirmation = receipt.after.get("direct_handover") if receipt else None
        event.confirmation = (
            confirmation if confirmation and confirmation["handover_id"] == str(event.pk) else None
        )
        event.confirmation_received_at = (
            parse_datetime(event.confirmation["received_at"]) if event.confirmation else None
        )
        event.confirmed_at = receipt.occurred_at if event.confirmation else None
        event.received_without_confirmation = event.confirmation is None and (
            receipt is not None
            or event.after["client_sample_id"].strip().casefold() in independent_ids
        )
    return handovers
