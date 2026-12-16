"""Keep original photographs a sampler attaches to a recorded field collection.

A collection is the `submission.sample_collected` audit event its registered browser recorded.
Photos hang on that event: they change nothing in the observations, the submitted versions or
their stored custody sheets. The checks are those of handover photos (`dispatch_photos`).
"""

from datetime import datetime
from zoneinfo import ZoneInfo

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Prefetch, prefetch_related_objects

from core.audit import record_event

from . import dispatch_photos, field_devices, submissions
from .models import CollectionPhoto, FieldDevice, Submission
from .selectors import history

COLLECTION_ACTION = "submission.sample_collected"
PHOTO_ADDED_ACTION = "submission.collection_photo_added"
MAX_PHOTOS_PER_COLLECTION = dispatch_photos.MAX_PHOTOS_PER_DISPATCH


def collection_events(submission):
    """Field collections recorded on an already authorized shipment, oldest first."""
    return (
        history(submission)
        .filter(action=COLLECTION_ACTION, after__has_key="field_device_id")
        .order_by("occurred_at", "pk")
    )


def get_collection(*, submission, collection_id):
    """Find a recorded field collection on an already authorized shipment."""
    return collection_events(submission).get(pk=collection_id)


@transaction.atomic
def add_collection_photo(
    *, actor, browser_id, submission_id, collection_id, kind, uploaded, sha256
):
    """Attach original bytes from the collection's sampler and registration, or confirm a retry."""
    actor = field_devices._lock_client_actor(actor)
    device = field_devices._lock_active_device(actor, browser_id)
    # Keep ownership and the per-collection limit stable through the insert and audit event.
    submission = Submission.objects.select_for_update(no_key=True).get(
        pk=submission_id, client_id=actor.client_id
    )
    collection = get_collection(submission=submission, collection_id=collection_id)
    if collection.actor_id != actor.pk or collection.after.get("field_device_id") != device.pk:
        raise PermissionDenied(
            "Use the account and browser registration that recorded this collection."
        )

    return store_locked_photo(
        actor=actor,
        device=device,
        submission=submission,
        collection=collection,
        photo=prepare_photo(kind=kind, uploaded=uploaded, sha256=sha256),
    )


def prepare_photo(*, kind, uploaded, sha256):
    """Validate the original once, including its bytes on a delivery retry."""
    content, checksum = dispatch_photos.read_photo(
        kind=kind, uploaded=uploaded, sha256=sha256, kinds=CollectionPhoto.Kind.values
    )
    # Say what is wrong with the file itself before any limit on the collection.
    return CollectionPhoto(
        kind=kind,
        sha256=checksum,
        content=content,
        content_type=dispatch_photos.photo_content_type(content),
        size=len(content),
    )


def store_locked_photo(*, actor, device, submission, collection, photo):
    """The caller holds the registration and shipment locks and has checked the original."""
    photos = CollectionPhoto.objects.filter(collection=collection)
    existing = photos.filter(sha256=photo.sha256).first()
    if existing is not None:
        if (
            bytes(CollectionPhoto.objects.with_content().get(pk=existing.pk).content)
            != photo.content
        ):
            raise ValidationError({"sha256": "This checksum belongs to a different photo."})
        if existing.kind != photo.kind:
            raise ValidationError(
                {"kind": "This photo was already attached with a different type."}
            )
        return existing, False
    if photos.count() >= MAX_PHOTOS_PER_COLLECTION:
        raise ValidationError(
            f"Attach at most {MAX_PHOTOS_PER_COLLECTION} photos per collection. "
            "The photos already attached are kept."
        )

    photo.collection = collection
    photo.device = device
    photo.save(force_insert=True)
    record_event(
        actor=actor,
        action=PHOTO_ADDED_ACTION,
        obj=submission,
        after={
            "collection_id": str(collection.pk),
            "sample_id": collection.after.get("sample_id"),
            "client_sample_id": collection.after.get("client_sample_id"),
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


def load_photo_metadata(collections):
    """Attach `sampler_photos` (metadata only, in arrival order) to authorized collection events."""
    prefetch_related_objects(
        collections,
        Prefetch(
            "collection_photos",
            queryset=CollectionPhoto.objects.only(
                "collection_id", "kind", "uploaded_at", "size"
            ).order_by("uploaded_at", "pk"),
            to_attr="sampler_photos",
        ),
    )
    return collections


def _collected(after):
    try:
        instant = datetime.fromisoformat(after["collected_at"])
    except KeyError, TypeError, ValueError:
        return None
    zone_key = field_devices.historical_zone_key(after.get("time_zone"))
    zone = ZoneInfo(zone_key) if zone_key in field_devices.collection_time_zones() else None
    return submissions.declared_time(instant, zone)


def collection_rows(submission):
    """The shipment's field collections with their photos, for the client's shipment page."""
    events = load_photo_metadata(list(collection_events(submission)))
    devices = FieldDevice.objects.filter(
        client_id=submission.client_id, pk__in={event.after["field_device_id"] for event in events}
    ).in_bulk()
    for event in events:
        event.collected = _collected(event.after)
        device = devices.get(event.after["field_device_id"])
        event.device_name = device.name if device else ""
    return events


def accepted_collection(submission, snapshot_id, sample_id):
    """The field collection an accepted version declared for one sample, with its photos."""
    if snapshot_id is None:
        return None
    snapshot = submission.snapshots.filter(pk=snapshot_id).first()
    if snapshot is None:
        return None
    event = submissions._submitted_field_collection(submission, snapshot, sample_id)
    if event is None or "field_device_id" not in event.after:
        return None
    # A draft edit can reuse the same row for a different site or an uncollected plan.
    # Use the frozen identity and times. Earlier photos still belong in shipment history.
    row = next((s for s in snapshot.data["samples"] if s["id"] == sample_id), None)
    if not row or not row.get("collection_time_zone"):
        return None
    details = event.after
    if any(row[key] != details.get(key) for key in ("client_sample_id", "collection_location")):
        return None
    # Older connected entries recorded the interval but omitted the collection type.
    if "collection_type" not in details:
        kind = "composite" if details.get("collection_started_at") else "grab"
        details = {**details, "collection_type": kind}
    if not submissions._matches_declared_collection(row, details):
        return None
    return load_photo_metadata([event])[0]
