"""Register client browsers, revoke registrations and record field collections."""

from datetime import UTC, datetime
from uuid import UUID

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import ProhibitNullCharactersValidator
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from core.audit import record_event
from core.models import AuditEvent

from . import submissions
from .models import FieldCollectionDelivery, FieldDevice, Submission, SubmissionSample
from .permissions import INTAKE_ROLES, require_client_user, require_role

COLLECTION_DELIVERY_CONFLICT = "submission.collection_delivery_conflict"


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


def _retry_collection(
    *,
    delivery,
    actor,
    submission,
    sample,
    expected_revision,
    collection_started_at,
    collected_at,
    collector_name,
    collection_location,
):
    # A retry describes the original submission revision. The sample may have been edited,
    # removed, or submitted since then, so normalize the posted values against the audit event.
    event = delivery.event
    attempt = {
        "sample_id": sample.pk if sample is not None else event.after["sample_id"],
        "collection_started_at": _collection_time(
            "collection_started_at", collection_started_at
        ).isoformat()
        if collection_started_at is not None
        else None,
        "collected_at": _collection_time("collected_at", collected_at).isoformat(),
        "collector_name": _collection_text("collector_name", collector_name, sample),
        "collection_location": _collection_text("collection_location", collection_location, sample),
        "submission_id": str(submission.pk),
        "revision": expected_revision,
    }
    original = {
        field: event.after[field] for field in attempt.keys() - {"submission_id", "revision"}
    }
    original.update(submission_id=event.object_id, revision=event.before["revision"])
    if attempt == original:
        return "replayed"

    reference = {
        "delivery_id": str(delivery.delivery_id),
        "field_device_id": delivery.device_id,
        "original_event_id": str(event.pk),
    }
    after = {**attempt, **reference}
    # The device lock serializes the existence check and append across repeated conflicts.
    if not AuditEvent.objects.filter(
        action=COLLECTION_DELIVERY_CONFLICT,
        object_type=submission._meta.label_lower,
        object_id=str(submission.pk),
        after__contains=after,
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
):
    """Record actual collection details, with a delivery outcome when a key is supplied."""
    actor = _lock_client_actor(actor)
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
        )

    sample.submission = submission
    submissions.check_revision(submission, expected_revision)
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
    if delivery_id is not None:
        after.update(
            delivery_id=str(delivery_id),
            collection_type=sample.collection_type,
            submission_number=submission.number,
            time_zone=timezone.get_default_timezone_name(),
        )
    event = record_event(
        actor=actor,
        action="submission.sample_collected",
        obj=submission,
        before=before,
        after=after,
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
