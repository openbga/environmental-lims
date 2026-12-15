"""Saved photo bytes, receipt comparison and rollback for both field collection paths."""

from hashlib import sha256

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from commercial import collection_photos, field_devices
from commercial.field_collection_access import RECORDED_HEADER, SCOPE_HEADER
from commercial.field_new_collections import NEW_COLLECTION_CONFLICT
from commercial.models import CollectionPhoto, FieldCollectionDelivery, Submission
from commercial.views import _field_delivery_comparisons
from core.models import AuditEvent

from .test_dispatch_photos import picture
from .test_field_device_views import (
    _check_saved,
    _collection_form_path,
    _sample,
    _saved_entry,
    _submission,
)
from .test_field_new_collection_send import entry, records, send
from .test_field_new_collection_send import sampler as sampler

pytestmark = pytest.mark.django_db


def photo(content, kind="sampling_point"):
    return {
        "photo_file": SimpleUploadedFile("original.jpg", content),
        "photo_sha256": sha256(content).hexdigest(),
        "photo_kind": kind,
    }


@pytest.fixture(params=["planned", "new"])
def delivery(lab, sampler, request):
    client, device, scope = sampler
    if request.param == "new":
        data = entry(lab["a"]["project"], [lab["tests"]["lead"]])
        return None, lambda **extra: send(client, scope, {**data, **extra})
    sample = _sample(_submission(lab["a"], "SUB-01", "COC-01"), "Prepared sample")
    sample.tests.add(lab["tests"]["lead"])
    saved = _saved_entry(sample, include_fields=True)
    headers = {SCOPE_HEADER: scope, "X-Field-Collection-Send": "1"}

    def deliver(**extra):
        return client.post(
            _collection_form_path(sample), {**saved["fields"], **extra}, headers=headers
        )

    return saved, deliver


