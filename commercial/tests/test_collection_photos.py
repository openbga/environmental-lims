"""Photos a sampler attaches to a recorded field collection (#240)."""

import hashlib
from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, connection, transaction
from django.utils import timezone

from commercial import collection_photos, dispatch_photos, field_devices, submissions
from commercial.models import CollectionPhoto, Submission
from core.models import AuditEvent

from .conftest import make_user
from .test_concurrency import race
from .test_dispatch_photos import picture
from .test_field_dispatch import dispatch
from .test_field_shipment_submission import register
from .test_submissions import add_sample, current, draft, submit

pytestmark = pytest.mark.django_db


def collect(submission, sample, sampler, device):
    field_devices.record_collection(
        actor=sampler,
        browser_id=device.browser_id,
        submission_id=submission.pk,
        sample_id=sample.pk,
        expected_revision=current(submission),
        collected_at=timezone.now() - timedelta(hours=1),
        collector_name="Example field sampler",
        collection_location="Synthetic north port",
        delivery_id=uuid4(),
        time_zone="America/Chicago",
    )
    return collection_photos.collection_events(submission).get(after__sample_id=sample.pk)


@pytest.fixture
def collection(lab):
    submission = draft(lab)
    sample = add_sample(
        lab, submission, collected_at=None, planned_collection_on=timezone.localdate()
    )
    sampler = lab["a"]["user"]
    device = register(sampler)
    return submission, sampler, device, collect(submission, sample, sampler, device)


def upload(collection, data=None, **changes):
    submission, sampler, device, event = collection
    data = picture() if data is None else data
    return collection_photos.add_collection_photo(
        **{
            "actor": sampler,
            "browser_id": device.browser_id,
            "submission_id": submission.pk,
            "collection_id": event.pk,
            "kind": CollectionPhoto.Kind.SAMPLING_POINT,
            "uploaded": SimpleUploadedFile("client-name.svg", data, content_type="text/html"),
            "sha256": hashlib.sha256(data).hexdigest(),
            **changes,
        }
    )


def photo_events():
    return AuditEvent.objects.filter(action=collection_photos.PHOTO_ADDED_ACTION)


def test_photo_keeps_original_bytes_and_changes_nothing_recorded(lab, collection):
    submission, sampler, device, event = collection
    revision = current(submission)
    sample = submission.samples.get()
    original = picture(format="JPEG", comment=b"Synthetic sampling point")

    photo, created = upload(collection, data=original)

    assert created
    stored = CollectionPhoto.objects.with_content().get(pk=photo.pk)
    assert stored.collection == event and stored.device == device
    assert bytes(stored.content) == original
    assert stored.size == len(original) and stored.content_type == "image/jpeg"
    assert stored.sha256 == hashlib.sha256(original).hexdigest()
    assert stored.uploaded_at > event.occurred_at
    assert photo_events().get().after == {
        "collection_id": str(event.pk),
        "sample_id": sample.pk,
        "client_sample_id": sample.client_sample_id,
        "photo_id": str(photo.pk),
        "kind": "sampling_point",
        "sha256": stored.sha256,
        "size": len(original),
        "content_type": "image/jpeg",
        "uploader_name": sampler.get_username(),
        "field_device_name": device.name,
        "field_device_id": device.pk,
    }
    # The draft keeps its revision and observations: a prepared plan is not made stale.
    assert current(submission) == revision
    assert AuditEvent.objects.get(pk=event.pk).after == event.after
    assert submission.samples.get().collected_at == sample.collected_at

    # The same file and type confirms the existing photo.
    assert upload(collection, data=original) == (photo, False)
    with pytest.raises(ValidationError, match="different type"):
        upload(collection, data=original, kind=CollectionPhoto.Kind.LABEL)
    assert CollectionPhoto.objects.count() == photo_events().count() == 1

    # Photos can still be attached after the shipment is sent; the version stays as sent.
    sent = submit(lab, submission).snapshots.get()
    assert upload(collection, data=picture("teal"), kind=CollectionPhoto.Kind.SAMPLE)[1]
    assert submission.snapshots.get().data == sent.data
    assert "photo" not in str(sent.data)


