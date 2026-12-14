"""A custodian's optional original photo of the condition seen at laboratory receipt."""

import hashlib
import html
import io
import re
from datetime import timedelta
from decimal import Decimal
from importlib import import_module
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, connection, transaction
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from accounts.models import User
from core.models import AuditEvent
from receipt import corrections, photos
from receipt.models import (
    MAX_RECEIPT_PHOTO_BYTES,
    CustodyEvent,
    Order,
    ReceiptPhoto,
    Sample,
)
from receipt.services import create_order, receive_order_sample, receive_sample

pytestmark = pytest.mark.django_db


def picture(color="firebrick", *, format="PNG", size=(12, 8)):
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format=format)
    return buffer.getvalue()


def upload(content=None, name="damage.png", content_type="image/png"):
    return SimpleUploadedFile(name, picture() if content is None else content, content_type)


def _sample_inputs(data):
    return {
        key: value
        for key, value in data.items()
        if key not in {"project", "coc_reference", "container_description", "container_condition"}
    }


def _local(moment):
    return timezone.localtime(moment).strftime("%Y-%m-%dT%H:%M")


def _create_payload(receipt_data, **overrides):
    """The Receive sample form (new chain of custody) for the shared synthetic receipt data."""
    values = {
        **receipt_data,
        "project": receipt_data["project"].pk,
        "tests": [receipt_data["tests"][0].pk],
        "collection_started_at": "",
        "collected_at": _local(receipt_data["collected_at"] - timedelta(minutes=5)),
        "received_at": _local(receipt_data["received_at"] - timedelta(minutes=2)),
        "discrepancy": "One bottle broken in the cooler",
        "disposition": "qualify",
        "disposition_note": "Client informed; analyse the intact bottle",
        "container_condition": "Broken",
        **overrides,
    }
    return values


def _client_user(owner, name="portal-client"):
    user = User.objects.create_user(name, f"{name}@example.invalid", "test-password-729!")
    user.client = owner
    user.save()
    return user


def test_new_sample_receipt_keeps_the_original_photo_with_attributed_history(
    client, staff, receipt_data
):
    custodian = staff("photo-custodian", "custodian")
    custodian.first_name, custodian.last_name = "Casey", "Custodian"
    custodian.save()
    content = picture()
    client.force_login(custodian)
    response = client.post(
        reverse("receipt:sample-create"),
        _create_payload(receipt_data, receipt_photo=upload(content, name="IMG_0001.PNG")),
    )
    assert response.status_code == 302, response.context["form"].errors
    sample = Sample.objects.get()
    photo = ReceiptPhoto.objects.with_content().get()
    receipt_event = CustodyEvent.objects.get(sample=sample, kind="receipt")
    assert photo.sample == sample and photo.custody_event == receipt_event
    assert photo.attached_by == custodian
    assert bytes(photo.content) == content
    assert photo.sha256 == hashlib.sha256(content).hexdigest()
    assert (photo.size, photo.content_type) == (len(content), "image/png")

    audit = AuditEvent.objects.get(action="sample.received", object_id=str(sample.pk))
    assert audit.actor == custodian
    assert audit.after["receipt_photo"] == {
        "photo_id": photo.pk,
        "sha256": photo.sha256,
        "size": len(content),
        "content_type": "image/png",
    }

    # A different staff member, who cannot receive samples, opens the history and the original.
    analyst = staff("photo-analyst", "analyst")
    client.force_login(analyst)
    detail = client.get(reverse("receipt:sample-detail", args=[sample.pk]))
    url = reverse("receipt:sample-receipt-photo", args=[sample.pk])
    body = detail.content.decode()
    assert "Laboratory receipt photo attached" in body
    assert "Attached at receipt by Casey Custodian" in body
    assert photo.sha256 in body
    assert url in body
    # The history link's accessible name starts with its visible text (label in name).
    links = [
        link
        for link in re.findall(rf'<a href="{re.escape(url)}"[^>]*>.*?</a>', body, re.S)
        if "Download original photo" in link
    ]
    assert len(links) == 1 and "aria-label" not in links[0]
    name = " ".join(html.unescape(re.sub(r"<[^>]+>", "", links[0])).split())
    assert name == f"Download original photo (laboratory receipt photo of {sample.lab_id})"
    download = client.get(url)
    assert download.status_code == 200
    assert hashlib.sha256(download.content).hexdigest() == photo.sha256
    assert download.content == content
    assert download["Content-Type"] == "image/png"
    assert download["Content-Length"] == str(len(content))
    assert download["Content-Disposition"] == (
        f'attachment; filename="receipt-photo-{sample.lab_id}.png"'
    )
    assert download["Cache-Control"] == "private, no-store"
    assert download["X-Content-Type-Options"] == "nosniff"
    head = client.head(url)
    assert head.status_code == 200 and head.content == b""
    assert head["Content-Length"] == str(len(content))
    assert client.post(url).status_code == 405


