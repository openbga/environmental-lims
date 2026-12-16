"""Client-submitted chains of custody (pre-login).

A submission is declared intent, frozen as a snapshot at each submit. Accepting it opens an order
in lab intake; it never records receipt. Samples are received by `receive_expected_sample`, which
runs the normal receipt service with values entered by the receiving user."""

from datetime import UTC, datetime
from functools import partial
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Prefetch, Q
from django.utils import timezone

from core.audit import record_event, snapshot
from core.models import AuditEvent
from receipt import corrections
from receipt import services as receipt
from receipt.models import Container, Order, Project, Sample

from . import field_collection_clock, field_readings
from .labels import (
    KIT_PREFETCH,
    field_codes,
    kit_links,
    ordered_containers,
    planned_bottle_groups,
    sample_bottle_facts,
    sample_kit_number,
)
from .models import (
    Submission,
    SubmissionBottle,
    SubmissionContainer,
    SubmissionKit,
    SubmissionSample,
    SubmissionSnapshot,
)
from .permissions import INTAKE_ROLES, require_client_user, require_role
from .pricing import test_label

MAX_SAMPLES = 200
EDITABLE = (Submission.Status.DRAFT, Submission.Status.RETURNED)
HEADER_FIELDS = (
    "coc_reference",
    "expected_arrival",
    "carrier",
    "cooler_count",
    "declared_seal_numbers",
    "contact_name",
    "contact_phone",
    "special_instructions",
)


def client_submission(actor, submission_id, *, lock=True):
    """The actor's own submission, locked for update; another client's is refused."""
    require_client_user(actor)
    qs = Submission.objects.select_for_update() if lock else Submission.objects
    submission = qs.get(pk=submission_id)
    if submission.client_id != actor.client_id:
        raise PermissionDenied("This submission belongs to another client.")
    return submission


def _editable(submission):
    if submission.status not in EDITABLE:
        raise ValidationError(
            "This submission has been sent to the laboratory and can no longer be edited."
        )


def check_revision(submission, expected_revision):
    if submission.revision != expected_revision:
        raise ValidationError(
            "This submission changed since you opened this page. Reload it and review the current "
            "details before saving."
        )


def _bump(submission):
    submission.revision += 1
    submission.save()


def _state(submission):
    return snapshot(submission)


@transaction.atomic
def create_submission(*, actor, token, project, quote=None, coc_from_number=False, **header):
    """Start a draft. `coc_from_number` makes the submission number its chain of custody
    reference, for a record that has no paper reference of its own (a field collection)."""
    require_client_user(actor)
    if token and (existing := Submission.objects.filter(token=token).first()):
        if existing.client_id != actor.client_id:
            raise PermissionDenied("This submission belongs to another client.")
        return existing
    project = Project.objects.select_for_update().get(pk=project.pk)
    # A simultaneous request with the same token waited on the lock above; it may have won.
    if token and (existing := Submission.objects.filter(token=token).first()):
        if existing.client_id != actor.client_id:
            raise PermissionDenied("This submission belongs to another client.")
        return existing
    _check_project(actor.client_id, project)
    _check_quote(actor, quote)
    header = {k: v for k, v in header.items() if k in HEADER_FIELDS}
    obj = Submission(
        token=token,
        client_id=actor.client_id,
        project=project,
        quote=quote,
        created_by=actor,
        **header,
    )
    obj.full_clean(exclude=["number", "coc_reference"] if coc_from_number else ["number"])
    obj.save()
    obj.number = f"SUB-{obj.pk:06d}"
    if coc_from_number:
        obj.coc_reference = obj.number
    obj.save(update_fields=["number", "coc_reference"])
    record_event(actor=actor, action="submission.created", obj=obj, after=_state(obj))
    return obj


def _check_project(client_id, project):
    if project.client_id != client_id:
        raise PermissionDenied("This project belongs to another client.")
    if not project.is_active or not project.client.is_active:
        raise ValidationError({"project": "This project is inactive; contact the laboratory."})


def _check_quote(actor, quote):
    if quote is not None and (quote.client_id != actor.client_id or quote.status != "accepted"):
        raise ValidationError({"quote": "Choose one of your accepted quotes."})


@transaction.atomic
def update_submission(*, actor, submission_id, expected_revision, project, quote=None, **header):
    submission = client_submission(actor, submission_id)
    check_revision(submission, expected_revision)
    _editable(submission)
    _check_project(actor.client_id, project)
    _check_quote(actor, quote)
    link = SubmissionKit.objects.select_related("kit").filter(submission=submission).first()
    if link is not None and link.kit.project_id != project.pk:
        raise ValidationError(
            {
                "project": f"This record was started from kit {link.kit.number}, "
                "so it stays with that kit's project."
            }
        )
    before = _state(submission)
    for name, value in header.items():
        if name in HEADER_FIELDS:
            setattr(submission, name, value)
    submission.project, submission.quote = project, quote
    submission.full_clean(exclude=["number"])
    _bump(submission)
    record_event(
        actor=actor,
        action="submission.updated",
        obj=submission,
        before=before,
        after=_state(submission),
    )
    return submission


