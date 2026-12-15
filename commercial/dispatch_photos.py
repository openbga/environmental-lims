"""Keep original photographs with the recorded custody handover they show."""

import hashlib
import io
import re

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from PIL import Image

from core.audit import record_event
from core.lab_profile import _strict_decoding
from core.models import AuditEvent

from . import direct_handover, field_devices, field_dispatch
from .models import MAX_DISPATCH_PHOTO_BYTES as MAX_PHOTO_BYTES
from .models import DispatchPhoto, Submission, SubmissionSnapshot
from .selectors import history

MAX_PHOTO_PIXELS = 16_000_000
MAX_PHOTOS_PER_DISPATCH = 6
PHOTO_FORMATS = {"JPEG": "image/jpeg", "PNG": "image/png"}
PHOTO_ADDED_ACTION = "submission.dispatch_photo_added"
_PNG_IEND = bytes.fromhex("00000000 49454e44 ae426082")  # Empty data, IEND type and CRC.


def get_dispatch(*, submission, dispatch_id):
    """Find a recorded handover and its accepted version on an already authorized shipment."""
    dispatch = history(submission).get(
        pk=dispatch_id,
        action__in=(field_dispatch.DISPATCH_ACTION, direct_handover.DIRECT_HANDOVER_ACTION),
    )
    snapshot_id = (
        submission.snapshots.filter(
            number=dispatch.after.get("snapshot"), outcome=SubmissionSnapshot.Outcome.ACCEPTED
        )
        .values_list("pk", flat=True)
        .first()
    )
    if snapshot_id is None or str(snapshot_id) != dispatch.after.get("snapshot_id"):
        raise AuditEvent.DoesNotExist
    return dispatch


def read_photo(*, kind, uploaded, sha256, kinds=DispatchPhoto.Kind.values):
    if kind not in kinds:
        raise ValidationError({"kind": "Choose a photo kind."})
    if not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", sha256):
        raise ValidationError({"sha256": "A valid SHA-256 checksum is required."})
    if uploaded is None:
        raise ValidationError({"uploaded": "Choose a photo to upload."})
    too_large = ValidationError(
        {"uploaded": f"Use a photo that is at most {MAX_PHOTO_BYTES // (1024 * 1024)} MiB."}
    )
    if uploaded.size > MAX_PHOTO_BYTES:
        raise too_large
    try:
        uploaded.seek(0)
        content = uploaded.read(MAX_PHOTO_BYTES + 1)
    except (OSError, ValueError) as exc:
        raise ValidationError({"uploaded": "The photo file could not be read."}) from exc
    if not content:
        raise ValidationError({"uploaded": "The photo file is empty."})
    if len(content) > MAX_PHOTO_BYTES:
        raise too_large
    checksum = hashlib.sha256(content).hexdigest()
    if checksum != sha256.lower():
        raise ValidationError({"sha256": "The checksum does not match the uploaded photo."})
    return content, checksum


def read_delivery_photo(photo, uploaded):
    """Bind the saved observations to the checksum of the original bytes."""
    if not isinstance(photo, dict) or photo.keys() != {"kind", "sha256"}:
        raise ValidationError("Send the handover photo kind and checksum.")
    content, checksum = read_photo(uploaded=uploaded, **photo)
    return {"kind": photo["kind"], "sha256": checksum}, content


def photo_content_type(content):
    invalid = ValidationError({"uploaded": "Upload a readable, still JPEG or PNG photo."})
    too_many_pixels = ValidationError({"uploaded": "Use a photo with at most 16 million pixels."})
    try:
        with _strict_decoding():
            with (
                io.BytesIO(content) as source,
                Image.open(source, formats=tuple(PHOTO_FORMATS)) as image,
            ):
                image_format = image.format
                if image_format not in PHOTO_FORMATS or getattr(image, "n_frames", 1) != 1:
                    raise invalid
                if image.width * image.height > MAX_PHOTO_PIXELS:
                    raise too_many_pixels
                image.verify()
                # Pillow stops before the IEND checksum. Verify the chunk ends the file intact.
                if image_format == "PNG" and (
                    source.tell() != len(content) - 4 or not content.endswith(_PNG_IEND)
                ):
                    raise invalid
            # PNG verification checks the file structure. Open it again to decode all pixels.
            with Image.open(io.BytesIO(content), formats=(image_format,)) as image:
                image.load()
    except Image.DecompressionBombError as exc:
        raise too_many_pixels from exc
    except ValidationError:
        raise
    except Exception as exc:  # Pillow uses several exception types for damaged images.
        raise invalid from exc
    return PHOTO_FORMATS[image_format]


@transaction.atomic
def add_dispatch_photo(*, actor, browser_id, submission_id, dispatch_id, kind, uploaded, sha256):
    """Attach original bytes from the handover's sampler and device, or confirm a retry."""
    actor = field_devices._lock_client_actor(actor)
    device = field_devices._lock_active_device(actor, browser_id)
    # Keep ownership and the per-handover limit stable through the insert and audit event.
    submission = Submission.objects.select_for_update(no_key=True).get(
        pk=submission_id, client_id=actor.client_id
    )
    dispatch = get_dispatch(submission=submission, dispatch_id=dispatch_id)
    if dispatch.actor_id != actor.pk or dispatch.after.get("field_device_id") != device.pk:
        raise PermissionDenied(
            "Use the account and browser registration that recorded this handover."
        )

    content, checksum = read_photo(kind=kind, uploaded=uploaded, sha256=sha256)
    return store_locked_photo(
        actor=actor,
        device=device,
        submission=submission,
        dispatch=dispatch,
        kind=kind,
        content=content,
        checksum=checksum,
    )


def store_locked_photo(*, actor, device, submission, dispatch, kind, content, checksum):
    """Store verified bytes under the caller's actor, registration and shipment locks."""
    photos = DispatchPhoto.objects.filter(dispatch=dispatch)
    existing = photos.filter(sha256=checksum).first()
    if existing is not None:
        if existing.content != content:
            raise ValidationError({"sha256": "This checksum belongs to a different photo."})
        if existing.kind != kind:
            raise ValidationError(
                {"kind": "This photo was already attached with a different kind."}
            )
        return existing, False
    if photos.count() >= MAX_PHOTOS_PER_DISPATCH:
        raise ValidationError(f"Attach at most {MAX_PHOTOS_PER_DISPATCH} photos per handover.")

    photo = photos.create(
        dispatch=dispatch,
        device=device,
        kind=kind,
        content=content,
        sha256=checksum,
        size=len(content),
        content_type=photo_content_type(content),
    )
    record_event(
        actor=actor,
        action=PHOTO_ADDED_ACTION,
        obj=submission,
        after={
            "dispatch_id": str(dispatch.pk),
            "snapshot": dispatch.after["snapshot"],
            "snapshot_id": dispatch.after["snapshot_id"],
            "photo_id": str(photo.pk),
            "kind": photo.kind,
            "sha256": photo.sha256,
            "size": photo.size,
            "content_type": photo.content_type,
            "uploader_name": actor.get_full_name() or actor.get_username(),
            "field_device_name": device.name,
            "field_device_id": device.pk,
        },
    )
    return photo, True