def test_order_continuation_receives_a_jpeg_photo(client, staff, receipt_data):
    custodian = staff("photo-custodian", "custodian")
    order = create_order(actor=custodian, project=receipt_data["project"], coc_reference="COC-P")
    content = picture(format="JPEG")
    client.force_login(custodian)
    url = reverse("receipt:order-add-sample", args=[order.pk])
    page = client.get(url)
    assert b'enctype="multipart/form-data"' in page.content
    assert b'name="receipt_photo"' in page.content
    response = client.post(
        url,
        {
            **_sample_inputs(_create_payload(receipt_data)),
            "expected_revision": 1,
            "containers-TOTAL_FORMS": "1",
            "containers-INITIAL_FORMS": "0",
            "containers-0-description": "Amber bottle",
            "containers-0-condition": "Cracked",
            "receipt_photo": upload(content, name="seal.jpeg", content_type="image/jpeg"),
        },
    )
    assert response.status_code == 302
    sample = order.samples.get()
    download = client.get(reverse("receipt:sample-receipt-photo", args=[sample.pk]))
    assert download.content == content
    assert download["Content-Type"] == "image/jpeg"
    assert download["Content-Disposition"].endswith(f'receipt-photo-{sample.lab_id}.jpg"')


def test_photo_is_optional(client, staff, receipt_data):
    custodian = staff("photo-custodian", "custodian")
    client.force_login(custodian)
    page = client.get(reverse("receipt:sample-create"))
    assert b'enctype="multipart/form-data"' in page.content
    assert client.post(reverse("receipt:sample-create"), _create_payload(receipt_data)).status_code
    sample = Sample.objects.get()
    assert not ReceiptPhoto.objects.exists()
    assert "receipt_photo" not in AuditEvent.objects.get(action="sample.received").after
    detail = client.get(reverse("receipt:sample-detail", args=[sample.pk])).content.decode()
    assert "None attached" in detail
    url = reverse("receipt:sample-receipt-photo", args=[sample.pk])
    assert url not in detail
    assert client.get(url).status_code == 404


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ([upload(b"%PDF-1.7 synthetic, not an image", name="damage.png")], "JPEG or PNG"),
        ([upload(b"GIF89a" + bytes(32), name="damage.jpg", content_type="image/jpeg")], "JPEG"),
        ([upload(picture()[:-12], name="truncated.png")], "JPEG or PNG"),
        ([upload(b"", name="empty.png")], photos.PHOTO_EMPTY),
        (
            [upload(b"\x89PNG" + bytes(MAX_RECEIPT_PHOTO_BYTES), name="huge.png")],
            photos.PHOTO_TOO_LARGE,
        ),
        ([upload(), upload(picture("navy"), name="second.png")], "one receipt photo"),
    ],
    ids=["pdf-named-png", "gif-named-jpg", "truncated-png", "empty", "oversized", "two-files"],
)
def test_refused_photo_keeps_entries_and_saves_nothing(client, staff, receipt_data, files, message):
    custodian = staff("photo-custodian", "custodian")
    client.force_login(custodian)
    data = _create_payload(receipt_data)
    response = client.post(reverse("receipt:sample-create"), {**data, "receipt_photo": files})
    assert response.status_code == 200
    errors = response.context["form"].errors["receipt_photo"]
    assert any(message in error for error in errors), errors
    assert response.context["form"]["client_sample_id"].value() == data["client_sample_id"]
    assert b"Reselect any files before submitting again." in response.content
    assert not Sample.objects.exists()
    assert not Order.objects.exists()
    assert not CustodyEvent.objects.exists()
    assert not ReceiptPhoto.objects.exists()
    assert not AuditEvent.objects.filter(action__startswith="sample.").exists()