def _sample_state(sample):
    def when(value):
        return value.isoformat() if value else None

    kit_codes = [link.kit_bottle.code for link in kit_links(sample)]
    return {
        **({"kit_bottle_codes": kit_codes} if kit_codes else {}),
        "client_sample_id": sample.client_sample_id,
        "matrix": sample.matrix,
        "source_type": sample.source_type,
        "sample_type": sample.sample_type,
        "collection_type": sample.collection_type,
        "collection_started_at": when(sample.collection_started_at),
        "collected_at": when(sample.collected_at),
        "planned_collection_on": sample.planned_collection_on.isoformat()
        if sample.planned_collection_on
        else None,
        "collector_name": sample.collector_name,
        "collection_location": sample.collection_location,
        "field_notes": sample.field_notes,
        "tests": sorted(t.pk for t in sample.tests.all()),
        "containers": [
            {"description": c.description, "preservation": c.preservation, "quantity": c.quantity}
            for c in ordered_containers(sample)
        ],
    }


def validate_collection_times(*, collection_type, collection_started_at, collected_at):
    if collected_at is None:
        if collection_started_at:
            raise ValidationError(
                {"collected_at": "Enter the collection end time too, or clear the start time."}
            )
        return
    if collected_at > timezone.now():
        raise ValidationError({"collected_at": "Collection time cannot be in the future."})
    if collection_type == "composite" and not collection_started_at:
        raise ValidationError(
            {"collection_started_at": "Composite samples need a collection start time."}
        )
    if collection_type != "grab" and collection_started_at and collection_started_at > collected_at:
        raise ValidationError({"collection_started_at": "Start must not be after the end time."})


@transaction.atomic
def save_sample(
    *, actor, submission_id, expected_revision, sample_id=None, tests, containers, **data
):
    """Add or replace one sample's declared details. Locking the submission row serialises this
    with submit, so a sample can never change after the snapshot was taken, and the revision the
    form was rendered with must still be current, so a stale form cannot overwrite newer details."""
    submission = client_submission(actor, submission_id)
    _editable(submission)
    check_revision(submission, expected_revision)
    tests = list(tests)
    # Preprinted field labels and packed kits identify physical bottles. The order,
    # containers and preservatives must survive a return and any edits to sample details.
    bottles_bound = sample_id is not None and (
        SubmissionBottle.objects.filter(sample_id=sample_id, sample__submission=submission).exists()
        or sample_id in field_codes(submission.pk)
    )
    if bottles_bound:
        containers = [
            {"description": c.description, "preservation": c.preservation, "quantity": c.quantity}
            for c in SubmissionContainer.objects.filter(sample_id=sample_id).order_by("pk")
        ]
    containers = [c for c in containers if c.get("description")]
    if not tests:
        raise ValidationError({"tests": "Choose at least one test."})
    if any(not (t.is_active and t.method.is_active) for t in tests):
        raise ValidationError({"tests": "Some chosen tests are no longer offered."})
    if any(t.matrix != data["matrix"] for t in tests):
        raise ValidationError(
            {"tests": "Chosen tests must match the sample matrix. Remove the others."}
        )
    if not Sample.source_matches(data["matrix"], data.get("source_type", "")):
        raise ValidationError(
            {"source_type": "Choose a sample source that belongs to the sample matrix."}
        )
    if not containers:
        raise ValidationError("Describe at least one container.")
    if sum(c["quantity"] for c in containers) > 20:
        raise ValidationError("A sample may have at most 20 containers.")
    collected = data.get("collected_at")
    validate_collection_times(
        collection_type=data["collection_type"],
        collection_started_at=data.get("collection_started_at"),
        collected_at=collected,
    )
    if collected is not None:
        data["planned_collection_on"] = None
    if data["collection_type"] == "grab":
        data["collection_started_at"] = None
    duplicate = submission.samples.filter(client_sample_id__iexact=data["client_sample_id"])
    if sample_id:
        duplicate = duplicate.exclude(pk=sample_id)
    if duplicate.exists():
        raise ValidationError({"client_sample_id": "This sample ID is already on the submission."})
    if sample_id:
        sample = submission.samples.select_for_update().get(pk=sample_id)
        before = _sample_state(sample)
        for name, value in data.items():
            setattr(sample, name, value)
        sample.save()
        if not bottles_bound:
            sample.containers.all().delete()
    else:
        if submission.samples.count() >= MAX_SAMPLES:
            raise ValidationError(f"A submission may have at most {MAX_SAMPLES} samples.")
        before = {}
        sample = SubmissionSample.objects.create(
            submission=submission, position=submission.samples.count() + 1, **data
        )
    sample.tests.set(tests)
    if not bottles_bound:
        SubmissionContainer.objects.bulk_create(
            SubmissionContainer(sample=sample, **c) for c in containers
        )
    _bump(submission)
    record_event(
        actor=actor,
        action="submission.sample_saved",
        obj=submission,
        before=before,
        after=_sample_state(sample),
    )
    return sample


@transaction.atomic
def delete_sample(*, actor, submission_id, sample_id, expected_revision):
    submission = client_submission(actor, submission_id)
    _editable(submission)
    sample = submission.samples.filter(pk=sample_id).first()
    if sample is None:
        return submission  # already removed: a retried request
    check_revision(submission, expected_revision)
    before = _sample_state(sample)
    sample.delete()
    for position, other in enumerate(submission.samples.order_by("position", "pk"), 1):
        if other.position != position:
            other.position = position
            other.save(update_fields=["position"])
    _bump(submission)
    record_event(actor=actor, action="submission.sample_removed", obj=submission, before=before)
    return submission


