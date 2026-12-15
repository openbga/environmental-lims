"""Manage browser registrations, record field collections and send field shipments."""

import re
from collections import defaultdict
from datetime import UTC, datetime
from functools import cache
from uuid import UUID
from zoneinfo import available_timezones

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import ProhibitNullCharactersValidator
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from core.audit import record_event
from core.models import AuditEvent

from . import field_position, field_readings, submissions
from .models import FieldCollectionDelivery, FieldDevice, Submission, SubmissionSample
from .permissions import INTAKE_ROLES, require_client_user, require_role

COLLECTION_DELIVERY_CONFLICT = "submission.collection_delivery_conflict"


@cache
def collection_time_zones():
    """Return the installed IANA keys accepted for field collection."""
    return frozenset(available_timezones())


def historical_zone_key(label):
    """Recover a zone key when an older receipt saved Django's fixed-offset abbreviation."""
    if not isinstance(label, str):
        return ""
    if re.fullmatch(r"[+-][0-9]{2}", label):
        hours = int(label)
        key = f"Etc/GMT{-hours:+d}" if hours else "UTC"
        if key in collection_time_zones():
            return key
    return label


def current_device(user, browser_id):
    """Read this account's registration for its current client, including a revocation."""
    if not user.is_authenticated or not user.is_active or user.client_id is None:
        return None
    try:
        browser_id = UUID(str(browser_id))
    except ValueError:
        return None
    return FieldDevice.objects.filter(
        owner=user,
        client_id=user.client_id,
        owner__is_active=True,
        owner__client_id=F("client_id"),
        browser_id=browser_id,
    ).first()


def client_collection_samples(actor):
    """Read samples owned by the current active account's client."""
    require_client_user(actor)
    return SubmissionSample.objects.filter(
        submission__client_id=actor.client_id,
        submission__client__users__pk=actor.pk,
        submission__client__users__is_active=True,
    )


def collection_candidates(actor):
    return client_collection_samples(actor).filter(
        submission__status=Submission.Status.DRAFT,
        collected_at__isnull=True,
        sample__isnull=True,
    )


def collection_is_eligible(sample):
    # A planned collection date is optional on a sample that has not been collected.
    return (
        sample.submission.status == Submission.Status.DRAFT
        and sample.collected_at is None
        and sample.sample_id is None
    )


def _lock_actor(actor):
    actor = get_user_model().objects.select_for_update(no_key=True).filter(pk=actor.pk).first()
    if actor is None:
        raise PermissionDenied("This action requires an active account.")
    return actor


def _lock_client_actor(actor):
    require_client_user(actor)
    requested_client = actor.client_id
    actor = _lock_actor(actor)
    require_client_user(actor)
    if actor.client_id != requested_client:
        raise PermissionDenied("The client account has changed. Reload the page and try again.")
    return actor


def _lock_active_device(actor, browser_id):
    try:
        browser_id = UUID(str(browser_id))
    except ValueError as exc:
        raise PermissionDenied("An active field device registration is required.") from exc
    device = (
        FieldDevice.objects.select_for_update()
        .filter(owner=actor, client_id=actor.client_id, browser_id=browser_id)
        .first()
    )
    if device is None or device.revoked_at is not None:
        raise PermissionDenied("An active field device registration is required.")
    return device


def _device_state(device):
    return {
        "owner": device.owner_id,
        "client": device.client_id,
        "name": device.name,
        "registered_at": device.registered_at.isoformat(),
        "revoked_at": device.revoked_at.isoformat() if device.revoked_at else None,
        "revoked_by": device.revoked_by_id,
    }


