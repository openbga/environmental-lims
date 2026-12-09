"""Record a connected sampler's handover of a whole sample to laboratory intake."""

from collections import defaultdict
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.dateparse import parse_datetime

from core.audit import record_event
from receipt.models import Order
from receipt.services import custody_name

from . import field_devices, field_dispatch
from .models import Submission, SubmissionSnapshot
from .selectors import history

DIRECT_HANDOVER_ACTION = "submission.direct_handover"
RECEIPT_ACTION = "submission.sample_received"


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


@transaction.atomic
def record_handover(
    *, actor, browser_id, submission_id, snapshot_number, sample_id, condition, seal_numbers=""
):
    """Record the sampler's observation without creating a laboratory receipt."""
    actor = field_devices._lock_client_actor(actor)
    device = field_devices._lock_active_device(actor, browser_id)
    submission = Submission.objects.select_for_update().get(
        pk=submission_id, client_id=actor.client_id
    )
    snapshot = submission.snapshots.filter(outcome=SubmissionSnapshot.Outcome.ACCEPTED).last()
    if (
        submission.status != Submission.Status.ACCEPTED
        or snapshot is None
        or snapshot.number != snapshot_number
        or not submission.order_id
    ):
        raise ValidationError("Reload the shipment and check the accepted version before handover.")

    # As in dispatch, keep the submission and order locked through the audit insert.
    submission.order = Order.objects.select_for_update(no_key=True).get(pk=submission.order_id)
    sample = available_samples(submission, snapshot, lock_receipts=True).get(sample_id)
    if sample is None:
        raise ValidationError({"sample_id": "This sample is unavailable for direct handover."})
    condition = field_dispatch._observation(
        "condition", "bottle condition", condition, max_length=160
    )
    seals = field_dispatch._observation(
        "seal_numbers", "observed seal numbers", seal_numbers, max_length=500, required=False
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
            "sampler_name": custody_name(actor),
            "sampler_id": actor.pk,
            "field_device_name": device.name,
            "field_device_id": device.pk,
            "condition": condition,
            "seal_numbers": seals,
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
    # The receipt input displays and accepts minutes, while the sender event records seconds.
    if received_at < handover.occurred_at.replace(second=0, microsecond=0):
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