@transaction.atomic
def discard_draft(*, actor, submission_id):
    """A client may delete a draft that was never submitted; the audit event remains."""
    try:
        submission = client_submission(actor, submission_id)
    except Submission.DoesNotExist:
        return
    if submission.status != Submission.Status.DRAFT or submission.snapshots.exists():
        raise ValidationError("Only a draft that was never submitted can be deleted.")
    record_event(
        actor=actor, action="submission.discarded", obj=submission, before=_state(submission)
    )
    link = (
        SubmissionKit.objects.select_for_update()
        .select_related("kit")
        .filter(submission=submission)
        .first()
    )
    if link is not None:
        # The draft goes, so the kit can start a new record: say so in the kit's history.
        record_event(
            actor=actor,
            action="receipt.kit.custody_released",
            obj=link.kit,
            after={"submission": submission.number, "submission_id": submission.pk},
        )
    for sample in submission.samples.all():
        sample.delete()
    submission.delete()


def _submission_events(submission, action):
    return AuditEvent.objects.filter(
        action=action, object_type=submission._meta.label_lower, object_id=str(submission.pk)
    )


def _latest_field_collections(submission, samples):
    sample_ids = [sample.pk for sample in samples if sample.collected_at is not None]
    # The revision advances under the submission lock, even when audit timestamps are skewed.
    events = (
        _submission_events(submission, "submission.sample_collected")
        .filter(after__sample_id__in=sample_ids)
        .order_by("after__sample_id", "-after__revision", "-occurred_at", "-id")
        .distinct("after__sample_id")
        .values_list("after", flat=True)
    )
    return {details["sample_id"]: details for details in events}


def _collection_instant(recorded):
    if not isinstance(recorded, str):
        return None
    try:
        instant = datetime.fromisoformat(recorded)
        if timezone.is_aware(instant):
            return instant.astimezone(UTC)
    except ValueError, OverflowError:
        pass
    return None


def _matches_collection_instant(value, recorded):
    if value is None:
        return recorded is None
    return _collection_instant(recorded) == value.astimezone(UTC)


def _field_collection_zone(sample, details):
    from .field_devices import collection_time_zones

    if details is None:
        return None
    if details.get("collection_type", sample.collection_type) != sample.collection_type:
        return None
    zone_key = details.get("time_zone")
    if not isinstance(zone_key, str) or zone_key not in collection_time_zones():
        return None
    for name in ("collection_started_at", "collected_at"):
        if name not in details or not _matches_collection_instant(
            getattr(sample, name), details[name]
        ):
            return None
    return ZoneInfo(zone_key)


def declared_time(value, site_zone):
    """A time as a declaration shows it: ISO text and a display in the site zone or the lab's."""
    if value is None:
        return None
    local = value.astimezone(site_zone or timezone.get_current_timezone())
    iso = local.isoformat()
    if site_zone is None:
        display = local.strftime("%Y-%m-%d %H:%M %Z")
    else:
        wall_time = local.replace(tzinfo=None)
        timespec = "auto" if wall_time.second or wall_time.microsecond else "minutes"
        offset = iso.removeprefix(wall_time.isoformat())
        display = f"{wall_time.isoformat(sep=' ', timespec=timespec)} UTC{offset}"
    return {"iso": iso, "display": display}


def _event_zone(details):
    """The site zone a collection event recorded, whether or not the sample still matches it."""
    from .field_devices import collection_time_zones, historical_zone_key

    key = historical_zone_key(details.get("time_zone"))
    return ZoneInfo(key) if key in collection_time_zones() else None


def declaration_data(submission):
    """Read the shipment and its sample declarations while the caller holds its row lock."""
    when = declared_time

    samples = []
    declared_samples = list(
        submission.samples.prefetch_related(
            "containers", KIT_PREFETCH, "tests__method", "tests__analyte"
        ).order_by("position", "pk")
    )
    field_collections = _latest_field_collections(submission, declared_samples)
    assigned = field_codes(submission.pk)
    for sample in declared_samples:
        field_collection = field_collections.get(sample.pk, {})
        site_zone = _field_collection_zone(sample, field_collection)
        # Keep the device observation with the collection it describes. Portal edits to the
        # location or times leave the original event available in history.
        position = None
        if site_zone and field_collection.get("collection_location") == sample.collection_location:
            position = field_collection.get("device_position")
        # The sampler's readings stay with the version even when the collection time was
        # corrected afterwards. Then they carry the time they were recorded against.
        field_data = None
        if field_collection.get("field_data"):
            event_zone = _event_zone(field_collection)
            field_data = field_readings.declaration(
                field_collection["field_data"],
                partial(when, site_zone=site_zone or event_zone),
                corrected=None
                if site_zone
                else {
                    "original_collected_at": when(
                        _collection_instant(field_collection.get("collected_at")), event_zone
                    )
                },
            )
        kit = sample_kit_number(sample)
        bottle = sample_bottle_facts(sample)
        samples.append(
            {
                "id": sample.pk,
                **({"field_labels": True} if sample.pk in assigned else {}),
                "client_sample_id": sample.client_sample_id,
                "matrix": sample.matrix,
                "matrix_label": sample.get_matrix_display(),
                "source_type": sample.source_type,
                "source_label": sample.get_source_type_display(),
                "sample_type": sample.sample_type,
                "sample_type_label": sample.get_sample_type_display(),
                "collection_type": sample.collection_type,
                "collection_type_label": sample.get_collection_type_display(),
                "collection_started_at": when(sample.collection_started_at, site_zone),
                "collected_at": when(sample.collected_at, site_zone),
                **({"collection_time_zone": site_zone.key} if site_zone else {}),
                **({"device_position": position} if position else {}),
                **({"field_data": field_data} if field_data else {}),
                "planned_collection_on": sample.planned_collection_on.isoformat()
                if sample.planned_collection_on
                else "",
                "collector_name": sample.collector_name,
                "collection_location": sample.collection_location,
                "field_notes": sample.field_notes,
                "tests": [
                    {"id": t.pk, "label": test_label(t)}
                    for t in sorted(sample.tests.all(), key=lambda t: test_label(t))
                ],
                "containers": [
                    {
                        "description": container.description,
                        "preservation": container.preservation,
                        "quantity": container.quantity,
                        "bottle_codes": [code for _, code in bottles],
                        **({"kit": kit, "bottle": bottle} if kit else {}),
                    }
                    for container, bottles in planned_bottle_groups(sample, assigned=assigned)
                ],
            }
        )
    return {
        "number": submission.number,
        "draft_revision": submission.revision,
        "client": submission.client.name,
        "project": {"id": submission.project_id, "name": submission.project.name},
        "quote": submission.quote.number if submission.quote_id else "",
        "coc_reference": submission.coc_reference,
        "expected_arrival": submission.expected_arrival.isoformat()
        if submission.expected_arrival
        else "",
        "carrier": submission.carrier,
        "cooler_count": submission.cooler_count,
        "declared_seal_numbers": submission.declared_seal_numbers,
        "contact_name": submission.contact_name,
        "contact_phone": submission.contact_phone,
        "special_instructions": submission.special_instructions,
        "samples": samples,
    }


