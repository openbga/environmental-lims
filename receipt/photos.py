"""The optional original photo a custodian attaches when receiving a sample.

The upload is untrusted data: its size and type are read from the bytes, never from the file
name or the browser's content type, and the stored bytes are the ones uploaded, unchanged."""

import hashlib

from django.core.exceptions import ValidationError

from .models import MAX_RECEIPT_PHOTO_BYTES, ReceiptPhoto

FIELD = "receipt_photo"
MAX_PHOTO_MIB = MAX_RECEIPT_PHOTO_BYTES // (1024 * 1024)
PHOTO_ACCEPT = ".jpg,.jpeg,.png"
PHOTO_HELP = (
    f"Optional. One still JPEG or PNG of the condition you see, up to {MAX_PHOTO_MIB} MiB and "
    "16 million pixels. Staff can download the original file from the sample's history; "
    "clients cannot."
)
# The page shows these on the field as soon as a file is chosen (static/js/receipt-photo.js), so a
# file larger than the request body limit never reaches the server; the server check still decides.
PHOTO_EMPTY = "The photo file is empty."
PHOTO_TOO_LARGE = f"Use a photo that is at most {MAX_PHOTO_MIB} MiB."


def read_receipt_photo(uploaded):
    """Return (content, sha256, content type) of a valid photo, or raise a field error."""
    from commercial.dispatch_photos import photo_content_type  # commercial imports receipt

    too_large = ValidationError({FIELD: PHOTO_TOO_LARGE})
    size = getattr(uploaded, "size", None)
    if size is not None and size > MAX_RECEIPT_PHOTO_BYTES:
        raise too_large
    try:
        uploaded.seek(0)
        content = uploaded.read(MAX_RECEIPT_PHOTO_BYTES + 1)
        uploaded.seek(0)
    except (AttributeError, OSError, ValueError) as exc:
        raise ValidationError({FIELD: "The photo file could not be read."}) from exc
    if not content:
        raise ValidationError({FIELD: PHOTO_EMPTY})
    if len(content) > MAX_RECEIPT_PHOTO_BYTES:
        raise too_large
    try:
        content_type = photo_content_type(content)
    except ValidationError as exc:
        raise ValidationError({FIELD: exc.message_dict.get("uploaded", exc.messages)}) from exc
    return bytes(content), hashlib.sha256(content).hexdigest(), content_type


def store_receipt_photo(*, actor, sample, custody_event, photo):
    """Save validated bytes with the receipt custody event, inside the receipt's transaction."""
    content, checksum, content_type = photo
    return ReceiptPhoto.objects.create(
        sample=sample,
        custody_event=custody_event,
        attached_by=actor,
        content=content,
        content_type=content_type,
        size=len(content),
        sha256=checksum,
    )


def audit_details(photo):
    return {
        "photo_id": photo.pk,
        "sha256": photo.sha256,
        "size": photo.size,
        "content_type": photo.content_type,
    }


def size_text(size):
    if size < 1024:
        return f"{size} bytes"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KiB"
    return f"{size / (1024 * 1024):.1f} MiB"


def sampler_photos(sample):
    """Photos the sampler attached to the handover of this received sample, oldest first.

    They stay with the handover on the client's submission. Each row is (photo, handover event,
    step label, submission id). Only handovers the receipt linked to this sample are read: the
    confirmed direct handover, and carrier dispatches of the planned bottles matched at receipt."""
    from commercial import direct_handover, field_dispatch
    from commercial.models import DispatchPhoto, Submission
    from core.models import AuditEvent

    # Only a chain of custody opened from a client submission can have a sampler's handover.
    submission_id = (
        Submission.objects.filter(order_id=sample.order_id).values_list("pk", flat=True).first()
    )
    if submission_id is None:
        return []
    receipt = (
        AuditEvent.objects.filter(
            object_type="commercial.submission",
            object_id=str(submission_id),
            action=direct_handover.RECEIPT_ACTION,
            after__sample_id=str(sample.pk),
        )
        .only("object_id", "after")
        .first()
    )
    if receipt is None:
        return []
    steps = {}
    handover = receipt.after.get("direct_handover") or {}
    if handover.get("handover_id"):
        steps[handover["handover_id"]] = "direct handover"
    codes = [link["planned_code"] for link in receipt.after.get("planned_bottle_links", [])]
    if codes:
        dispatches = AuditEvent.objects.filter(
            object_type="commercial.submission",
            object_id=str(submission_id),
            action=field_dispatch.DISPATCH_ACTION,
            after__snapshot=receipt.after.get("snapshot"),
            after__bottle_codes__has_any_keys=codes,
        ).values_list("pk", flat=True)
        steps.update({str(pk): "carrier dispatch" for pk in dispatches})
    if not steps:
        return []
    photos = (
        DispatchPhoto.objects.filter(dispatch_id__in=list(steps))
        .select_related("dispatch__actor")
        .order_by("uploaded_at", "pk")
    )
    return [
        (photo, photo.dispatch, steps[str(photo.dispatch_id)], submission_id) for photo in photos
    ]
