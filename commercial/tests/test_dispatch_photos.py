import hashlib
import io
from importlib import import_module
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, connection, transaction
from PIL import Image, ImageFile
from PIL.PngImagePlugin import PngInfo

from accounts.models import User
from commercial import direct_handover, dispatch_photos, field_devices, submissions
from commercial.models import DispatchPhoto, Submission
from core.models import AuditEvent
from receipt.models import CustodyEvent

from .conftest import make_user
from .test_concurrency import race
from .test_direct_handover import handover as direct
from .test_direct_handover import receive as receive_direct
from .test_field_dispatch import dispatch, receive
from .test_field_shipment_submission import register
from .test_submissions import accepted, add_sample, draft, submit

pytestmark = pytest.mark.django_db
both_handover_types = pytest.mark.parametrize(
    "handover", [dispatch, direct], ids=["carrier", "direct"], indirect=True
)


@pytest.fixture
def handover(lab, request):
    submission = accepted(lab)
    sampler = lab["a"]["user"]
    device = register(sampler)
    record = getattr(request, "param", dispatch)
    return submission, sampler, device, record(submission, sampler, device)


def picture(color="navy", *, format="PNG", mode="RGB", size=(8, 6), **options):
    buffer = io.BytesIO()
    Image.new(mode, size, color).save(buffer, format=format, **options)
    return buffer.getvalue()


def upload(handover, data=None, **changes):
    submission, sampler, device, event = handover
    data = picture() if data is None else data
    return dispatch_photos.add_dispatch_photo(
        **{
            "actor": sampler,
            "browser_id": device.browser_id,
            "submission_id": submission.pk,
            "dispatch_id": event.pk,
            "kind": DispatchPhoto.Kind.LABEL,
            "uploaded": SimpleUploadedFile("client-filename.svg", data, content_type="text/html"),
            "sha256": hashlib.sha256(data).hexdigest(),
            **changes,
        }
    )


def photo_events():
    return AuditEvent.objects.filter(action=dispatch_photos.PHOTO_ADDED_ACTION)


@both_handover_types
def test_upload_keeps_original_bytes_and_attribution_after_receipt(lab, handover):
    submission, sampler, device, dispatch_event = handover
    snapshot = submission.snapshots.get()
    if dispatch_event.action == direct_handover.DIRECT_HANDOVER_ACTION:
        received = receive_direct(lab, submission, dispatch_event)
    else:
        received = receive(lab, submission, submission.samples.get().pk)
    custody = CustodyEvent.objects.filter(sample=received).get()

    original = picture(format="JPEG", comment=b"Instrument label field image")
    photo, created = upload(handover, data=original, kind=DispatchPhoto.Kind.SEAL)

    assert created
    stored = DispatchPhoto.objects.get(pk=photo.pk)
    assert stored.dispatch == dispatch_event
    assert stored.device == device
    assert bytes(stored.content) == original
    assert stored.size == len(original)
    assert stored.sha256 == hashlib.sha256(original).hexdigest()
    assert stored.content_type == "image/jpeg"
    assert stored.uploaded_at > dispatch_event.occurred_at
    assert stored.uploaded_at >= custody.occurred_at
    audit = photo_events().get()
    assert audit.actor == sampler
    assert audit.object_type == Submission._meta.label_lower
    assert audit.object_id == str(submission.pk)
    assert audit.after == {
        "dispatch_id": str(dispatch_event.pk),
        "snapshot": snapshot.number,
        "snapshot_id": str(snapshot.pk),
        "photo_id": str(photo.pk),
        "kind": "seal",
        "sha256": stored.sha256,
        "size": len(original),
        "content_type": "image/jpeg",
        "uploader_name": sampler.get_username(),
        "field_device_name": device.name,
        "field_device_id": device.pk,
    }
    assert submission.snapshots.get().data == snapshot.data
    assert AuditEvent.objects.get(pk=dispatch_event.pk).after == dispatch_event.after
    assert list(CustodyEvent.objects.filter(sample=received)) == [custody]
    assert upload(handover, data=original, kind=DispatchPhoto.Kind.SEAL) == (photo, False)
    assert DispatchPhoto.objects.get(pk=photo.pk).uploaded_at == stored.uploaded_at
    assert photo_events().count() == 1