def _validate_actual_collection(sample):
    sample_label = f"Sample {sample.client_sample_id}"
    if sample.sample_id is not None:
        raise ValidationError(f"{sample_label} has already been received by the laboratory.")
    if not sample.collector_name.strip() or not sample.collection_location.strip():
        raise ValidationError(f"{sample_label} needs the actual collector and collection location.")
    end, start = sample.collected_at, sample.collection_started_at
    if end is None or timezone.is_naive(end):
        raise ValidationError(f"{sample_label} needs an actual collection time with a time zone.")
    if start is not None and (sample.collection_type == "grab" or timezone.is_naive(start)):
        raise ValidationError(f"{sample_label} has an invalid collection start time.")
    try:
        validate_collection_times(
            collection_type=sample.collection_type, collection_started_at=start, collected_at=end
        )
    except ValidationError as exc:
        raise ValidationError(
            f"Check the collection times for sample {sample.client_sample_id}. "
            + " ".join(exc.messages)
        ) from exc


# The submission field that carries each shipment field of the order receipt opens from it.
SHIPMENT_FIELD_NAMES = {
    "coc_reference": "coc_reference",
    "carrier_tracking": "carrier",
    "cooler_count": "cooler_count",
}


def shipment_problems(*, coc_reference, carrier, cooler_count):
    """The problems receipt would find in the shipment fields transferred on acceptance, keyed by
    the submission's own field names (`receipt.services.shipment_problems`)."""
    found = receipt.shipment_problems(
        coc_reference=coc_reference, carrier_tracking=carrier, cooler_count=cooler_count
    )
    return {SHIPMENT_FIELD_NAMES[name]: messages for name, messages in found.items()}


def check_shipment(submission):
    """Refuse to send a shipment receipt would refuse to open, with each field's own message."""
    problems = shipment_problems(
        coc_reference=submission.coc_reference,
        carrier=submission.carrier,
        cooler_count=submission.cooler_count,
    )
    if problems:
        raise ValidationError(problems)


def _validate_submission_for_sending(submission, *, from_field=False):
    if from_field and submission.status != Submission.Status.DRAFT:
        raise ValidationError("Only draft shipments can be sent from the field.")
    _editable(submission)
    _check_project(submission.client_id, submission.project)
    if not submission.coc_reference.strip():
        raise ValidationError("Enter the chain of custody reference before submitting.")
    check_shipment(submission)
    samples = list(submission.samples.prefetch_related("tests__method", "containers"))
    if not samples:
        raise ValidationError("Add at least one sample before submitting.")
    for sample in samples:
        tests = list(sample.tests.all())
        if not tests or not sample.containers.exists():
            raise ValidationError(f"Sample {sample.client_sample_id} needs tests and containers.")
        if any(
            not (t.is_active and t.method.is_active) or t.matrix != sample.matrix for t in tests
        ):
            raise ValidationError(
                f"Sample {sample.client_sample_id} lists a test that is no longer offered. "
                "Edit the sample and choose current tests."
            )
        if from_field:
            _validate_actual_collection(sample)


