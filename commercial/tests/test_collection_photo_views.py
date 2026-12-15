"""Attaching, showing and downloading field collection photos (#240)."""

import hashlib
from datetime import timedelta
from uuid import uuid4

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from commercial import collection_photos, field_devices, submissions
from commercial.models import CollectionPhoto, Submission

from .conftest import make_user
from .test_dispatch_photos import picture
from .test_field_device_views import _register_browser
from .test_field_new_collection_send import entry, send
from .test_field_new_collection_send import register as register_with_scope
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
def recorded(client, lab):
    submission = draft(lab)
    sample = add_sample(
        lab, submission, collected_at=None, planned_collection_on=timezone.localdate()
    )
    device = _register_browser(client, lab["a"]["user"])
    client.field_device = device
    return submission, collect(submission, sample, lab["a"]["user"], device)


def entry_url(submission, event):
    return reverse("field:add-collection-photo", args=[submission.pk, event.pk])


def download_url(namespace, submission, event, photo):
    return reverse(
        f"{namespace}:collection-photo-download", args=[submission.pk, event.pk, photo.pk]
    )


def photo_fields(content, kind="sampling_point", **changes):
    return {
        "kind": kind,
        "uploaded": SimpleUploadedFile("client-provided.svg", content, content_type="text/html"),
        "sha256": hashlib.sha256(content).hexdigest(),
        **changes,
    }


def test_sampler_attaches_and_sees_the_photo_on_the_draft_shipment(client, recorded):
    submission, event = recorded
    url = entry_url(submission, event)
    detail = reverse("client_commercial:submission-detail", args=[submission.pk])
    page = client.get(detail)
    assert b"Field collections" in page.content and b"Collection photos (0)" in page.content
    assert url.encode() in page.content and b"dispatch-photos.js" in page.content

    form = client.get(url)
    assert form.status_code == 200 and "no-store" in form["Cache-Control"]
    assert b'id="collection-photo-form"' in form.content
    assert b"Photo shows" in form.content and b"Sampling point" in form.content
    assert b"0 of 6 collection photos confirmed." in form.content
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.cookies = client.cookies.copy()
    assert csrf_client.post(url, photo_fields(picture())).status_code == 403

    refused = client.post(url, photo_fields(b"plain bytes", kind="label"))
    assert "still JPEG or PNG" in refused.context["form"].errors["uploaded"][0]
    assert refused.context["form"]["kind"].value() == "label"
    two_files = photo_fields(picture())
    two_files["extra"] = SimpleUploadedFile("second.png", picture("red"))
    assert "one photo file" in client.post(url, two_files).context["form"].errors["uploaded"][0]
    assert not CollectionPhoto.objects.exists()

    content = picture(format="JPEG")
    assert client.post(url, photo_fields(content))["Location"] == detail
    page = client.get(detail)
    assert b"Collection photo recorded." in page.content
    photo = CollectionPhoto.objects.get()
    assert (
        b"Collection photos (1)" in page.content
        and b"Download sampling point photo" in page.content
    )
    assert b"reached the laboratory" in page.content
    assert download_url("client_commercial", submission, event, photo).encode() in page.content
    retry = client.post(url, photo_fields(content), follow=True)
    assert b"This collection photo was already recorded." in retry.content
    assert CollectionPhoto.objects.count() == 1
    assert b"1 of 6 collection photos confirmed." in client.get(url).content


def test_a_full_collection_refuses_a_seventh_photo_and_keeps_six(client, recorded):
    submission, event = recorded
    url = entry_url(submission, event)
    for number in range(6):
        assert client.post(url, photo_fields(picture((number, 0, 0)))).status_code == 302
    with CaptureQueriesContext(connection) as queries:
        form = client.get(url)
    photo_queries = [q["sql"] for q in queries if '"commercial_collectionphoto"' in q["sql"]]
    assert len(photo_queries) == 1 and '"content"' not in photo_queries[0]
    assert b"6 of 6 collection photos confirmed." in form.content
    refused = client.post(url, photo_fields(picture("navy")))
    assert (
        "Attach at most 6 photos per collection." in refused.context["form"].non_field_errors()[0]
    )
    assert CollectionPhoto.objects.filter(collection=event).count() == 6


def test_other_browsers_accounts_and_clients_cannot_attach(client, lab, recorded):
    submission, event = recorded
    url = entry_url(submission, event)
    detail = reverse("client_commercial:submission-detail", args=[submission.pk])
    device_page = reverse("field:device")
    content = picture()

    other = Client()
    _register_browser(other, lab["a"]["user"])
    assert other.get(url)["Location"] == device_page
    assert other.post(url, photo_fields(content))["Location"] == device_page
    colleague = make_user("collection-colleague", client=submission.client)
    _register_browser(other, colleague)
    assert url.encode() not in other.get(detail).content
    assert other.get(url).status_code == other.post(url, photo_fields(content)).status_code == 403
    _register_browser(other, lab["b"]["user"])
    assert other.get(url).status_code == other.post(url, photo_fields(content)).status_code == 404
    other.force_login(lab["custodian"])
    assert other.get(url).status_code == 403

    field_devices.revoke_device(actor=lab["admin"], pk=client.field_device.pk, reason="Retired")
    assert client.post(url, photo_fields(content))["Location"] == device_page
    assert not CollectionPhoto.objects.exists()