def test_collection_and_original_are_one_receipt_on_retry(delivery, sampler, lab):
    saved, deliver = delivery
    client, device, scope = sampler
    image = picture(format="JPEG")
    first = deliver(**photo(image))
    assert first.status_code == (204 if saved else 200)
    delivery = FieldCollectionDelivery.objects.get()
    assert first[RECORDED_HEADER] == str(delivery.delivery_id)
    expected = {"kind": "sampling_point", "sha256": sha256(image).hexdigest()}
    assert delivery.event.after["delivery_photo"] == expected
    original = CollectionPhoto.objects.with_content().get()
    assert original.collection == delivery.event and bytes(original.content) == image
    assert original.device == device and original.kind == expected["kind"]
    assert original.sha256 == expected["sha256"]
    action = AuditEvent.objects.get(action=collection_photos.PHOTO_ADDED_ACTION)
    assert action.actor_id == device.owner_id and action.after["photo_id"] == str(original.pk)
    if saved:

        def status(**values):
            row = {**saved, "fields": {**saved["fields"], **values}}
            return _check_saved(client, scope, row).json()["entries"][0]["state"]

        assert status(photo_kind=original.kind, photo_sha256=original.sha256) == "recorded"
        assert status(photo_kind="sample", photo_sha256=original.sha256) == "blocked"
        assert status() == "blocked"
    else:
        assert first.json()["state"] == "recorded"
    repeated = deliver(**photo(image))
    assert repeated[RECORDED_HEADER] == first[RECORDED_HEADER]
    if not saved:
        assert repeated.json()["state"] == "replayed"
    for _ in range(2):
        assert deliver(**photo(image, "label")).status_code == 409
        assert deliver(**photo(picture("orange"))).status_code == 409
        assert deliver().status_code == 409
        altered = {**photo(picture("green")), "photo_sha256": original.sha256}
        assert deliver(**altered).status_code == 422
    conflicts = AuditEvent.objects.filter(
        action=field_devices.COLLECTION_DELIVERY_CONFLICT if saved else NEW_COLLECTION_CONFLICT
    )
    assert conflicts.count() == 3
    assert all(event.before["delivery_photo"] == expected for event in conflicts)
    assert CollectionPhoto.objects.count() == FieldCollectionDelivery.objects.count() == 1
    submission = Submission.objects.get()
    _field_delivery_comparisons(conflicts, submission)
    rows = [row for event in conflicts for row in event.delivery_rows if row[0].startswith("Photo")]
    other_hash = sha256(picture("orange")).hexdigest()
    assert ("Photo subject", "Sampling point", "Bottle label") in rows
    assert ("Photo SHA-256", original.sha256, other_hash) in rows
    assert ("Photo SHA-256", original.sha256, None) in rows
    if saved:
        # Intake cannot see a private draft under a reused delivery identifier.
        hidden = next(event for event in conflicts if not event.after.get("delivery_photo"))
        hidden.before = {**hidden.before, "submission_id": str(submission.pk + 999)}
        _field_delivery_comparisons([hidden], submission)
        assert not hidden.original_visible
        assert not any(label.startswith("Photo") for label, *_ in hidden.delivery_rows)
    else:
        staff = type(client)()
        staff.force_login(lab["custodian"])
        response = staff.get(reverse("commercial:submission-detail", args=[submission.pk]))
        assert response.status_code == 200
        assert b"Photo subject" in response.content and other_hash.encode() in response.content
    # A later attachment must not change what the saved delivery originally contained.
    for colour in ("red", "green", "black", "grey", "yellow"):
        values = photo(picture(colour))
        collection_photos.add_collection_photo(
            actor=action.actor,
            browser_id=device.browser_id,
            submission_id=delivery.event.object_id,
            collection_id=delivery.event.pk,
            kind=values["photo_kind"],
            uploaded=values["photo_file"],
            sha256=values["photo_sha256"],
        )
    assert CollectionPhoto.objects.count() == 6
    assert deliver(**photo(image))[RECORDED_HEADER] == first[RECORDED_HEADER]
    with pytest.raises(ValidationError, match="at most 6"):
        values = photo(picture("cyan"))
        collection_photos.add_collection_photo(
            actor=action.actor,
            browser_id=device.browser_id,
            submission_id=delivery.event.object_id,
            collection_id=delivery.event.pk,
            kind=values["photo_kind"],
            uploaded=values["photo_file"],
            sha256=values["photo_sha256"],
        )


def test_incomplete_or_invalid_photo_does_not_record_observations(delivery):
    saved, deliver = delivery
    baseline = records()
    invalid = (
        {"photo_kind": "sample"},
        {"photo_kind": ["label", ""]},
        {"photo_file": "label.png"},
        {"photo_sha256": ["0" * 64, ""]},
        photo(b"not an image"),
        {**photo(picture()), "photo_sha256": "0" * 64},
        photo(picture(), "cooler"),
        {**photo(picture()), "photo_file": [photo(picture())["photo_file"] for _ in range(2)]},
    )
    for data in invalid:
        response = deliver(**data)
        assert response.status_code == 422 and response.json()["problems"]
        assert records() == baseline and not CollectionPhoto.objects.exists()
    if saved:
        assert Submission.objects.get().samples.get().collected_at is None
    assert RECORDED_HEADER in deliver()
    assert deliver(**photo(picture())).status_code == 409
    assert not CollectionPhoto.objects.exists()


def test_photo_audit_failure_undoes_the_entire_delivery(delivery, monkeypatch):
    saved, deliver = delivery
    baseline = records()

    def unavailable(**_):
        raise RuntimeError("photo audit failure")

    monkeypatch.setattr(collection_photos, "record_event", unavailable)
    with pytest.raises(RuntimeError, match="photo audit failure"):
        deliver(**photo(picture()))
    assert records() == baseline and not CollectionPhoto.objects.exists()
    if saved:
        assert Submission.objects.get().samples.get().collected_at is None
