import hashlib

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from commercial import dispatch_photos, field_devices
from commercial.models import DispatchPhoto
from core.models import AuditEvent

from .conftest import make_user
from .test_direct_handover import accept, handover
from .test_direct_handover import receive as receive_direct
from .test_dispatch_photos import picture
from .test_field_device_views import _register_browser
from .test_field_dispatch import dispatch, receive
from .test_submissions import accepted, add_sample, draft

pytestmark = pytest.mark.django_db


@pytest.fixture
def handovers(client, lab):
    shipment = accepted(lab)
    sampler = lab["a"]["user"]
    device = _register_browser(client, sampler)
    codes = shipment.snapshots.get().data["samples"][0]["containers"][0]["bottle_codes"]
    first = dispatch(shipment, sampler, device, bottle_codes=codes[:1])
    second = dispatch(shipment, sampler, device, bottle_codes=codes[1:], tracking="000ab-13")
    return shipment, device, first, second


def entry_url(shipment, event):
    return reverse("field:add-dispatch-photo", args=[shipment.pk, event.pk])


def download_url(namespace, shipment, event, photo):
    return reverse(f"{namespace}:dispatch-photo-download", args=[shipment.pk, event.pk, photo.pk])


def photo_fields(content, kind="label", **changes):
    return {
        "kind": kind,
        "uploaded": SimpleUploadedFile("client-provided.svg", content, content_type="text/html"),
        "sha256": hashlib.sha256(content).hexdigest(),
        **changes,
    }


def test_form_validates_and_confirms_retries_even_after_receipt(client, lab, handovers):
    shipment, _, event, _ = handovers
    url = entry_url(shipment, event)
    detail = reverse("client_commercial:submission-detail", args=[shipment.pk])
    receive(lab, shipment, shipment.samples.get().pk)
    assert url.encode() in client.get(detail).content

    form_page = client.get(url)
    assert form_page.status_code == 200 and "no-store" in form_page["Cache-Control"]
    assert b'enctype="multipart/form-data"' in form_page.content
    assert b"Photo type" in form_page.content and b"Photo file" in form_page.content
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.cookies = client.cookies.copy()
    assert csrf_client.post(url, photo_fields(picture())).status_code == 403

    malformed = client.post(url, photo_fields(b"plain bytes", kind="cooler"))
    assert "still JPEG or PNG" in malformed.context["form"].errors["uploaded"][0]
    assert malformed.context["form"]["kind"].value() == "cooler"
    missing_hash = client.post(url, photo_fields(picture(), sha256=""))
    assert "did not prepare" in missing_hash.context["form"].errors["sha256"][0]
    assert not DispatchPhoto.objects.exists()

    content = picture(format="JPEG")
    first = client.post(
        url, photo_fields(content), headers={"X-VR-Form": "1", "HX-Request": "true"}
    )
    assert first.status_code == 204 and first["HX-Redirect"] == detail
    assert b"Handover photo recorded." in client.get(detail).content
    retry = client.post(url, photo_fields(content), follow=True)
    assert b"This handover photo was already recorded." in retry.content
    assert DispatchPhoto.objects.filter(dispatch=event).count() == 1


@pytest.mark.parametrize("record_handover", [dispatch, handover], ids=["carrier", "direct"])
def test_upload_requires_the_original_account_and_browser(client, lab, record_handover):
    shipment = accepted(lab)
    sampler = lab["a"]["user"]
    device = _register_browser(client, sampler)
    event = record_handover(shipment, sampler, device)
    url = entry_url(shipment, event)
    detail = reverse("client_commercial:submission-detail", args=[shipment.pk])
    device_page = reverse("field:device")
    content = picture()

    second_browser = Client()
    _register_browser(second_browser, lab["a"]["user"])
    assert second_browser.get(url)["Location"] == device_page
    assert second_browser.post(url, photo_fields(content))["Location"] == device_page
    colleague = make_user("photo-colleague", client=shipment.client)
    _register_browser(second_browser, colleague)
    assert url.encode() not in second_browser.get(detail).content
    assert second_browser.get(url).status_code == 403
    assert second_browser.post(url, photo_fields(content)).status_code == 403

    _register_browser(second_browser, lab["b"]["user"])
    assert second_browser.get(url).status_code == 404
    assert second_browser.post(url, photo_fields(content)).status_code == 404
    second_browser.force_login(lab["custodian"])
    assert second_browser.get(url).status_code == 403

    non_dispatch = (
        AuditEvent.objects.filter(object_id=str(shipment.pk)).exclude(pk=event.pk).first()
    )
    assert client.get(entry_url(shipment, non_dispatch)).status_code == 404
    field_devices.revoke_device(actor=lab["admin"], pk=device.pk, reason="Retired")
    assert client.post(url, photo_fields(content))["Location"] == device_page
    assert not DispatchPhoto.objects.exists()