def _submit_locked_submission(
    *, actor, submission, expected_revision, field_device=None, field_delivery_id=None
):
    """Submit after the caller has locked and authorized the shipment and any field device.

    `field_delivery_id` marks a version sent whole from the field as one new collection."""
    if field_device is not None and submission.status != Submission.Status.DRAFT:
        # Intake can advance the current revision after sending. The latest frozen version
        # still confirms its original field request until another version supersedes it.
        latest = submission.snapshots.last()
        if (
            latest is not None
            and latest.submitted_by_id == actor.pk
            and latest.data.get("draft_revision") == expected_revision
            and latest.data.get("field_submission", {}).get("field_device_id") == field_device.pk
        ):
            return submission
    if submission.revision != expected_revision:
        raise ValidationError("This submission changed. Reload it and review it before sending.")
    if submission.status == Submission.Status.SUBMITTED:
        if field_device is not None:
            raise ValidationError("This shipment has already been sent to the laboratory.")
        return submission  # already sent: a retried portal request

    _validate_submission_for_sending(submission, from_field=field_device is not None)
    number = submission.snapshots.count() + 1
    now = timezone.now()
    data = declaration_data(submission)
    field_submission = {}
    if field_device is not None:
        field_submission = {
            "field_device_id": field_device.pk,
            "field_device_name": field_device.name,
        }
        if field_delivery_id is not None:
            field_submission["delivery_id"] = str(field_delivery_id)
        data["field_submission"] = field_submission
    snap = SubmissionSnapshot.objects.create(
        submission=submission,
        number=number,
        submitted_at=now,
        submitted_by=actor,
        data=data,
    )
    before = _state(submission)
    # Revision tracks content, which a submit does not change; a retried request therefore still
    # matches and returns the existing result above.
    submission.status, submission.submitted_at = Submission.Status.SUBMITTED, now
    submission.save()
    record_event(
        actor=actor,
        action="submission.submitted",
        obj=submission,
        before=before,
        after={
            **_state(submission),
            "snapshot": number,
            "snapshot_id": str(snap.pk),
            **field_submission,
        },
    )
    return submission


@transaction.atomic
def submit_submission(*, actor, submission_id, expected_revision):
    submission = client_submission(actor, submission_id)
    return _submit_locked_submission(
        actor=actor, submission=submission, expected_revision=expected_revision
    )


def _review_target(actor, submission_id, snapshot_number):
    require_role(actor, *INTAKE_ROLES)
    submission = Submission.objects.select_for_update().get(pk=submission_id)
    snap = submission.snapshots.select_for_update().order_by("-number").first()
    return submission, snap


@transaction.atomic
def return_submission(*, actor, submission_id, snapshot_number, reason):
    submission, snap = _review_target(actor, submission_id, snapshot_number)
    if snap and snap.number == snapshot_number and snap.outcome == "returned":
        return submission  # already returned: a retried request
    _reviewable(submission, snap, snapshot_number)
    if not (reason or "").strip():
        raise ValidationError({"reason": "Tell the client what to correct."})
    before = _state(submission)
    snap.outcome, snap.decided_at, snap.decided_by = "returned", timezone.now(), actor
    snap.decision_note = reason.strip()
    snap.save()
    submission.status = Submission.Status.RETURNED
    _bump(submission)
    record_event(
        actor=actor,
        action="submission.returned",
        obj=submission,
        before=before,
        after={**_state(submission), "snapshot": snap.number},
        reason=snap.decision_note,
    )
    return submission


def awaiting_decision_q():
    """A Q on submissions: sent and not yet decided, with a current version to review. The
    laboratory decides each one, by accepting or returning it."""
    return Q(status=Submission.Status.SUBMITTED) & Q(
        pk__in=SubmissionSnapshot.objects.values("submission_id")
    )


def on_inactive_account(submissions):
    """The submissions of `submissions` whose project or client is inactive: Accept refuses them
    (`receipt.services.active_project_q` holds the facts) until the project or client is active
    again."""
    return submissions.exclude(receipt.active_project_q())


def _reviewable(submission, snap, snapshot_number):
    if submission.status != Submission.Status.SUBMITTED or snap is None:
        raise ValidationError("This submission is not awaiting review.")
    if snap.number != snapshot_number:
        raise ValidationError("The client resubmitted. Reload and review the current version.")


@transaction.atomic
def accept_submission(*, actor, submission_id, snapshot_number):
    """Open an order in lab intake for the submitted chain of custody. Records no receipt."""
    submission, snap = _review_target(actor, submission_id, snapshot_number)
    if (
        snap
        and snap.number == snapshot_number
        and snap.outcome == "accepted"
        and submission.status == Submission.Status.ACCEPTED
    ):
        return submission  # already accepted: a retried request; a later cancel is refused below
    _reviewable(submission, snap, snapshot_number)
    # Shipment details the client declared carry over to the order, where intake can edit them.
    order = receipt.create_order(
        actor=actor,
        project=submission.project,
        coc_reference=submission.coc_reference,
        carrier_tracking=submission.carrier,
        cooler_count=submission.cooler_count,
        instructions=submission.special_instructions,
        po_number=submission.quote.client_reference[:60] if submission.quote_id else "",
    )
    before = _state(submission)
    snap.outcome, snap.decided_at, snap.decided_by = "accepted", timezone.now(), actor
    snap.save()
    submission.status, submission.order = Submission.Status.ACCEPTED, order
    _bump(submission)
    record_event(
        actor=actor,
        action="submission.accepted",
        obj=submission,
        before=before,
        after={**_state(submission), "snapshot": snap.number, "order_id": str(order.pk)},
    )
    return submission


# Collection facts supplied by the sampler. Tests, containers and field notes are reviewed
# separately from these facts at intake. Order matches the receipt form.
COLLECTION_FIELDS = {
    "client_sample_id": "Client sample ID",
    "sample_type": "Sample type",
    "matrix": "Matrix",
    "source_type": "Sample source",
    "collection_type": "Collection type",
    "collection_started_at": "Composite started at",
    "collected_at": "Collected / composite ended at",
    "collector_name": "Collector name",
    "collection_location": "Collection location",
}
CHOICE_LABELS = {
    "matrix": "matrix_label",
    "source_type": "source_label",
    "sample_type": "sample_type_label",
    "collection_type": "collection_type_label",
}