def test_only_the_recording_sampler_and_registration_can_attach(lab, collection):
    submission, sampler, device, _ = collection
    colleague = make_user("collection_colleague", client=submission.client)
    foreign = lab["b"]["user"]
    with pytest.raises(Submission.DoesNotExist):
        upload(collection, actor=foreign, browser_id=register(foreign).browser_id)
    for changes in (
        {"actor": lab["custodian"]},
        {"actor": colleague, "browser_id": register(colleague).browser_id},
        {"browser_id": register(sampler, "Second tablet").browser_id},
        {"browser_id": uuid4()},
    ):
        with pytest.raises(PermissionDenied):
            upload(collection, **changes)
    assert upload(collection)[1]
    field_devices.revoke_device(actor=lab["custodian"], pk=device.pk, reason="Lost tablet")
    with pytest.raises(PermissionDenied):
        upload(collection, data=picture("red"))
    assert CollectionPhoto.objects.count() == photo_events().count() == 1


def test_only_a_field_collection_on_this_shipment_takes_photos(lab, collection):
    submission, sampler, device, event = collection
    other = draft(lab)
    other_sample = add_sample(lab, other, collected_at=None)
    other_collection = collect(other, other_sample, sampler, device)
    created = AuditEvent.objects.filter(object_id=str(submission.pk)).exclude(pk=event.pk).first()
    for collection_id in (other_collection.pk, created.pk, uuid4()):
        with pytest.raises(AuditEvent.DoesNotExist):
            upload(collection, collection_id=collection_id)

    shipment = submissions.accept_submission(
        actor=lab["pm"], submission_id=submit(lab, other).pk, snapshot_number=1
    )
    handover = dispatch(shipment, sampler, device)
    with pytest.raises(AuditEvent.DoesNotExist):
        upload((shipment, sampler, device, handover))
    assert not CollectionPhoto.objects.exists()


def test_refusals_say_why_and_keep_the_attached_photos(collection):
    limit = collection_photos.MAX_PHOTOS_PER_COLLECTION
    for index in range(limit):
        assert upload(collection, data=picture((index, 0, 0)))[1]
    with pytest.raises(ValidationError, match=f"at most {limit} photos per collection"):
        upload(collection, data=picture("gold"))
    oversized = picture() + bytes(dispatch_photos.MAX_PHOTO_BYTES)
    for data, field, message in (
        (oversized, "uploaded", "at most 10 MiB"),
        (picture(0, mode="1", size=(4_001, 4_000)), "uploaded", "16 million pixels"),
        (picture(format="GIF"), "uploaded", "still JPEG or PNG"),
        (b"%PDF-1.7 synthetic", "uploaded", "still JPEG or PNG"),
    ):
        with pytest.raises(ValidationError) as refused:
            upload(collection, data=data)
        assert message in refused.value.message_dict[field][0]
    with pytest.raises(ValidationError) as refused:
        upload(collection, kind="cooler")
    assert "photo kind" in refused.value.message_dict["kind"][0]
    assert CollectionPhoto.objects.count() == photo_events().count() == limit


@pytest.mark.django_db(transaction=True)
def test_concurrent_attachments_respect_the_limit_and_one_row_per_file(collection):
    first, second = race(lambda: upload(collection), lambda: upload(collection))
    assert sorted((first[1], second[1])) == [False, True]
    limit = collection_photos.MAX_PHOTOS_PER_COLLECTION
    for index in range(limit - 2):
        assert upload(collection, data=picture((index, 9, 9)))[1]
    contenders = race(
        lambda: upload(collection, data=picture("fuchsia")),
        lambda: upload(collection, data=picture("green")),
    )
    assert sum(isinstance(result, ValidationError) for result in contenders) == 1
    assert CollectionPhoto.objects.count() == photo_events().count() == limit


def test_stored_collection_photo_cannot_change_and_blocks_schema_rollback(collection):
    original = picture()
    photo, _ = upload(collection, data=original)
    photos = CollectionPhoto.objects.filter(pk=photo.pk)
    with pytest.raises(DatabaseError, match="Historical records"), transaction.atomic():
        photos.update(content=b"changed")
    with pytest.raises(DatabaseError, match="Historical records"), transaction.atomic():
        photos.delete()
    migration = import_module("commercial.migrations.0019_collection_photo")
    with pytest.raises(RuntimeError, match="Keep the collection photo schema"):
        migration.preserve_photos(apps, SimpleNamespace(connection=connection))
    assert bytes(CollectionPhoto.objects.with_content().get().content) == original