@transaction.atomic
def register_device(*, actor, browser_id, name):
    # Hold the account's current client assignment through registration, including the first
    # request for a browser for which there is no device row to lock yet.
    actor = _lock_client_actor(actor)
    try:
        browser_id = UUID(str(browser_id))
    except ValueError as exc:
        raise ValidationError({"browser_id": "A valid browser identifier is required."}) from exc
    try:
        name = FieldDevice._meta.get_field("name").clean((name or "").strip(), None)
        ProhibitNullCharactersValidator()(name)
    except ValidationError as exc:
        raise ValidationError({"name": exc}) from exc

    device, created = FieldDevice.objects.select_for_update().get_or_create(
        owner=actor, client_id=actor.client_id, browser_id=browser_id, defaults={"name": name}
    )
    if created:
        record_event(
            actor=actor, action="field_device.registered", obj=device, after=_device_state(device)
        )
    elif device.revoked_at is not None:
        raise ValidationError({"name": "The laboratory revoked this registration."})
    elif device.name != name:
        raise ValidationError({"name": "This browser is already registered with a different name."})
    return device


def field_shipment_blocker(submission):
    """Check readiness for field sending on a shipment the caller has already authorized."""
    try:
        submissions._validate_submission_for_sending(submission, from_field=True)
    except ValidationError as exc:
        return " ".join(exc.messages)
    except PermissionDenied as exc:
        return str(exc)
    return None


@transaction.atomic
def submit_field_shipment(*, actor, browser_id, submission_id, expected_revision):
    """Freeze and send the reviewed draft from the caller's active field registration."""
    actor = _lock_client_actor(actor)
    device = _lock_active_device(actor, browser_id)
    submission = Submission.objects.select_for_update().get(
        pk=submission_id, client_id=actor.client_id
    )
    return submissions._submit_locked_submission(
        actor=actor,
        submission=submission,
        expected_revision=expected_revision,
        field_device=device,
    )


def _collection_time(field, value):
    if not isinstance(value, datetime) or timezone.is_naive(value):
        raise ValidationError({field: "Enter a valid collection time with a time zone."})
    return value.astimezone(UTC)


def _collection_text(field, value, sample):
    value = value.strip() if isinstance(value, str) else ""
    try:
        value = SubmissionSample._meta.get_field(field).clean(value, sample)
        ProhibitNullCharactersValidator()(value)
    except ValidationError as exc:
        raise ValidationError({field: exc}) from exc
    return value


def _collection_state(sample, device, revision):
    return {
        "sample_id": sample.pk,
        "client_sample_id": sample.client_sample_id,
        "field_device_id": device.pk,
        "revision": revision,
        "collection_started_at": sample.collection_started_at.isoformat()
        if sample.collection_started_at
        else None,
        "collected_at": sample.collected_at.isoformat() if sample.collected_at else None,
        "planned_collection_on": sample.planned_collection_on.isoformat()
        if sample.planned_collection_on
        else None,
        "collector_name": sample.collector_name,
        "collection_location": sample.collection_location,
    }


def sibling_collection_plans(device, plans):
    """Identify older plans whose every intervening edit collected a sibling on this device."""
    older = {
        (submission.pk, sample_id, expected): submission.revision
        for submission, sample_id, expected in plans
        if 0 < expected < submission.revision
    }
    if not older:
        return set()

    # A status request can cover multiple samples and shipments. Fetch their revision
    # windows together, scoped to immutable receipts of this registration.
    windows = Q()
    for pk, first, last in {(pk, rev, last) for (pk, _, rev), last in older.items()}:
        windows |= Q(
            event__object_id=str(pk),
            event__before__revision__gte=first,
            event__after__revision__lte=last,
        )
    receipts = FieldCollectionDelivery.objects.filter(
        windows,
        device=device,
        event__object_type=Submission._meta.label_lower,
        event__action="submission.sample_collected",
    ).values_list(
        "event__object_id",
        "event__before__revision",
        "event__after__revision",
        "event__after__sample_id",
    )
    steps = defaultdict(dict)
    for object_id, before, after, collected_id in receipts:
        steps_for_shipment = steps[int(object_id)]
        # A missing, duplicate or non-unit step cannot account for a revision.
        steps_for_shipment[after] = (
            collected_id if after == before + 1 and after not in steps_for_shipment else None
        )
    compatible = set()
    for (pk, sample_id, expected), current in older.items():
        if all(
            steps[pk].get(revision) not in (None, sample_id)
            for revision in range(expected + 1, current + 1)
        ):
            compatible.add((pk, sample_id, expected))
    return compatible


