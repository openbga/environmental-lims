"""Unplanned field collections: the choices a sampler carries offline, and sending one.

The browser keeps the prepared choices and the saved collection. Preparation writes nothing.
Sending turns one saved collection into a submitted chain of custody in one transaction: a
draft, its sample, the keyed field collection and the frozen version sent from the registered
browser. The laboratory then accepts and receives it as any portal submission.
"""

from datetime import UTC, datetime
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction

from core.audit import record_event
from core.models import AuditEvent
from receipt.models import Project, Sample

from . import field_devices, field_labels, submissions
from .models import FieldCollectionDelivery, Submission

NEW_COLLECTION_CONFLICT = "submission.new_collection_delivery_conflict"
_CONFLICT_REASON = "This delivery identifier was already used with different collection details."


def eligible_projects(actor):
    """The projects the portal offers this account for a new submission."""
    return Project.objects.filter(
        client_id=actor.client_id,
        client__users=actor,
        client__users__is_active=True,
        client__is_active=True,
        is_active=True,
    )


def sources_by_matrix():
    """Which sample sources the portal accepts for each matrix (Sample.source_matches)."""
    return {matrix: list(sources) for matrix, sources in Sample.SOURCES_BY_MATRIX.items()}


def _utc(value):
    return value.astimezone(UTC).isoformat() if value is not None else None


def _field_codes(entry):
    return field_labels.collection_codes(
        entry.get("field_labels"), sum(row["quantity"] for row in entry["containers"])
    )


def entry_content(project_id, entry):
    """What a delivery says, in one comparable shape. Times are UTC instants."""
    content = {
        "project_id": int(project_id),
        "client_sample_id": entry["client_sample_id"],
        "sample_type": entry["sample_type"],
        "matrix": entry["matrix"],
        "source_type": entry["source_type"],
        "collection_type": entry["collection_type"],
        "time_zone": entry["time_zone"],
        "collection_started_at": _utc(entry["collection_started_at"]),
        "collected_at": _utc(entry["collected_at"]),
        "collector_name": entry["collector_name"],
        "collection_location": entry["collection_location"],
        "tests": sorted(test.pk for test in entry["tests"]),
        "containers": [
            {
                "description": row["description"],
                "preservation": row["preservation"],
                "quantity": row["quantity"],
            }
            for row in entry["containers"]
        ],
    }
    if codes := _field_codes(entry):
        content["field_labels"] = codes
    if photo := entry.get("photo"):
        content["delivery_photo"] = {"kind": photo.kind, "sha256": photo.sha256}
    return content


def _declared_instant(value):
    if not value:
        return None
    return datetime.fromisoformat(value["iso"]).astimezone(UTC).isoformat()


def declared_content(snapshot):
    """The content a version sent whole from the field declared, in `entry_content`'s shape."""
    data = snapshot.data
    [sample] = data["samples"]
    content = {
        "project_id": data["project"]["id"],
        "client_sample_id": sample["client_sample_id"],
        "sample_type": sample["sample_type"],
        "matrix": sample["matrix"],
        "source_type": sample["source_type"],
        "collection_type": sample["collection_type"],
        "time_zone": sample.get("collection_time_zone"),
        "collection_started_at": _declared_instant(sample["collection_started_at"]),
        "collected_at": _declared_instant(sample["collected_at"]),
        "collector_name": sample["collector_name"],
        "collection_location": sample["collection_location"],
        "tests": sorted(test["id"] for test in sample["tests"]),
        "containers": [
            {
                "description": row["description"],
                "preservation": row["preservation"],
                "quantity": row["quantity"],
            }
            for row in sample["containers"]
        ],
    }
    if sample.get("field_labels"):
        content["field_labels"] = [
            code for row in sample["containers"] for code in row["bottle_codes"]
        ]
    return content


def delivery_identifier(value):
    try:
        return UUID(str(value))
    except ValueError as exc:
        raise ValidationError({"delivery_id": "A valid delivery identifier is required."}) from exc


def _original_version(submission, delivery_id):
    """The first version, when it was sent whole from the field under this identifier."""
    first = submission.snapshots.filter(number=1).first()
    field = (first.data.get("field_submission") or {}) if first else {}
    return first if field.get("delivery_id") == str(delivery_id) else None


