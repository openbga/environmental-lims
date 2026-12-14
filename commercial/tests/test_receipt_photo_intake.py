"""The laboratory receipt photo on portal intake, kept apart from handover photos."""

import hashlib
import io

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from PIL import Image

from commercial import direct_handover
from core.models import AuditEvent
from receipt.models import CustodyEvent, ReceiptPhoto, Sample

from .conftest import make_user
from .test_direct_handover import handover, receive
from .test_dispatch_photos import upload as upload_handover_photo
from .test_field_shipment_submission import register
from .test_receipt_bottle_code_views import _receive_data, _receive_url
from .test_submissions import accepted

pytestmark = pytest.mark.django_db


def picture(color="darkorange"):
    buffer = io.BytesIO()
    Image.new("RGB", (10, 7), color).save(buffer, format="PNG")
    return buffer.getvalue()


def photo_file(content):
    return SimpleUploadedFile("receipt.png", content, "image/png")


def test_expected_sample_receipt_attaches_a_staff_only_photo(client, lab):
    shipment = accepted(lab)
    expected = shipment.samples.get()
    url = _receive_url(shipment, expected)
    client.force_login(lab["custodian"])
    page = client.get(url)
    assert b'enctype="multipart/form-data"' in page.content
    assert b'name="receipt_photo"' in page.content

    rows = [{"description": "Bottle", "condition": "Broken in transit"}]
    data = {
        **_receive_data(lab, shipment, expected, rows),
        "discrepancy": "One bottle arrived broken",
        "disposition": Sample.Disposition.QUALIFY,
        "disposition_note": "Client informed",
        "declaration_change_reason": "Checked against the signed sheet.",
    }
    refused = client.post(url, {**data, "receipt_photo": photo_file(b"MZ synthetic binary")})
    assert refused.status_code == 200
    assert "JPEG or PNG" in refused.context["form"].errors["receipt_photo"][0]
    assert refused.context["form"]["discrepancy"].value() == "One bottle arrived broken"
    assert not Sample.objects.exists() and not CustodyEvent.objects.exists()
    expected.refresh_from_db()
    assert expected.sample_id is None
    assert not AuditEvent.objects.filter(action=direct_handover.RECEIPT_ACTION).exists()

    content = picture()
    response = client.post(url, {**data, "receipt_photo": photo_file(content)})
    assert response.status_code == 302, response.context["form"].errors
    sample = Sample.objects.get()
    photo = ReceiptPhoto.objects.with_content().get(sample=sample)
    assert bytes(photo.content) == content and photo.attached_by == lab["custodian"]
    download_url = reverse("receipt:sample-receipt-photo", args=[sample.pk])
    download = client.get(download_url)
    assert hashlib.sha256(download.content).hexdigest() == hashlib.sha256(content).hexdigest()

    # The owning client and another client are refused; the portal submission shows no staff photo.
    for user in (lab["a"]["user"], lab["b"]["user"]):
        client.force_login(user)
        assert client.get(download_url).status_code == 403
    client.force_login(lab["a"]["user"])
    portal = client.get(reverse("client_commercial:submission-detail", args=[shipment.pk]))
    assert portal.status_code == 200
    assert download_url.encode() not in portal.content
    assert b"receipt photo" not in portal.content.lower()


def test_direct_handover_shows_the_samplers_and_the_laboratorys_photos_apart(client, lab):
    shipment = accepted(lab)
    sampler = make_user("photo_sampler", client=lab["a"]["client"])
    sampler.first_name, sampler.last_name = "Sam", "Sampler"
    sampler.save()
    device = register(sampler)
    sender = handover(shipment, sampler, device)
    handover_photo, _ = upload_handover_photo((shipment, sampler, device, sender), kind="seal")
    custodian = lab["custodian"]
    custodian.first_name, custodian.last_name = "Casey", "Custodian"
    custodian.save()
    sample = receive(lab, shipment, sender, receipt_photo=photo_file(picture()))

    handover_url = reverse(
        "commercial:dispatch-photo-download", args=[shipment.pk, sender.pk, handover_photo.pk]
    )
    receipt_url = reverse("receipt:sample-receipt-photo", args=[sample.pk])
    client.force_login(custodian)
    history = client.get(reverse("receipt:sample-detail", args=[sample.pk])).content.decode()
    history = history.split('id="history-heading"', 1)[1]
    assert "Laboratory receipt photo attached" in history
    assert "Attached at receipt by Casey Custodian" in history
    assert "Sampler’s direct handover photo: custody seal" in history
    assert "Taken by the sampler Sam Sampler at the direct handover" in history
    assert "Uploaded by the client account Sam Sampler" in history
    assert receipt_url in history and handover_url in history
    assert client.get(handover_url).status_code == 200

    # Staff without intake roles see both entries but only download the laboratory's photo.
    client.force_login(lab["analyst"])
    history = client.get(reverse("receipt:sample-detail", args=[sample.pk])).content.decode()
    assert "Sampler’s direct handover photo: custody seal" in history
    assert receipt_url in history and handover_url not in history
