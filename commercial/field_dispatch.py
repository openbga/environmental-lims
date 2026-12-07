"""Record a sampler's connected handover of accepted bottles to a common carrier."""

from django.core.exceptions import ValidationError
from django.core.validators import ProhibitNullCharactersValidator
from django.db import transaction
from django.db.models import OuterRef, Subquery, TextField
from django.db.models.functions import Cast

from core.audit import record_event
from core.models import AuditEvent
from receipt.models import Order, Sample

from . import field_devices
from .models import Submission, SubmissionSnapshot
from .selectors import history

DISPATCH_ACTION = "submission.carrier_dispatched"


def dispatch_events(submission):
    """Read dispatches on a shipment the caller has authorized."""
    return history(submission).filter(action=DISPATCH_ACTION).order_by("-occurred_at", "-id")


def receipt_handover(submission, declaration):
    """Read carrier handovers for the authorized expected sample's accepted bottle plan."""
    planned_codes = set(declaration["planned_bottle_codes"])
    if not planned_codes:
        return None
    events = dispatch_events(submission).filter(
        after__snapshot_id=declaration["snapshot_id"],
        after__bottle_codes__has_any_keys=list(planned_codes),
    )
    rows = []
    dispatched_codes = set()
    carriers = set()
    for details in events.values_list("after", flat=True):
        codes = [code for code in details["bottle_codes"] if code in planned_codes]
        rows.append(
            {"carrier": details["carrier"], "tracking": details["tracking"], "codes": codes}
        )
        dispatched_codes.update(codes)
        carriers.add(details["carrier"])
    if not rows:
        return None

    # Legacy declarations can have uncoded bottles. Matching every known code alone would
    # incorrectly assign those bottles to the same carrier.
    complete_plan = len(planned_codes) == len(declaration["planned_bottle_codes"]) and all(
        len(group.get("bottle_codes", ())) == group.get("quantity")
        for group in declaration["containers"]
    )
    carrier = None
    if complete_plan and dispatched_codes == planned_codes and len(carriers) == 1:
        carrier = rows[0]["carrier"]
    return {"dispatches": rows, "carrier": carrier}


def _direct_receipt_identifiers(order_id, *, lock):
    # Direct order receipts have no expected-sample link. Match only on this order, using
    # both the identity entered at receipt and its possibly corrected current value.
    original_id = AuditEvent.objects.filter(
        object_type=Sample._meta.label_lower,
        object_id=Cast(OuterRef("pk"), TextField()),
        action="sample.received",
    ).values("after__client_sample_id")[:1]
    samples = Sample.objects.filter(order_id=order_id, submission_sample__isnull=True)
    if lock:
        # Identity corrections lock the sample, independently of the order's receipt lock.
        samples = samples.select_for_update(of=("self",), no_key=True)
    samples = samples.annotate(as_received=Subquery(original_id)).order_by("pk")
    return {
        value.strip().casefold()
        for ids in samples.values_list("client_sample_id", "as_received")
        for value in ids
        if value
    }


def dispatch_groups(submission, snapshot, *, lock_receipts=False):
    """Offer frozen bottle codes for collected samples still awaiting laboratory receipt."""
    if (
        submission.status != Submission.Status.ACCEPTED
        or snapshot is None
        or snapshot.submission_id != submission.pk
        or snapshot.outcome != SubmissionSnapshot.Outcome.ACCEPTED
        or not submission.order_id
        or submission.order.is_cancelled
    ):
        return

    awaiting_receipt = set(
        submission.samples.filter(sample__isnull=True).values_list("pk", flat=True)
    )
    direct_receipts = _direct_receipt_identifiers(submission.order_id, lock=lock_receipts)
    dispatched = {
        code
        for codes in dispatch_events(submission).values_list("after__bottle_codes", flat=True)
        for code in codes
    }
    for sample in snapshot.data.get("samples", []):
        if (
            sample["id"] not in awaiting_receipt
            or not sample.get("collected_at")
            or sample["client_sample_id"].strip().casefold() in direct_receipts
        ):
            continue
        for container in sample.get("containers", []):
            codes = [code for code in container.get("bottle_codes", []) if code not in dispatched]
            if codes:
                yield sample, container, codes


def dispatch_choices(submission, snapshot):
    """Describe individual available bottles in declaration order."""
    for sample, container, codes in dispatch_groups(submission, snapshot):
        details = [sample["client_sample_id"], container["description"]]
        if container.get("preservation"):
            details.append(container["preservation"])
        for code in codes:
            yield code, " · ".join([code, *details])


def _observation(field, value, *, max_length, required=True):
    if not isinstance(value, str):
        raise ValidationError({field: "Enter text for this field."})
    value = value.strip()
    if required and not value:
        raise ValidationError({field: "This field is required."})
    if len(value) > max_length:
        raise ValidationError({field: f"Enter at most {max_length} characters."})
    try:
        ProhibitNullCharactersValidator()(value)
    except ValidationError as exc:
        raise ValidationError({field: exc}) from exc
    return value


@transaction.atomic
def record_dispatch(
    *,
    actor,
    browser_id,
    submission_id,
    snapshot_number,
    bottle_codes,
    carrier,
    tracking,
    condition,
    seal_numbers="",
):
    """Sign one dispatch at handover time. The carrier is identified by name and tracking."""
    actor = field_devices._lock_client_actor(actor)
    device = field_devices._lock_active_device(actor, browser_id)
    # Receipt, cancellation and other dispatches must agree on the disposition of every bottle.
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
        raise ValidationError("Reload the shipment and check the accepted version before dispatch.")

    if not isinstance(bottle_codes, (list, tuple)) or not bottle_codes:
        raise ValidationError({"bottle_codes": "Select at least one bottle to dispatch."})
    if not all(isinstance(code, str) for code in bottle_codes):
        raise ValidationError({"bottle_codes": "Choose codes from the accepted declaration."})
    selected = set(bottle_codes)
    if len(selected) != len(bottle_codes):
        raise ValidationError({"bottle_codes": "Select each bottle only once."})
    # A direct order receipt does not take the submission lock. Wait for the order as well
    # before checking existing receipts; retain both locks through the dispatch insert.
    submission.order = Order.objects.select_for_update(no_key=True).get(pk=submission.order_id)
    codes = [
        code
        for _, _, available in dispatch_groups(submission, snapshot, lock_receipts=True)
        for code in available
        if code in selected
    ]
    if len(codes) != len(selected):
        raise ValidationError(
            {
                "bottle_codes": "One or more selected bottles are unavailable for dispatch. "
                "Review the available bottles and the recorded dispatches."
            }
        )

    return record_event(
        actor=actor,
        action=DISPATCH_ACTION,
        obj=submission,
        after={
            "snapshot": snapshot.number,
            "snapshot_id": str(snapshot.pk),
            "sampler_name": actor.get_full_name() or actor.get_username(),
            "sampler_id": actor.pk,
            "field_device_name": device.name,
            "field_device_id": device.pk,
            "bottle_codes": codes,
            "carrier": _observation("carrier", carrier, max_length=160),
            "tracking": _observation("tracking", tracking, max_length=160),
            "condition": _observation("condition", condition, max_length=160),
            "seal_numbers": _observation(
                "seal_numbers", seal_numbers, max_length=500, required=False
            ),
        },
    )