def check_collection_revision(device, sample, expected_revision, delivery_id):
    if type(expected_revision) is not int:
        raise ValidationError({"expected_revision": "Enter a whole-number plan revision."})
    if delivery_id and sibling_collection_plans(
        device, [(sample.submission, sample.pk, expected_revision)]
    ):
        return
    submissions.check_revision(sample.submission, expected_revision)


def _retry_details(
    *,
    delivery,
    submission_id,
    sample_id,
    expected_revision,
    collection_started_at=None,
    collected_at,
    collector_name,
    collection_location,
    time_zone,
    device_position=None,
    field_data=None,
    delivery_photo=None,
    sample=None,
):
    # A retry describes the original submission revision. The sample may have been edited,
    # removed, or submitted since then, so normalize the posted values against the audit event.
    event = delivery.event
    attempt = {
        "sample_id": sample_id,
        "collection_started_at": _collection_time(
            "collection_started_at", collection_started_at
        ).isoformat()
        if collection_started_at is not None
        else None,
        "collected_at": _collection_time("collected_at", collected_at).isoformat(),
        "collector_name": _collection_text("collector_name", collector_name, sample),
        "collection_location": _collection_text("collection_location", collection_location, sample),
        "submission_id": str(submission_id),
        "revision": expected_revision,
    }
    original = {
        field: event.after[field] for field in attempt.keys() - {"submission_id", "revision"}
    }
    if device_position is not None:
        attempt["device_position"] = device_position
    if "device_position" in event.after:
        original["device_position"] = event.after["device_position"]
    # Warnings are derived from the times, so a retry compares only the observations.
    field_data = field_readings.canonical(field_data)
    if field_data is not None:
        attempt["field_data"] = field_data
    if "field_data" in event.after:
        original["field_data"] = field_readings.comparable(event.after["field_data"])
    if delivery_photo is not None:
        attempt["delivery_photo"] = delivery_photo
    if "delivery_photo" in event.after:
        original["delivery_photo"] = event.after["delivery_photo"]
    original_zone = event.after.get("time_zone")
    original_zone_key = historical_zone_key(original_zone) or original_zone
    original.update(
        submission_id=event.object_id,
        revision=event.after.get("plan_revision", event.before["revision"]),
        time_zone=original_zone,
    )
    same_target = (
        attempt["submission_id"] == original["submission_id"]
        and attempt["sample_id"] == original["sample_id"]
    )
    attempt["time_zone"] = time_zone
    if time_zone is None:
        # An older form uses the original zone only when retrying its own sample.
        attempt["time_zone"] = (
            original_zone_key if same_target else timezone.get_default_timezone().key
        )
    return attempt, original, original_zone_key


def matches_collection_delivery(delivery, *, submission_id, sample_id, **collection):
    """Compare a saved entry to an authorized receipt without mutating the audit trail."""
    attempt, original, original_zone_key = _retry_details(
        delivery=delivery, submission_id=submission_id, sample_id=sample_id, **collection
    )
    return attempt == {**original, "time_zone": original_zone_key}