def test_service_checks_the_photo_before_writing(staff, receipt_data):
    custodian = staff("photo-custodian", "custodian")
    order = create_order(actor=custodian, project=receipt_data["project"], coc_reference="COC-S")
    for bad in (upload(b"not an image"), upload(b"\x89PNG" + bytes(MAX_RECEIPT_PHOTO_BYTES))):
        with pytest.raises(ValidationError) as error:
            receive_order_sample(
                actor=custodian,
                order_id=order.pk,
                expected_revision=1,
                containers=[{"description": "Bottle", "condition": "Broken"}],
                receipt_photo=bad,
                **_sample_inputs(receipt_data),
            )
        assert "receipt_photo" in error.value.message_dict
    order.refresh_from_db()
    assert order.revision == 1
    assert not Sample.objects.exists() and not CustodyEvent.objects.exists()


def test_portal_clients_cannot_open_a_staff_receipt_photo(client, staff, receipt_data):
    custodian = staff("photo-custodian", "custodian")
    sample = receive_sample(actor=custodian, receipt_photo=upload(), **receipt_data)
    url = reverse("receipt:sample-receipt-photo", args=[sample.pk])
    owner = receipt_data["project"].client
    other = type(owner).objects.create(name="Other synthetic client")
    for user in (_client_user(owner), _client_user(other, "other-client")):
        client.force_login(user)
        assert client.get(url).status_code == 403
        assert client.head(url).status_code == 403
        portal = client.get(reverse("portal:sample-list"))
        assert portal.status_code == 200
        assert url.encode() not in portal.content
        assert b"receipt photo" not in portal.content.lower()
    client.logout()
    assert client.get(url).status_code == 302


def test_correction_keeps_the_photo_with_the_original_inspection(client, staff, receipt_data):
    custodian = staff("photo-custodian", "custodian")
    content = picture()
    sample = receive_sample(
        actor=custodian,
        receipt_photo=upload(content),
        **{**receipt_data, "seal_condition": "Broken", "cooler_temperature": Decimal("4.125")},
    )
    photo = ReceiptPhoto.objects.get()
    corrections.correct_sample(
        actor=custodian,
        sample_id=sample.pk,
        expected_revision=sample.revision,
        section="observations",
        reason="Seal was intact; the broken seal belonged to another cooler",
        seal_condition="Intact",
    )
    assert ReceiptPhoto.objects.get() == photo
    client.force_login(staff("photo-reviewer", "reviewer"))
    detail = client.get(reverse("receipt:sample-detail", args=[sample.pk])).content.decode()
    assert "Laboratory receipt photo attached" in detail
    assert "Record corrected" in detail
    assert "Broken" in detail and "Intact" in detail
    assert client.get(reverse("receipt:sample-receipt-photo", args=[sample.pk])).content == content
    client.force_login(custodian)
    page = client.get(reverse("receipt:sample-correct", args=[sample.pk, "observations"]))
    assert b"A receipt photo stays with the original inspection" in page.content