@both_handover_types
def test_requires_original_active_sampler_and_registration(lab, handover):
    submission, sampler, device, _ = handover
    other_sampler = make_user("other_photo_sampler", client=submission.client)
    foreign_sampler = lab["b"]["user"]
    foreign_device = register(foreign_sampler)
    with pytest.raises(Submission.DoesNotExist):
        upload(handover, actor=foreign_sampler, browser_id=foreign_device.browser_id)
    for changes in (
        {"actor": lab["pm"]},
        {"actor": other_sampler, "browser_id": register(other_sampler).browser_id},
        {"browser_id": register(sampler, "Other tablet").browser_id},
        {"browser_id": uuid4()},
    ):
        with pytest.raises(PermissionDenied):
            upload(handover, **changes)
    for account_state in (
        {"is_active": False},
        {"is_active": True, "client": foreign_sampler.client},
    ):
        User.objects.filter(pk=sampler.pk).update(**account_state)
        with pytest.raises(PermissionDenied):
            upload(handover)

    User.objects.filter(pk=sampler.pk).update(client=submission.client)
    assert upload(handover)[1]
    field_devices.revoke_device(actor=lab["pm"], pk=device.pk, reason="Replaced tablet")
    with pytest.raises(PermissionDenied):
        upload(handover)
    assert DispatchPhoto.objects.count() == photo_events().count() == 1


@both_handover_types
def test_rejects_unrelated_event_or_version(lab, handover):
    submission, sampler, device, event = handover
    other_submission = accepted(lab)
    other_dispatch = dispatch(other_submission, sampler, device)
    other_action = (
        AuditEvent.objects.filter(object_id=str(submission.pk)).exclude(pk=event.pk).first()
    )
    wrong_version = AuditEvent.objects.create(
        actor=sampler,
        action=event.action,
        object_type=event.object_type,
        object_id=event.object_id,
        after={**event.after, "snapshot_id": other_dispatch.after["snapshot_id"]},
    )
    for dispatch_id in (other_dispatch.pk, other_action.pk, wrong_version.pk, uuid4()):
        with pytest.raises(AuditEvent.DoesNotExist):
            upload(handover, dispatch_id=dispatch_id)
    assert not DispatchPhoto.objects.exists()
    assert not photo_events().exists()


def test_direct_upload_requires_the_accepted_version_even_for_the_same_shipment(lab):
    submission = draft(lab)
    add_sample(lab, submission)
    returned = submit(lab, submission).snapshots.get()
    submissions.return_submission(
        actor=lab["custodian"],
        submission_id=submission.pk,
        snapshot_number=returned.number,
        reason="Check collection details",
    )
    submission = submit(lab, submission)
    submission = submissions.accept_submission(
        actor=lab["pm"],
        submission_id=submission.pk,
        snapshot_number=submission.snapshots.latest("number").number,
    )
    sampler = lab["a"]["user"]
    device = register(sampler)
    event = direct(submission, sampler, device)
    wrong_number = AuditEvent.objects.create(
        actor=sampler,
        action=event.action,
        object_type=event.object_type,
        object_id=event.object_id,
        after={**event.after, "snapshot": returned.number},
    )
    returned_version = AuditEvent.objects.create(
        actor=sampler,
        action=event.action,
        object_type=event.object_type,
        object_id=event.object_id,
        after={**wrong_number.after, "snapshot_id": str(returned.pk)},
    )

    for invalid in (wrong_number, returned_version):
        with pytest.raises(AuditEvent.DoesNotExist):
            upload((submission, sampler, device, invalid))
    assert upload((submission, sampler, device, event))[1]
    assert DispatchPhoto.objects.count() == photo_events().count() == 1


def test_rejects_invalid_kind_file_and_browser_checksum(handover):
    for changes, field, error in (
        ({"kind": "other"}, "kind", "photo kind"),
        ({"uploaded": None}, "uploaded", "Choose a photo"),
        ({"data": b""}, "uploaded", "empty"),
        ({"sha256": "z" * 64}, "sha256", "valid SHA-256"),
        ({"sha256": "0" * 64}, "sha256", "does not match"),
        ({"data": b"<svg/>"}, "uploaded", "still JPEG or PNG"),
        ({"data": picture(format="GIF")}, "uploaded", "still JPEG or PNG"),
    ):
        with pytest.raises(ValidationError) as exc:
            upload(handover, **changes)
        assert error in exc.value.message_dict[field][0]
    assert not DispatchPhoto.objects.exists()
    assert not photo_events().exists()