def _accepted_sample_declaration(submission, expected):
    snapshot = submission.snapshots.filter(outcome=SubmissionSnapshot.Outcome.ACCEPTED).last()
    samples = snapshot.data.get("samples", []) if snapshot else []
    for row in samples:
        if row.get("id") == expected.pk:
            return snapshot, row
    return snapshot, None


def _submitted_field_collection(submission, accepted, sample_id):
    # The revision on the submit event is the boundary of this version, even if audit
    # timestamps are skewed or a later collection repeats the same times.
    revision = (
        _submission_events(submission, "submission.submitted")
        .filter(after__snapshot_id=str(accepted.pk))
        .values_list("after__revision", flat=True)
        .first()
    )
    if type(revision) is not int:
        return None
    # Take the latest collection first. A later collection without a check supersedes an
    # earlier one, even if both report the same collection times.
    return (
        _submission_events(submission, "submission.sample_collected")
        .filter(after__sample_id=sample_id, after__revision__lte=revision)
        .order_by("-after__revision", "-occurred_at", "-id")
        .first()
    )


def _declared_instant(value):
    return _collection_instant(value.get("iso") if isinstance(value, dict) else value)


def _matches_declared_collection(declaration, details):
    collection_type = declaration.get("collection_type")
    if declaration["collection_time_zone"] != details.get(
        "time_zone"
    ) or collection_type != details.get("collection_type"):
        return False
    end = _declared_instant(declaration.get("collected_at"))
    if end is None or end != _collection_instant(details.get("collected_at")):
        return False
    if collection_type == "grab":
        return (
            "collection_started_at" in declaration
            and declaration["collection_started_at"] is None
            and "collection_started_at" in details
            and details["collection_started_at"] is None
        )
    start = _declared_instant(declaration.get("collection_started_at"))
    return (
        collection_type == "composite"
        and start is not None
        and start <= end
        and start == _collection_instant(details.get("collection_started_at"))
    )


def _receipt_clock_confirmation(submission, accepted, declaration):
    # Submitted versions that could record a connected check already froze the site zone
    # when the sample times matched a field collection.
    if not declaration.get("collection_time_zone"):
        return None
    event = _submitted_field_collection(submission, accepted, declaration["id"])
    if event is None or not _matches_declared_collection(declaration, event.after):
        return None
    check = field_collection_clock.validated_check(event.after.get("collection_clock_check"))
    if check is None:
        return None
    threshold = settings.FIELD_CLOCK_CONFIRMATION_MINUTES
    limit_ms = threshold * 60_000
    if check["low_ms"] <= limit_ms and check["high_ms"] >= -limit_ms:
        return None
    if not hasattr(event, "fieldcollectiondelivery"):
        return None
    return {"source_event_id": str(event.pk), "threshold_minutes": threshold, "clock_check": check}


def sent_as_new_collection(data):
    """Whether a frozen version was sent whole from a field device as one new collection."""
    return bool((data.get("field_submission") or {}).get("delivery_id"))


def _planned_bottle_codes(containers):
    return tuple(code for group in containers for code in group.get("bottle_codes", ()))


def validate_planned_bottle_code(value, allowed_codes, seen_codes):
    """Validate one physical row against the frozen codes and earlier rows in this receipt."""
    if value is None:
        return ""
    code = value.strip().upper() if isinstance(value, str) else None
    if code == "":
        return ""
    if code not in allowed_codes:
        raise ValidationError(
            "Enter a planned bottle code from this sample's accepted declaration."
        )
    if code in seen_codes:
        raise ValidationError("This planned bottle code was already entered for another container.")
    seen_codes.add(code)
    return code


def receipt_declaration_context(*, actor, submission, expected):
    """Read the accepted bottle plan, seals and clock evidence for pending intake."""
    require_role(actor, *INTAKE_ROLES)
    if expected.submission_id != submission.pk:
        raise PermissionDenied
    accepted = declaration = None
    if submission.status == Submission.Status.ACCEPTED and expected.sample_id is None:
        accepted, declaration = _accepted_sample_declaration(submission, expected)
    data = accepted.data if accepted else {}
    containers = declaration.get("containers", []) if declaration else []
    return {
        "snapshot_id": str(accepted.pk) if accepted else None,
        "declared_seal_numbers": data.get("declared_seal_numbers") or "",
        "draft_revision": data.get("draft_revision"),
        "new_collection": sent_as_new_collection(data),
        "field_labels": bool(declaration and declaration.get("field_labels")),
        "containers": containers,
        "field_data": declaration.get("field_data") if declaration else None,
        "planned_bottle_codes": _planned_bottle_codes(containers),
        "collection_time_confirmation": (
            _receipt_clock_confirmation(submission, accepted, declaration) if declaration else None
        ),
    }


def receipt_clock_confirmation(*, actor, submission, expected):
    return receipt_declaration_context(actor=actor, submission=submission, expected=expected)[
        "collection_time_confirmation"
    ]


def _collection_time_difference(declared, received):
    if isinstance(declared, dict):
        declared = declared.get("iso") or declared.get("display")
    if not declared:
        return None
    local = timezone.localtime(received) if received else None
    if local:
        try:
            original = datetime.fromisoformat(declared)
        except ValueError:
            # Older versions retained a lab-local display time with its zone abbreviation.
            if declared == local.strftime("%Y-%m-%d %H:%M %Z"):
                return None
        else:
            if timezone.is_aware(original) and original.astimezone(UTC) == local.astimezone(UTC):
                return None
    return declared, local.isoformat() if local else ""