def test_laboratory_sees_the_photo_in_history_and_on_the_receive_page(client, lab, recorded):
    submission, event = recorded
    content = picture(format="JPEG")
    client.post(entry_url(submission, event), photo_fields(content))
    photo = CollectionPhoto.objects.get()
    staff = download_url("commercial", submission, event, photo)
    portal = download_url("client_commercial", submission, event, photo)

    reader = Client()
    reader.force_login(lab["custodian"])
    assert reader.get(staff).status_code == 404  # Staff do not see a draft.

    submit(lab, submission)
    sheet = reverse("client_commercial:submission-custody-sheet", args=[submission.pk, 1])
    before = client.get(sheet).content
    detail = reader.get(reverse("commercial:submission-detail", args=[submission.pk]))
    assert b"Sampler\xe2\x80\x99s collection photos (1)" in detail.content
    assert b"Collection photo added" in detail.content
    assert staff.encode() in detail.content
    for method in (reader.get, reader.head):
        result = method(staff)
        assert result["Content-Type"] == "image/jpeg"
        assert result["Content-Disposition"] == f'attachment; filename="collection-{photo.pk}.jpg"'
        assert result["Content-Length"] == str(len(content))
        assert result["Cache-Control"] == "private, no-store"
        assert result["X-Content-Type-Options"] == "nosniff"
    assert hashlib.sha256(reader.get(staff).content).hexdigest() == photo.sha256

    # Attaching another photo leaves the submitted version's stored custody sheet unchanged.
    client.post(entry_url(submission, event), photo_fields(picture("teal"), kind="label"))
    assert client.get(sheet).content == before

    submissions.accept_submission(actor=lab["pm"], submission_id=submission.pk, snapshot_number=1)
    receive = reverse(
        "commercial:submission-receive", args=[submission.pk, submission.samples.get().pk]
    )
    page = reader.get(receive)
    assert b"Sampler\xe2\x80\x99s field data" in page.content
    assert b"Sampler\xe2\x80\x99s collection photos (2)" in page.content
    assert staff.encode() in page.content and b"Download bottle label photo" in page.content

    for user, url, status in (
        (lab["analyst"], staff, 403),
        (lab["a"]["user"], staff, 403),
        (lab["b"]["user"], portal, 404),
        (make_user("photo-reader", client=submission.client), portal, 200),
    ):
        reader.force_login(user)
        assert reader.get(url).status_code == status
    reader.logout()
    assert reader.get(portal).status_code == reader.get(staff).status_code == 302


@pytest.mark.parametrize("edit", ["clear", "location", "id", "time"])
def test_changed_draft_keeps_original_photos_in_history_only(client, lab, recorded, edit):
    submission, event = recorded
    client.post(entry_url(submission, event), photo_fields(picture()))
    staff = download_url("commercial", submission, event, CollectionPhoto.objects.get())
    sample = submission.samples.get()
    changes = {
        "clear": {"collected_at": None, "planned_collection_on": timezone.localdate()},
        "location": {"collection_location": "Synthetic south port"},
        "id": {"client_sample_id": "OF002-0002"},
        "time": {"collected_at": sample.collected_at - timedelta(minutes=5)},
    }[edit]
    add_sample(
        lab,
        submission,
        sample_id=sample.pk,
        **{
            "client_sample_id": sample.client_sample_id,
            "collection_location": sample.collection_location,
            "collector_name": sample.collector_name,
            "collected_at": sample.collected_at,
            **changes,
        },
    )
    submit(lab, submission)
    submissions.accept_submission(actor=lab["pm"], submission_id=submission.pk, snapshot_number=1)
    client.force_login(lab["custodian"])
    detail = client.get(reverse("commercial:submission-detail", args=[submission.pk]))
    assert staff.encode() in detail.content
    assert client.get(staff).status_code == 200
    page = client.get(reverse("commercial:submission-receive", args=[submission.pk, sample.pk]))
    assert page.status_code == 200
    assert staff.encode() not in page.content


def test_a_sent_new_collection_takes_photos_like_a_planned_one(lab):
    sampler = Client()
    _, scope = register_with_scope(sampler, lab["a"]["user"])
    sent = send(sampler, scope, entry(lab["a"]["project"], [lab["tests"]["lead"]]))
    assert sent.status_code == 200, sent.content
    submission = Submission.objects.get(number=sent.json()["submission"])
    event = collection_photos.collection_events(submission).get()
    content = picture()
    assert sampler.post(entry_url(submission, event), photo_fields(content)).status_code == 302

    page = sampler.get(reverse("client_commercial:submission-detail", args=[submission.pk]))
    assert b"Collection photos (1)" in page.content
    photo = CollectionPhoto.objects.get(collection=event)
    assert sampler.get(download_url("client_commercial", submission, event, photo)).content == (
        content
    )
    sampler.force_login(lab["custodian"])
    detail = sampler.get(reverse("commercial:submission-detail", args=[submission.pk]))
    assert b"Sampler\xe2\x80\x99s collection photos (1)" in detail.content