def test_database_keeps_receipt_photos_immutable(staff, receipt_data):
    sample = receive_sample(
        actor=staff("photo-custodian", "custodian"), receipt_photo=upload(), **receipt_data
    )
    photo = ReceiptPhoto.objects.get(sample=sample)
    for change in (
        lambda: ReceiptPhoto.objects.filter(pk=photo.pk).update(content=b"x"),
        lambda: ReceiptPhoto.objects.filter(pk=photo.pk).delete(),
    ):
        with pytest.raises(DatabaseError), transaction.atomic():
            change()
    assert ReceiptPhoto.objects.with_content().get().content == photo.content
    migration = import_module("receipt.migrations.0016_receipt_photo")
    with pytest.raises(RuntimeError, match="Keep the receipt photo schema"):
        migration.preserve_photos(apps, SimpleNamespace(connection=connection))
    assert ReceiptPhoto.objects.filter(pk=photo.pk).exists()


def test_failed_audit_rolls_back_the_receipt_and_its_photo(staff, receipt_data, monkeypatch):
    from receipt import services

    def fail(**event):
        raise RuntimeError("audit failed")

    monkeypatch.setattr(services, "record_event", fail)
    with pytest.raises(RuntimeError, match="audit failed"):
        receive_sample(
            actor=staff("photo-custodian", "custodian"), receipt_photo=upload(), **receipt_data
        )
    assert not ReceiptPhoto.objects.exists() and not Sample.objects.exists()


def test_error_summary_asks_to_reselect_only_a_sent_photo(client, staff, receipt_data):
    client.force_login(staff("photo-custodian", "custodian"))
    data = {**_create_payload(receipt_data), "seal_condition": ""}
    without = client.post(reverse("receipt:sample-create"), data)
    assert b"Your entries were kept." in without.content
    assert b"Reselect any files" not in without.content
    sent = client.post(reverse("receipt:sample-create"), {**data, "receipt_photo": upload()})
    assert b"Reselect any files before submitting again." in sent.content
    assert not Sample.objects.exists()


def test_photo_error_shows_with_other_field_errors(client, staff, receipt_data):
    client.force_login(staff("photo-custodian", "custodian"))
    data = {**_create_payload(receipt_data), "seal_condition": ""}
    response = client.post(
        reverse("receipt:sample-create"), {**data, "receipt_photo": upload(b"not an image")}
    )
    errors = response.context["form"].errors
    assert "seal_condition" in errors and "JPEG or PNG" in errors["receipt_photo"][0]


def photo_input(page):
    tag = re.search(r'<input type="file" name="receipt_photo"[^>]*>', page.content.decode())
    assert tag, "no receipt photo input"
    return tag.group(0)


def test_photo_field_refuses_empty_and_oversized_files_before_sending(client, staff, receipt_data):
    """A file over the request body limit never reaches the form, so the page refuses an empty or
    oversized file on the field itself, with the server's limit and messages."""
    custodian = staff("photo-custodian", "custodian")
    order = create_order(actor=custodian, project=receipt_data["project"], coc_reference="COC-L")
    client.force_login(custodian)
    for url in (
        reverse("receipt:sample-create"),
        reverse("receipt:order-add-sample", args=[order.pk]),
    ):
        page = client.get(url)
        tag = photo_input(page)
        assert "data-receipt-photo" in tag
        assert f'data-photo-max-bytes="{MAX_RECEIPT_PHOTO_BYTES}"' in tag
        assert f'data-photo-too-large="{photos.PHOTO_TOO_LARGE}"' in tag
        assert f'data-photo-empty="{photos.PHOTO_EMPTY}"' in tag
        assert b"js/receipt-photo" in page.content
        # The same page in the form dialog loads the check with the fragment.
        fragment = client.get(url, headers={"X-VR-Form": "1"})
        assert "data-receipt-photo" in photo_input(fragment)
        assert b"js/receipt-photo" in fragment.content
    assert photos.PHOTO_TOO_LARGE == "Use a photo that is at most 10 MiB."
    assert MAX_RECEIPT_PHOTO_BYTES < settings.MAX_REQUEST_BODY_BYTES