def _retry(*, actor, device, delivery, attempt):
    """Confirm an identical retry; keep the original and record a different one once."""
    submission = Submission.objects.select_for_update().get(
        pk=delivery.event.object_id, client_id=actor.client_id
    )
    original = _original_version(submission, delivery.delivery_id)
    content = declared_content(original) if original is not None else None
    if content is not None and "delivery_photo" in delivery.event.after:
        content["delivery_photo"] = delivery.event.after["delivery_photo"]
    if attempt is not None and attempt == content:
        return "replayed", submission
    # Without an original new-collection version the identifier was first used for a planned
    # collection on this device: there is no different new collection to point the sampler to.
    outcome = "conflict" if original is not None else "identifier-used"
    reference = {
        "delivery_id": str(delivery.delivery_id),
        "field_device_id": device.pk,
        "submission_number": submission.number,
    }
    after = {**(attempt or {"unreadable": True}), **reference}
    if not AuditEvent.objects.filter(
        action=NEW_COLLECTION_CONFLICT,
        object_type=submission._meta.label_lower,
        object_id=str(submission.pk),
        after=after,
    ).exists():
        record_event(
            actor=actor,
            action=NEW_COLLECTION_CONFLICT,
            obj=submission,
            before={**(content or {}), **reference},
            after=after,
            reason=_CONFLICT_REASON,
        )
    return outcome, submission


@transaction.atomic
def send_new_collection(
    *, actor, browser_id, project_id, delivery_id, read_entry, delivery_clock=None
):
    """Record a saved unplanned collection as a submitted chain of custody, or confirm it.

    `read_entry(retry)` returns the checked entry (`FieldNewCollectionForm.entry`) or raises
    ValidationError. A retry under a recorded identifier is read leniently and compared with
    the version first sent; a refused first delivery writes nothing. Returns (outcome,
    submission) with outcome "recorded", "replayed", "conflict" or "identifier-used" (the
    identifier belongs to a planned collection, not to a version sent as a new collection).
    """
    actor = field_devices._lock_client_actor(actor)
    device = field_devices._lock_active_device(actor, browser_id)
    delivery_id = delivery_identifier(delivery_id)
    delivery = (
        FieldCollectionDelivery.objects.select_related("event")
        .filter(device=device, delivery_id=delivery_id)
        .first()
    )
    if delivery is not None:
        try:
            attempt = entry_content(project_id, read_entry(retry=True))
        except ValidationError:
            attempt = None
        return _retry(actor=actor, device=device, delivery=delivery, attempt=attempt)

    project = Project.objects.get(pk=project_id, client_id=actor.client_id)
    entry = read_entry(retry=False)
    codes = _field_codes(entry)
    submission = submissions.create_submission(
        actor=actor, token=None, project=project, coc_from_number=True
    )
    sample = submissions.save_sample(
        actor=actor,
        submission_id=submission.pk,
        expected_revision=submission.revision,
        tests=entry["tests"],
        containers=entry["containers"],
        client_sample_id=entry["client_sample_id"],
        sample_type=entry["sample_type"],
        matrix=entry["matrix"],
        source_type=entry["source_type"],
        collection_type=entry["collection_type"],
        collector_name=entry["collector_name"],
        collection_location=entry["collection_location"],
    )
    submission.refresh_from_db(fields=["revision"])
    field_devices.record_collection(
        actor=actor,
        browser_id=browser_id,
        submission_id=submission.pk,
        sample_id=sample.pk,
        expected_revision=submission.revision,
        collection_started_at=entry["collection_started_at"],
        collected_at=entry["collected_at"],
        collector_name=entry["collector_name"],
        collection_location=entry["collection_location"],
        delivery_id=delivery_id,
        time_zone=entry["time_zone"],
        delivery_clock=delivery_clock,
        photo=entry.get("photo"),
    )
    if codes:
        delivery = FieldCollectionDelivery.objects.select_related("event").get(
            device=device, delivery_id=delivery_id
        )
        field_labels._assign_codes(
            client_id=submission.client_id, collection=delivery.event, codes=codes
        )
    submission = Submission.objects.select_for_update().get(pk=submission.pk)
    submissions._submit_locked_submission(
        actor=actor,
        submission=submission,
        expected_revision=submission.revision,
        field_device=device,
        field_delivery_id=delivery_id,
    )
    return "recorded", submission