def _retry_collection(*, delivery, actor, submission, sample, **collection):
    event = delivery.event
    attempt, original, original_zone_key = _retry_details(
        delivery=delivery,
        submission_id=submission.pk,
        sample_id=sample.pk if sample is not None else event.after["sample_id"],
        sample=sample,
        **collection,
    )
    if attempt == {**original, "time_zone": original_zone_key}:
        return "replayed"

    reference = {
        "delivery_id": str(delivery.delivery_id),
        "field_device_id": delivery.device_id,
        "original_event_id": str(event.pk),
    }
    after = {**attempt, **reference}
    # JSON containment treats a smaller array as contained in a larger one, so compare the
    # canonical field data for equality and contain only the remaining facts.
    contained = {key: value for key, value in after.items() if key != "field_data"}
    matching_conflict = Q(after__contains=contained)
    same_target = all(attempt[key] == original[key] for key in ("submission_id", "sample_id"))
    time_zone = collection["time_zone"]
    if time_zone is None or (same_target and time_zone == original_zone_key):
        # Older conflicts lack a zone. Match them for legacy retries and explicit repeats on
        # the original sample in its original zone.
        matching_conflict |= Q(
            after__time_zone__isnull=True,
            after__contains={key: value for key, value in contained.items() if key != "time_zone"},
        )
    if "delivery_photo" not in after:
        matching_conflict &= Q(after__delivery_photo__isnull=True)
    if "device_position" not in after:
        matching_conflict &= Q(after__device_position__isnull=True)
    if "field_data" in after:
        matching_conflict &= Q(after__field_data=after["field_data"])
    else:
        matching_conflict &= Q(after__field_data__isnull=True)
    # The device lock serializes the existence check and append across repeated conflicts.
    if not AuditEvent.objects.filter(
        matching_conflict,
        action=COLLECTION_DELIVERY_CONFLICT,
        object_type=submission._meta.label_lower,
        object_id=str(submission.pk),
    ).exists():
        record_event(
            actor=actor,
            action=COLLECTION_DELIVERY_CONFLICT,
            obj=submission,
            before={
                **original,
                **reference,
                "client_sample_id": event.after["client_sample_id"],
                "submission_number": event.after["submission_number"],
            },
            after={
                **after,
                "client_sample_id": sample.client_sample_id
                if sample is not None
                else event.after["client_sample_id"],
                "submission_number": submission.number,
            },
            reason="This delivery identifier was already used with different collection details.",
        )
    return "conflict"


def deliver_collection(*, delivery_id=None, **collection):
    """Return recorded, replayed, or conflict, including recorded for an older unkeyed form."""
    outcome = record_collection(delivery_id=delivery_id, **collection)
    return "recorded" if delivery_id is None else outcome