def test_full_handover_form_shows_photo_count_and_confirms_previous_upload(client, handovers):
    shipment, _, event, _ = handovers
    url = entry_url(shipment, event)
    limit = dispatch_photos.MAX_PHOTOS_PER_DISPATCH
    for number in range(limit):
        assert client.post(url, photo_fields(picture((number, 0, 0)))).status_code == 302

    with CaptureQueriesContext(connection) as queries:
        form = client.get(url)
    photo_queries = [q["sql"] for q in queries if '"commercial_dispatchphoto"' in q["sql"]]
    assert len(photo_queries) == 1 and '"content"' not in photo_queries[0]
    assert f"{limit} of {limit} handover photos confirmed.".encode() in form.content
    assert b"submit the same file with the same photo type" in form.content

    fresh = client.post(url, photo_fields(picture("navy")))
    errors = fresh.context["form"].non_field_errors()
    assert f"Attach at most {limit} photos per handover." in errors
    retry = client.post(url, photo_fields(picture((0, 0, 0))), follow=True)
    assert b"This handover photo was already recorded." in retry.content
    assert DispatchPhoto.objects.filter(dispatch=event).count() == limit


def test_histories_use_one_metadata_only_query_and_downloads_recheck_scope(client, lab, handovers):
    shipment, _, first, second = handovers
    content = picture()
    client.post(entry_url(shipment, first), photo_fields(content))
    client.post(entry_url(shipment, second), photo_fields(picture("red"), kind="cooler"))
    photo = DispatchPhoto.objects.get(dispatch=first)
    portal = download_url("client_commercial", shipment, first, photo)
    staff = download_url("commercial", shipment, first, photo)

    for name, user, download in (
        ("client_commercial", lab["a"]["user"], portal),
        ("commercial", lab["custodian"], staff),
    ):
        client.force_login(user)
        with CaptureQueriesContext(connection) as queries:
            page = client.get(reverse(f"{name}:submission-detail", args=[shipment.pk]))
        photo_queries = [q["sql"] for q in queries if '"commercial_dispatchphoto"' in q["sql"]]
        assert len(photo_queries) == 1 and '"content"' not in photo_queries[0]
        assert page.content.count(b"Handover photos (1)") == 2
        assert b"Download bottle label" in page.content and b"Download cooler" in page.content
        assert download.encode() in page.content
        for method in [client.get, client.head]:
            result = method(download)
            assert result["Content-Type"] == "image/png"
            assert (
                result["Content-Disposition"] == f'attachment; filename="handover-{photo.pk}.png"'
            )
            assert result["Content-Length"] == str(len(content))
            assert result["Cache-Control"] == "private, no-store"
            assert result["X-Content-Type-Options"] == "nosniff"
            assert result.content == (content if method == client.get else b"")
        assert client.get(download_url(name, shipment, second, photo)).status_code == 404

    colleague = make_user("photo-reader", client=shipment.client)
    client.force_login(colleague)
    assert client.get(portal).content == content
    assert client.get(staff).status_code == 403
    client.force_login(lab["b"]["user"])
    assert client.get(portal).status_code == 404
    client.force_login(lab["analyst"])
    assert client.get(staff).status_code == 403
    client.logout()
    assert client.get(portal).status_code == client.get(staff).status_code == 302


def test_direct_and_carrier_photos_keep_their_own_handover_and_download_scope(client, lab):
    submission = draft(lab)
    sample = add_sample(lab, submission)
    carrier_sample = add_sample(lab, submission, client_sample_id="OF001-0002")
    submission = accept(lab, submission)
    sampler = lab["a"]["user"]
    device = _register_browser(client, sampler)
    sender = handover(submission, sampler, device, sample_id=sample.pk)
    snapshot = submission.snapshots.get()
    carrier_row = next(row for row in snapshot.data["samples"] if row["id"] == carrier_sample.pk)
    carrier = dispatch(
        submission, sampler, device, bottle_codes=carrier_row["containers"][0]["bottle_codes"]
    )
    other_submission = accepted(lab)
    receive_direct(lab, submission, sender)

    content = picture()
    for event in (sender, carrier):
        assert client.post(entry_url(submission, event), photo_fields(content)).status_code == 302
    direct_photo = DispatchPhoto.objects.get(dispatch=sender)
    carrier_photo = DispatchPhoto.objects.get(dispatch=carrier)
    assert direct_photo.sha256 == carrier_photo.sha256
    assert (
        client.post(entry_url(other_submission, sender), photo_fields(content)).status_code == 404
    )
    field_devices.revoke_device(actor=lab["admin"], pk=device.pk, reason="Retired")

    colleague = make_user("direct-photo-reader", client=submission.client)
    for namespace, reader in (("client_commercial", colleague), ("commercial", lab["custodian"])):
        client.force_login(reader)
        url = download_url(namespace, submission, sender, direct_photo)
        assert client.get(url).content == content
        head = client.head(url)
        assert head.status_code == 200 and head.content == b""
        assert head["Content-Length"] == str(direct_photo.size)
        assert (
            client.get(download_url(namespace, submission, sender, carrier_photo)).status_code
            == 404
        )
        assert (
            client.get(download_url(namespace, submission, carrier, direct_photo)).status_code
            == 404
        )
        assert (
            client.get(download_url(namespace, other_submission, sender, direct_photo)).status_code
            == 404
        )

    client.force_login(lab["b"]["user"])
    assert (
        client.get(download_url("client_commercial", submission, sender, direct_photo)).status_code
        == 404
    )
    client.force_login(lab["analyst"])
    assert (
        client.get(download_url("commercial", submission, sender, direct_photo)).status_code == 403
    )