def _collection_differences(declaration, sample):
    changes = []
    for field, label in COLLECTION_FIELDS.items():
        original = declaration.get(field)
        received = getattr(sample, field)
        if field in ("collection_started_at", "collected_at"):
            difference = _collection_time_difference(original, received)
            if difference is None:
                continue
            original, received = difference
        elif field in CHOICE_LABELS:
            display = getattr(sample, f"get_{field}_display")()
            frozen_label = declaration.get(CHOICE_LABELS[field])
            if original is None:  # Existing snapshots only recorded source and sample type labels.
                original, received = frozen_label, display
            if not original or original == received:
                continue
            choices = dict(Sample._meta.get_field(field).flatchoices)
            original, received = frozen_label or choices.get(original, original), display
        elif not original or original == received:
            continue
        changes.append({"field": field, "label": label, "declared": original, "received": received})
    return changes


@transaction.atomic
def receive_expected_sample(
    *,
    actor,
    submission_sample_id,
    expected_revision,
    containers,
    declaration_change_reason="",
    collection_time_confirmed=False,
    direct_handover_id=None,
    **data,
):
    """Receive the custodian's entries and attribute changes to the accepted declaration."""
    from . import direct_handover, field_devices

    require_role(actor, *INTAKE_ROLES)
    if direct_handover_id is not None:
        actor = field_devices._lock_actor(actor)
        require_role(actor, *INTAKE_ROLES)
    submission = Submission.objects.select_for_update(of=("self",)).get(
        samples__pk=submission_sample_id
    )
    if submission.status != Submission.Status.ACCEPTED or submission.order_id is None:
        raise ValidationError("This submission has not been accepted into intake.")
    expected = submission.samples.select_for_update().get(pk=submission_sample_id)
    if expected.sample_id is not None:
        raise ValidationError("This expected sample has already been received.")
    reason = (declaration_change_reason or "").strip()
    if len(reason) > 4000:
        raise ValidationError({"declaration_change_reason": "Enter at most 4,000 characters."})
    accepted, declaration = _accepted_sample_declaration(submission, expected)
    if declaration is None:
        raise ValidationError(
            "The expected sample could not be matched to its accepted declaration."
        )
    confirmation = _receipt_clock_confirmation(submission, accepted, declaration)
    if confirmation is not None and collection_time_confirmed is not True:
        raise ValidationError(
            {"collection_time_confirmed": "Confirm the collection time against the field record."}
        )
    containers = list(containers)
    allowed_codes = _planned_bottle_codes(declaration.get("containers", []))
    seen_codes = set()
    codes = [
        validate_planned_bottle_code(row.get("planned_bottle_code"), allowed_codes, seen_codes)
        for row in containers
    ]
    handover = None
    if direct_handover_id is not None:
        handover = direct_handover.validate_confirmation(
            submission=submission,
            snapshot=accepted,
            sample_id=expected.pk,
            handover_id=direct_handover_id,
            actor=actor,
            relinquished_by=data["relinquished_by"],
            received_at=data["received_at"],
            codes=seen_codes,
        )
    sample = receipt.receive_order_sample(
        actor=actor,
        order_id=submission.order_id,
        expected_revision=expected_revision,
        containers=containers,
        **data,
    )
    # Compare the values actually saved, including receipt defaults and normalized fields.
    # A missing reason rolls the receipt, custody event and order revision back together.
    changes = _collection_differences(declaration, sample)
    if changes and not reason:
        fields = ", ".join(change["label"] for change in changes)
        raise ValidationError(
            {"declaration_change_reason": f"Explain the changes to the declared fields ({fields})."}
        )
    containers_by_code = {}
    if seen_codes:
        # Receipt saves one Container per physical row in input order.
        containers_by_code = {
            code: container
            for code, container in zip(codes, sample.containers.order_by("pk"), strict=True)
            if code
        }
    planned_bottle_links = [
        {"planned_code": code, "lab_label": container.label}
        for code, container in containers_by_code.items()
    ]
    expected.sample = sample
    expected.save(update_fields=["sample"])
    handover_confirmation = (
        direct_handover.receipt_confirmation(
            submission, handover, sample, actor, containers_by_code
        )
        if handover is not None
        else None
    )
    record_event(
        actor=actor,
        action=direct_handover.RECEIPT_ACTION,
        obj=submission,
        after={
            "submission_sample": expected.pk,
            "sample_id": str(sample.pk),
            "lab_id": sample.lab_id,
            "snapshot": accepted.number,
            "declaration_changes": changes,
            "planned_bottle_links": planned_bottle_links,
            **({"collection_time_confirmation": confirmation} if confirmation is not None else {}),
            **({"direct_handover": handover_confirmation} if handover_confirmation else {}),
        },
        reason=reason,
    )
    return sample


def _intake_submission(actor, submission_id, expected_revision, status, message):
    require_role(actor, *INTAKE_ROLES)
    submission = Submission.objects.select_for_update().get(pk=submission_id)
    check_revision(submission, expected_revision)
    if submission.status != status or submission.order_id is None:
        raise ValidationError(message)
    return submission