@transaction.atomic
def record_collection(
    *,
    actor,
    browser_id,
    submission_id,
    sample_id,
    expected_revision,
    collection_started_at=None,
    collected_at,
    collector_name,
    collection_location,
    delivery_id=None,
    time_zone=None,
    delivery_clock=None,
    collection_clock_check=None,
    device_position=None,
    field_data=None,
    photo=None,
):
    """Record actual collection details, with a delivery outcome when a key is supplied."""
    actor = _lock_client_actor(actor)
    device = _lock_active_device(actor, browser_id)

    # Use the same parent-first lock order as the portal's save and submit paths.
    submission = Submission.objects.select_for_update().get(
        pk=submission_id, client_id=actor.client_id
    )
    delivery = None
    if delivery_id is not None:
        try:
            delivery_id = UUID(str(delivery_id))
        except ValueError as exc:
            raise ValidationError(
                {"delivery_id": "A valid delivery identifier is required."}
            ) from exc
        delivery = (
            FieldCollectionDelivery.objects.select_related("event")
            .filter(device=device, delivery_id=delivery_id)
            .first()
        )

    try:
        sample = submission.samples.select_for_update().get(pk=sample_id)
    except SubmissionSample.DoesNotExist:
        # An owned shipment retains the receipt for its exact sample even after a draft edit
        # deletes that sample. A delivery key gives no access to other missing targets.
        if (
            delivery is None
            or delivery.event.object_id != str(submission.pk)
            or str(delivery.event.after["sample_id"]) != str(sample_id)
        ):
            raise
        sample = None
    if time_zone is not None and (
        not isinstance(time_zone, str) or time_zone not in collection_time_zones()
    ):
        raise ValidationError({"time_zone": "Choose a valid collection time zone."})
    try:
        device_position = field_position.validate_device_position(device_position)
    except ValidationError as exc:
        raise ValidationError({field_position.FIELD_NAME: exc}) from exc
    field_data = field_readings.canonical(field_data)
    if photo is not None and delivery_id is None:
        raise ValidationError("Save the collection on this device to send a photo with it.")
    delivery_photo = {"kind": photo.kind, "sha256": photo.sha256} if photo else None
    if delivery is not None:
        return _retry_collection(
            delivery=delivery,
            actor=actor,
            submission=submission,
            sample=sample,
            expected_revision=expected_revision,
            collection_started_at=collection_started_at,
            collected_at=collected_at,
            collector_name=collector_name,
            collection_location=collection_location,
            time_zone=time_zone,
            device_position=device_position,
            field_data=field_data,
            delivery_photo=delivery_photo,
        )

    sample.submission = submission
    check_collection_revision(device, sample, expected_revision, delivery_id)
    if not collection_is_eligible(sample):
        raise ValidationError("This sample is no longer awaiting collection on a draft submission.")

    if not sample.tests.exists():
        raise ValidationError("Add a requested test to this sample before recording collection.")

    collected_at = _collection_time("collected_at", collected_at)
    if collection_started_at is not None:
        if sample.collection_type == "grab":
            raise ValidationError({"collection_started_at": "A grab sample only needs one time."})
        collection_started_at = _collection_time("collection_started_at", collection_started_at)
    submissions.validate_collection_times(
        collection_type=sample.collection_type,
        collection_started_at=collection_started_at,
        collected_at=collected_at,
    )
    if errors := field_readings.future_errors(field_data, timezone.now()):
        raise ValidationError(errors)
    before = _collection_state(sample, device, submission.revision)
    sample.collector_name = _collection_text("collector_name", collector_name, sample)
    sample.collection_location = _collection_text(
        "collection_location", collection_location, sample
    )
    sample.collection_started_at = collection_started_at
    sample.collected_at = collected_at
    sample.planned_collection_on = None
    sample.save(
        update_fields=[
            "collector_name",
            "collection_location",
            "collection_started_at",
            "collected_at",
            "planned_collection_on",
        ]
    )
    submission.revision += 1
    submission.save(update_fields=["revision"])
    after = _collection_state(sample, device, submission.revision)
    after["time_zone"] = time_zone or timezone.get_default_timezone().key
    if delivery_clock is not None:
        after["delivery_clock"] = delivery_clock
    if device_position is not None or delivery_id is not None or field_data is not None:
        after["collection_type"] = sample.collection_type
    if device_position is not None:
        after["device_position"] = device_position
    if field_data is not None:
        after["field_data"] = field_readings.with_warnings(
            field_data, collection_type=sample.collection_type, collected_at=collected_at
        )
    if delivery_id is not None:
        if collection_clock_check is not None:
            after["collection_clock_check"] = collection_clock_check
        if expected_revision != before["revision"]:
            after["plan_revision"] = expected_revision
        after.update(
            delivery_id=str(delivery_id),
            submission_number=submission.number,
        )
    if delivery_photo is not None:
        after["delivery_photo"] = delivery_photo
    event = record_event(
        actor=actor,
        action="submission.sample_collected",
        obj=submission,
        before=before,
        after=after,
    )
    if photo is not None:
        from .collection_photos import store_locked_photo

        store_locked_photo(
            actor=actor, device=device, submission=submission, collection=event, photo=photo
        )
    if delivery_id is not None:
        FieldCollectionDelivery.objects.create(device=device, delivery_id=delivery_id, event=event)
        return "recorded"
    return sample


@transaction.atomic
def revoke_device(*, actor, pk, reason):
    actor = _lock_actor(actor)
    require_role(actor, *INTAKE_ROLES)
    # Keep a qualifying intake membership through the mutation. The admin group inherits it.
    membership = (
        get_user_model()
        .groups.through.objects.select_for_update(of=("self",))
        .filter(user_id=actor.pk, group__name__in=(*INTAKE_ROLES, "admin"))
        .order_by("pk")
        .first()
    )
    if membership is None:
        raise PermissionDenied("Your role does not permit this action.")
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError({"reason": "Enter a reason for revoking this registration."})
    try:
        ProhibitNullCharactersValidator()(reason)
    except ValidationError as exc:
        raise ValidationError({"reason": exc}) from exc

    device = FieldDevice.objects.select_for_update().get(pk=pk)
    if device.revoked_at is not None:
        return device

    before = _device_state(device)
    device.revoked_at = timezone.now()
    device.revoked_by = actor
    device.revocation_reason = reason
    device.save(update_fields=["revoked_at", "revoked_by", "revocation_reason"])
    record_event(
        actor=actor,
        action="field_device.revoked",
        obj=device,
        before=before,
        after=_device_state(device),
        reason=reason,
    )
    return device
