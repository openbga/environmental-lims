"""Resolve browser-saved collections against authorized plans and immutable receipts."""

import json
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db.models import Exists, OuterRef
from django.urls import reverse

from . import field_devices
from .field_device_forms import FIELD_DATA_NAMES, FieldSampleCollectionForm
from .models import FieldCollectionDelivery, Submission, SubmissionSample

_COLLECTION_FIELDS = {
    "time_zone",
    "collection_started_at",
    "collection_started_at_occurrence",
    "collected_at",
    "collected_at_occurrence",
    "collector_name",
    "collection_location",
    "device_position",
    "photo_kind",
    "photo_sha256",
    "delivery_id",
    "expected_revision",
    *FIELD_DATA_NAMES,
    *(f"{name}_occurrence" for name in FIELD_DATA_NAMES),
}
_MAX_ENTRIES = 50
_MAX_BODY_BYTES = 128 * 1024
_ENTRY_METADATA = {"submission_id", "sample_id", "delivery_id", "expected_revision"}


def _positive_integer(value):
    if type(value) is str and len(value) <= 19 and value.isascii() and value.isdecimal():
        value = int(value)
    if type(value) is not int or not 1 <= value < 2**63:
        raise ValueError
    return value


def parse_status_request(body):
    if len(body) > _MAX_BODY_BYTES:
        raise ValueError
    payload = json.loads(body)
    if not isinstance(payload, dict):
        raise ValueError
    entries = payload.get("entries")
    if not isinstance(entries, list) or len(entries) > _MAX_ENTRIES:
        raise ValueError
    shipments = payload.get("shipments", [])
    if not isinstance(shipments, list) or len(shipments) > _MAX_ENTRIES:
        raise ValueError
    shipment_ids = [_positive_integer(pk) for pk in shipments]
    parsed = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("delivery_id"), str):
            raise ValueError
        fields = entry.get("fields")
        if fields is not None and (
            not isinstance(fields, dict)
            or fields.keys() - _COLLECTION_FIELDS
            or any(not isinstance(value, str) for value in fields.values())
        ):
            raise ValueError
        parsed.append(
            {
                "submission_id": _positive_integer(entry.get("submission_id")),
                "sample_id": _positive_integer(entry.get("sample_id")),
                "delivery_id": UUID(entry["delivery_id"]),
                "expected_revision": _positive_integer(entry.get("expected_revision")),
                "fields": fields,
            }
        )
    clock_check = (
        payload.get("clock_check") is True
        and len(entries) == 1
        and entries[0].keys() == _ENTRY_METADATA
    )
    return parsed, clock_check, shipment_ids


def _receipt_matches(receipt, submission, sample_id, expected_revision, fields):
    if fields is None:
        return False
    form = FieldSampleCollectionForm(
        {**fields, "expected_revision": expected_revision, "delivery_id": receipt.delivery_id},
        sample=None,
        submission=submission,
        original=receipt.event.after,
    )
    if not form.is_valid():
        return False
    collection = {key: value for key, value in form.cleaned_data.items() if key != "delivery_id"}
    # Status compares metadata only. A send always revalidates the actual uploaded bytes.
    if "photo_kind" in fields or "photo_sha256" in fields:
        collection["delivery_photo"] = {
            "kind": fields.get("photo_kind"),
            "sha256": fields.get("photo_sha256"),
        }
    try:
        return field_devices.matches_collection_delivery(
            receipt, submission_id=submission.pk, sample_id=sample_id, **collection
        )
    except ValidationError:
        return False


def _entry_status(entry, submission, sample, receipt, compatible_plans):
    submission_id, sample_id = entry["submission_id"], entry["sample_id"]
    result = {
        "submission_id": str(submission_id),
        "sample_id": str(sample_id),
        "delivery_id": str(entry["delivery_id"]),
        "state": "blocked",
        "owned": submission is not None,
        # A local sheet says delivery is unconfirmed. A used identifier needs
        # reconciliation, even when this metadata-only check omits observations.
        "can_print_saved": submission is not None and receipt is None,
    }
    if submission is None:
        return result
    if sample is not None and sample.submission_id != submission_id:
        sample = None
    if sample is not None:
        result["label"] = sample.client_sample_id
    if receipt is not None:
        if (
            receipt.event.object_id != str(submission_id)
            or receipt.event.after["sample_id"] != sample_id
        ):
            return result
        # The same registration has a receipt for this owned target. A browser
        # can check its observations separately for an exact acknowledgement.
        result["has_receipt"] = True
        if _receipt_matches(
            receipt, submission, sample_id, entry["expected_revision"], entry["fields"]
        ):
            result["state"] = "recorded"
        return result
    if sample is not None:
        sample.submission = submission
        if sample.has_requested_tests and field_devices.collection_is_eligible(sample):
            revision = entry["expected_revision"]
            compatible = (
                submission.revision == revision
                or (submission_id, sample_id, revision) in compatible_plans
            )
            result["state"] = "open" if compatible else "stale"
            result["url"] = reverse("field:collect-sample", args=[submission_id, sample_id])
    return result


def collection_statuses(actor, device, entries):
    submission_ids = {entry["submission_id"] for entry in entries}
    # Check ownership independently of sample existence so a deleted sample can be acknowledged.
    submissions = Submission.objects.filter(
        pk__in=submission_ids,
        client_id=device.client_id,
        client__users__pk=actor.pk,
        client__users__is_active=True,
    ).in_bulk()
    samples = (
        field_devices.client_collection_samples(actor)
        .filter(submission_id__in=submissions)
        .annotate(
            has_requested_tests=Exists(
                SubmissionSample.tests.through.objects.filter(submissionsample_id=OuterRef("pk"))
            )
        )
        .in_bulk({entry["sample_id"] for entry in entries})
    )
    receipts = {
        receipt.delivery_id: receipt
        for receipt in FieldCollectionDelivery.objects.select_related("event").filter(
            device=device, delivery_id__in={entry["delivery_id"] for entry in entries}
        )
    }
    compatible_plans = field_devices.sibling_collection_plans(
        device,
        (
            (submissions[entry["submission_id"]], entry["sample_id"], entry["expected_revision"])
            for entry in entries
            if entry["submission_id"] in submissions and entry["delivery_id"] not in receipts
        ),
    )
    return [
        _entry_status(
            entry,
            submissions.get(entry["submission_id"]),
            samples.get(entry["sample_id"]),
            receipts.get(entry["delivery_id"]),
            compatible_plans,
        )
        for entry in entries
    ]