@transaction.atomic
def cancel_expected_submission(*, actor, submission_id, expected_revision, reason):
    """The accepted shipment never arrived. Cancels its still-empty order; nothing is deleted
    and the client's frozen submission stays readable."""
    submission = _intake_submission(
        actor,
        submission_id,
        expected_revision,
        Submission.Status.ACCEPTED,
        "Only an accepted submission that has not arrived can be cancelled.",
    )
    order = Order.objects.get(pk=submission.order_id)
    before = _state(submission)
    receipt.cancel_order(
        actor=actor,
        order_id=order.pk,
        expected_revision=order.revision,
        reason=reason,
        via_submission=True,
    )
    submission.status = Submission.Status.CANCELLED
    _bump(submission)
    record_event(
        actor=actor,
        action="submission.cancelled",
        obj=submission,
        before=before,
        after=_state(submission),
        reason=reason.strip(),
    )
    return submission


@transaction.atomic
def reinstate_cancelled_submission(*, actor, submission_id, expected_revision, reason):
    submission = _intake_submission(
        actor,
        submission_id,
        expected_revision,
        Submission.Status.CANCELLED,
        "Only a cancelled submission can be reinstated.",
    )
    order = Order.objects.get(pk=submission.order_id)
    before = _state(submission)
    receipt.reinstate_order(
        actor=actor,
        order_id=order.pk,
        expected_revision=order.revision,
        reason=reason,
        via_submission=True,
    )
    submission.status = Submission.Status.ACCEPTED
    _bump(submission)
    record_event(
        actor=actor,
        action="submission.reinstated",
        obj=submission,
        before=before,
        after=_state(submission),
        reason=reason.strip(),
    )
    return submission


def prefill_receipt(expected):
    """Initial values for the receipt form: declared collection details only. Receipt facts
    (time, temperature, seals, condition, preservation check) are left for the receiver."""
    containers = []
    for container in ordered_containers(expected):
        containers.extend(
            {"description": container.description, "preservation": container.preservation}
            for _ in range(container.quantity)
        )
    tests = [
        t.pk
        for t in expected.tests.filter(
            is_active=True, method__is_active=True, matrix=expected.matrix
        )
    ]
    form_initial = {
        "client_sample_id": expected.client_sample_id,
        "matrix": expected.matrix,
        "source_type": expected.source_type,
        "sample_type": expected.sample_type,
        "collection_type": expected.collection_type,
        "collection_started_at": expected.collection_started_at,
        "collected_at": expected.collected_at,
        "collector_name": expected.collector_name,
        "collection_location": expected.collection_location,
        "remarks": expected.field_notes,
        "tests": tests,
    }
    return form_initial, containers[:20]


def _planned_codes_by_lab_label(submission):
    """{laboratory container label: planned bottle code} matched when intake received samples."""
    from .direct_handover import RECEIPT_ACTION

    codes = {}
    for links in _submission_events(submission, RECEIPT_ACTION).values_list(
        "after__planned_bottle_links", flat=True
    ):
        for link in links or ():
            if isinstance(link, dict) and link.get("lab_label") and link.get("planned_code"):
                codes[link["lab_label"]] = link["planned_code"]
    return codes


def receipt_copy(submission):
    """What the laboratory recorded at receipt, for the client's printable copy of their own
    submission. The caller has already scoped `submission` to the signed-in client.

    `received` lists each received sample in declared order: the declared sample ID and
    containers (from the accepted version), the lab ID, the receipt time, the containers the
    laboratory labelled with their condition and any planned bottle code matched at receipt,
    and the allowed receipt facts with their later corrections
    (`receipt.corrections.client_receipt_record`). `expected` lists declared samples with no
    receipt yet. `history` holds every received sample's corrections, oldest first, with its IDs.
    Only the fields named here and in `CLIENT_RECEIPT_FIELDS` are copied, so no discrepancy text,
    disposition note, staff notes, photos or staff identities reach the page. It only reads; the
    accepted declaration and its custody sheet stay as submitted."""
    accepted = (
        submission.snapshots.filter(outcome=SubmissionSnapshot.Outcome.ACCEPTED)
        .order_by("number")
        .last()
    )
    declared = {
        row.get("id"): row for row in (accepted.data.get("samples", []) if accepted else ())
    }
    rows = list(
        submission.samples.select_related("sample")
        .prefetch_related(Prefetch("sample__containers", queryset=Container.objects.order_by("pk")))
        .order_by("position", "pk")
    )
    received_samples = [row.sample for row in rows if row.sample_id]
    facts = corrections.client_receipt_record(received_samples) if received_samples else {}
    codes = _planned_codes_by_lab_label(submission) if received_samples else {}
    received, expected = [], []
    for row in rows:
        declaration = declared.get(row.pk, {})
        entry = {
            "client_sample_id": declaration.get("client_sample_id") or row.client_sample_id,
            "declared_containers": declaration.get("containers", []),
        }
        if row.sample_id is None:
            expected.append(entry)
            continue
        sample = row.sample
        entry.update(
            lab_id=sample.lab_id,
            received_at=sample.received_at,
            containers=[
                {
                    "label": container.label,
                    "planned_code": codes.get(container.label, ""),
                    "description": container.description,
                    "preservation": container.preservation,
                    "condition": container.condition,
                }
                for container in sample.containers.all()
            ],
            **facts[sample.pk],
        )
        received.append(entry)
    history = sorted(
        (
            {**correction, "client_sample_id": entry["client_sample_id"], "lab_id": entry["lab_id"]}
            for entry in received
            for correction in entry["corrections"]
        ),
        key=lambda correction: correction["at"],
    )
    return {"accepted": accepted, "received": received, "expected": expected, "history": history}