def test_rejects_animation_oversize_and_truncation(handover, monkeypatch):
    # WeasyPrint can enable tolerant decoding in its process. Evidence still decodes strictly.
    monkeypatch.setattr(ImageFile, "LOAD_TRUNCATED_IMAGES", True)
    animated = picture(save_all=True, append_images=[Image.new("RGB", (8, 6), "gold")])
    for data, error in (
        (animated, "still JPEG or PNG"),
        (picture(format="JPEG")[:-10], "still JPEG or PNG"),
        (picture()[:-12], "still JPEG or PNG"),
        (picture(0, mode="1", size=(4_001, 4_000)), "16 million pixels"),
    ):
        with pytest.raises(ValidationError, match=error):
            upload(handover, data=data)
    oversized = picture() + bytes(dispatch_photos.MAX_PHOTO_BYTES)
    uploaded = SimpleUploadedFile("oversize.png", oversized)
    for size in (len(oversized), 1):
        uploaded.size = size
        with pytest.raises(ValidationError, match="10 MiB"):
            upload(handover, data=oversized, uploaded=uploaded)
    assert ImageFile.LOAD_TRUNCATED_IMAGES is True
    assert not DispatchPhoto.objects.exists()
    assert not photo_events().exists()


def test_png_requires_an_intact_iend_and_preserves_ancillary_metadata(handover):
    metadata = PngInfo()
    metadata.add_text("Description", "Cooler at handover")
    original = picture(pnginfo=metadata)
    truncated = original[:-1]
    damaged_checksum = truncated + bytes([original[-1] ^ 1])
    for data in (truncated, damaged_checksum, truncated + original[-12:]):
        with pytest.raises(ValidationError, match="still JPEG or PNG"):
            upload(handover, data=data)

    photo, created = upload(handover, data=original)
    assert created
    assert photo.content_type == "image/png"
    assert bytes(DispatchPhoto.objects.get(pk=photo.pk).content) == original


@pytest.mark.django_db(transaction=True)
def test_concurrent_retries_and_limit_keep_one_row_and_audit_per_photo(handover):
    first, second = race(lambda: upload(handover), lambda: upload(handover))
    assert first[0] == second[0]
    assert sorted((first[1], second[1])) == [False, True]

    limit = dispatch_photos.MAX_PHOTOS_PER_DISPATCH
    for index in range(limit - 2):
        assert upload(handover, data=picture((index, 0, 0)))[1]
    contenders = race(
        lambda: upload(handover, data=picture("fuchsia")),
        lambda: upload(handover, data=picture("green")),
    )
    assert sum(isinstance(result, ValidationError) for result in contenders) == 1
    assert sum(isinstance(result, tuple) and result[1] for result in contenders) == 1
    assert upload(handover) == (first[0], False)
    with pytest.raises(ValidationError, match="different kind"):
        upload(handover, kind=DispatchPhoto.Kind.COOLER)
    with pytest.raises(ValidationError, match="does not match"):
        upload(handover, data=picture("ivory"), sha256=first[0].sha256)
    assert DispatchPhoto.objects.count() == photo_events().count() == limit


def test_failed_audit_rolls_back_photo_and_allows_retry(handover, monkeypatch):
    record_event = dispatch_photos.record_event

    def fail_after_insert(**event):
        record_event(**event)
        raise RuntimeError("audit failed")

    with monkeypatch.context() as patch:
        patch.setattr(dispatch_photos, "record_event", fail_after_insert)
        with pytest.raises(RuntimeError, match="audit failed"):
            upload(handover)
    assert not DispatchPhoto.objects.exists()
    assert not photo_events().exists()
    assert upload(handover)[1]
    assert DispatchPhoto.objects.count() == photo_events().count() == 1


def test_stored_dispatch_photo_survives_edits_deletion_and_schema_rollback(handover):
    original = picture()
    photo, _ = upload(handover, data=original)
    photos = DispatchPhoto.objects.filter(pk=photo.pk)

    with pytest.raises(DatabaseError, match="Historical records"), transaction.atomic():
        photos.update(content=b"changed")
    with pytest.raises(DatabaseError, match="Historical records"), transaction.atomic():
        photos.delete()

    migration = import_module("commercial.migrations.0016_dispatch_photo")
    with pytest.raises(RuntimeError, match="Keep the dispatch photo schema"):
        migration.preserve_photos(apps, SimpleNamespace(connection=connection))

    assert bytes(photos.get().content) == original
