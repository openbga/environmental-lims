"""Deliver carrier handover photos and download the original evidence."""

import json
import re
from datetime import datetime, timedelta
from email import policy
from email.parser import BytesParser
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from uuid import UUID

import pytest
from conftest import Lab
from django.urls import reverse
from django.utils import timezone
from helpers import field, pick, sign_in, sign_out
from PIL import Image
from playwright.sync_api import Page, Request, Route, expect
from test_field_dispatch import _register_browser
from test_field_dispatch import accepted_shipment as accepted_shipment

from commercial.dispatch_photos import PHOTO_ADDED_ACTION
from commercial.field_dispatch import dispatch_events
from commercial.models import DispatchPhoto, Submission
from core.models import AuditEvent
from receipt.models import CustodyEvent

pytestmark = pytest.mark.django_db(transaction=True)
ADD_PHOTO = "Add handover photo"
DOWNLOAD_LABEL = re.compile(r"^Download bottle label\b", re.IGNORECASE)
DOWNLOAD_SEAL = re.compile(r"^Download custody seal\b", re.IGNORECASE)


def photo_file(filename, image_format, color, size=(32, 24)):
    image = BytesIO()
    Image.new("RGB", size, color).save(image, format=image_format)
    return {
        "name": filename,
        "mimeType": Image.MIME[image_format],
        "buffer": image.getvalue(),
    }


def read_handover_upload(request: Request):
    """Read the two browser form-data parts, independent of the per-request boundary."""
    mime = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode("ascii")
    message = BytesParser(policy=policy.default).parsebytes(mime + request.post_data_buffer)
    assert message.get_content_type() == "multipart/form-data"
    handover, uploaded = tuple(message.iter_parts())
    assert handover.get_param("name", header="content-disposition") == "handover"
    assert not handover.get_filename()
    assert uploaded.get_param("name", header="content-disposition") == "uploaded"
    assert uploaded.get_filename()
    return json.loads(handover.get_payload(decode=True)), uploaded.get_payload(decode=True)


def capture(request, locator, name):
    if output := request.config.getoption("--screenshots-dir"):
        locator.screenshot(path=Path(output) / f"offline-handover-photo-{name}.png")


@pytest.mark.browser_context_args(service_workers="block")
def test_saved_handover_and_photo_reopen_and_retry_as_one_delivery(
    page: Page, demo: Lab, accepted_shipment, request
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    sample = snapshot.data["samples"][0]
    code = sample["containers"][0]["bottle_codes"][0]
    image = photo_file("synthetic-custody-seal.png", "PNG", "darkgreen")
    digest = sha256(image["buffer"]).hexdigest()
    client_path = reverse("client_commercial:submission-detail", args=[shipment.pk])
    delivery_path = reverse("field:deliver-carrier-dispatch", args=[shipment.pk, snapshot.number])
    tracking = "000-SYNTHETIC-OFFLINE-PHOTO"
    action = "Record carrier dispatch"
    handed_over = timezone.now() - timedelta(minutes=2)
    handed_over = handed_over.replace(microsecond=123000)
    _register_browser(page, demo.password, "Synthetic offline photo tablet")
    page.goto(client_path)
    page.get_by_role("link", name=action, exact=True).click()
    dialog = page.get_by_role("dialog", name=action, exact=True)
    pick(field(dialog, "Bottles handed over"), code)
    field(dialog, "Carrier").fill("Synthetic photo carrier")
    field(dialog, "Tracking number").fill(tracking)
    field(dialog, "Bottle condition").fill("Caps intact and cooler sealed")
    field(dialog, "Observed seal numbers").fill("00043-A")
    context = page.context
    posts = []

    def observe_post(post: Request):
        if post.method == "POST":
            posts.append(post)

    context.on("request", observe_post)
    record = dialog.get_by_role("button", name=action, exact=True)
    field(dialog, "Photo file").set_input_files(image)
    record.click()
    expect(dialog.get_by_text("Choose a photo type.", exact=True)).to_be_visible()
    assert not posts
    capture(request, dialog, "missing-type")
    pick(field(dialog, "Photo type"), "seal")
    record.click()
    expect(
        dialog.get_by_text("Use Save handover on this device to keep the photo", exact=False)
    ).to_be_visible()
    assert not posts
    capture(request, dialog, "form")

    page.clock.set_fixed_time(handed_over)
    context.set_offline(True)
    page.wait_for_function("!navigator.onLine")
    save = dialog.get_by_role("button", name="Save handover on this device", exact=True)
    large_image = photo_file("synthetic-oversized-seal.png", "PNG", "darkgreen", (4096, 4096))
    field(dialog, "Photo file").set_input_files(large_image)
    save.click()
    expect(dialog.get_by_text("Use a photo with at most 16 million pixels.")).to_be_visible()
    assert not posts
    capture(request, dialog, "oversized-image")
    field(dialog, "Photo file").set_input_files(image)
    save.click()
    expect(
        dialog.get_by_text("Handover and photo saved on this device", exact=False)
    ).to_be_visible()
    assert not posts
    assert not dispatch_events(shipment).exists()
    capture(request, dialog, "saved")
    page.close()

    context.set_offline(False)
    reopened = context.new_page()
    reopened.goto(reverse("field:device"))
    panel = reopened.get_by_role("region", name="Saved carrier handovers", exact=True)
    panel.get_by_text("View saved handover", exact=True).click()
    for value in (tracking, code, "Handover photo", "Custody seal", "Saved on this device"):
        expect(panel).to_contain_text(value)
    send = panel.get_by_role("button", name="Send handover", exact=True)
    expect(send).to_be_enabled()
    assert [post for post in posts if post.url.endswith(delivery_path)] == []
    capture(request, panel, "reopened")

    confirmations = []
    deliveries = []

    def handle_delivery(route: Route):
        deliveries.append(read_handover_upload(route.request))
        if len(deliveries) > 2:
            route.continue_()
            return
        response = route.fetch(max_redirects=0)
        confirmations.append((response.status, response.json()))
        if len(deliveries) == 1:
            route.abort()
        else:
            # Even HTTP 200 must acknowledge the photo as well as the handover.
            route.fulfill(response=response, json={"delivery_id": deliveries[0][0]["delivery_id"]})

    reopened.route(f"**{delivery_path}", handle_delivery)
    send.click()
    expect(panel).to_contain_text("Delivery is unconfirmed.")
    expect(panel).to_contain_text("Custody seal")
    capture(request, panel, "unconfirmed")
    ((payload, original),) = deliveries
    assert UUID(payload["delivery_id"]).version == 4
    assert datetime.fromisoformat(payload["handed_over_at"]) == handed_over
    assert payload["bottle_codes"] == [code]
    assert payload["tracking"] == tracking
    assert payload["photo"] == {"kind": "seal", "sha256": digest}
    assert original == image["buffer"]
    dispatch = dispatch_events(shipment).get()
    photo = DispatchPhoto.objects.get(dispatch=dispatch)
    assert (photo.kind, photo.sha256, photo.size) == ("seal", digest, len(original))
    assert photo.device_id == dispatch.after["field_device_id"]
    assert bytes(photo.content) == original
    confirmation = {"delivery_id": payload["delivery_id"], "photo": payload["photo"]}
    assert confirmations == [(200, confirmation)]

    with reopened.expect_response(
        lambda response: response.request.method == "POST" and response.url.endswith(delivery_path)
    ) as incomplete:
        send.click()
    assert incomplete.value.status == 200
    assert incomplete.value.json() == {"delivery_id": payload["delivery_id"]}
    expect(send).to_be_enabled()
    expect(panel).to_contain_text("Delivery is unconfirmed.")
    assert confirmations == [(200, confirmation)] * 2

    with reopened.expect_response(
        lambda response: response.request.method == "POST" and response.url.endswith(delivery_path)
    ) as retry:
        send.click()
    assert retry.value.status == 200
    assert retry.value.json() == confirmation
    assert deliveries == [(payload, original)] * 3
    expect(panel).to_contain_text("Carrier dispatch and photo recorded.")
    expect(send).to_have_count(0)
    capture(request, panel, "confirmed")
    assert dispatch_events(shipment).get() == dispatch
    assert DispatchPhoto.objects.get(dispatch=dispatch) == photo
    assert AuditEvent.objects.get(
        object_type=shipment._meta.label_lower, object_id=shipment.pk, action=PHOTO_ADDED_ACTION
    ).after["photo_id"] == str(photo.pk)

    def check_download(path, role):
        reopened.goto(path)
        history = reopened.get_by_role("region", name="Carrier dispatches", exact=True)
        expect(history.get_by_text("Handover photos (1)", exact=True)).to_be_visible()
        downloads = history.get_by_role("link", name=DOWNLOAD_SEAL)
        expect(downloads).to_have_count(1)
        with reopened.expect_download() as downloaded:
            downloads.click()
        assert Path(downloaded.value.path()).read_bytes() == original
        capture(request, history, f"{role}-history")

    check_download(client_path, "client")
    context.remove_listener("request", observe_post)
    sign_out(reopened, "^demo_client")
    sign_in(reopened, "demo_custodian", demo.password)
    check_download(reverse("commercial:submission-detail", args=[shipment.pk]), "staff")
    receipt = reopened.get_by_role("region", name="Receive samples")
    expect(receipt.get_by_role("row").filter(has_text=sample["client_sample_id"])).to_contain_text(
        "Not received yet"
    )
    shipment.refresh_from_db()
    assert shipment.status == Submission.Status.ACCEPTED
    assert not shipment.order.samples.exists()
    assert not CustodyEvent.objects.filter(sample__order=shipment.order).exists()


def select_label_photo(panel, image):
    panel.get_by_role("link", name=ADD_PHOTO, exact=True).click()
    dialog = panel.page.get_by_role("dialog", name=ADD_PHOTO, exact=True)
    pick(field(dialog, "Photo type"), "label")
    field(dialog, "Photo file").set_input_files(image)
    return dialog


def download_label_photos(page, panel):
    photos = panel.get_by_role("link", name=DOWNLOAD_LABEL)
    expect(photos).to_have_count(2)
    originals = []
    for photo in photos.all():
        with page.expect_download() as downloaded:
            photo.click()
        originals.append(Path(downloaded.value.path()).read_bytes())
    return set(originals)


# Playwright must see the first upload so it can drop the committed response.
@pytest.mark.browser_context_args(service_workers="block")
def test_upload_and_retry_handover_photos_preserves_dispatch_and_original_bytes(
    page: Page, demo: Lab, accepted_shipment
):
    shipment = accepted_shipment
    sample = shipment.snapshots.get().data["samples"][0]
    code = sample["containers"][0]["bottle_codes"][0]
    image = photo_file("bottle-label.png", "PNG", "slategray")
    second_image = photo_file("second-bottle-label.jpg", "JPEG", "darkgreen")
    detail = reverse("client_commercial:submission-detail", args=[shipment.pk])
    _register_browser(page, demo.password, "Synthetic handover photo tablet")
    page.goto(detail)
    panel = page.get_by_role("region", name="Carrier dispatches", exact=True)
    expect(panel.get_by_role("link", name=ADD_PHOTO, exact=True)).to_have_count(0)
    action = "Record carrier dispatch"
    panel.get_by_role("link", name=action, exact=True).click()
    dispatch_dialog = page.get_by_role("dialog", name=action, exact=True)
    pick(field(dispatch_dialog, "Bottles handed over"), code)
    field(dispatch_dialog, "Carrier").fill("Synthetic photo carrier")
    field(dispatch_dialog, "Tracking number").fill("000-HANDOVER-PHOTO")
    field(dispatch_dialog, "Bottle condition").fill("Caps intact")
    dispatch_dialog.get_by_role("button", name=action, exact=True).click()
    expect(page.get_by_text("Carrier dispatch recorded.", exact=True)).to_be_visible()
    original = dispatch_events(shipment).values("id", "after", "occurred_at").get()

    add = panel.get_by_role("link", name=ADD_PHOTO, exact=True)
    path = reverse("field:add-dispatch-photo", args=[shipment.pk, original["id"]])
    expect(add).to_have_attribute("href", path)
    posts = []

    def observe(request: Request):
        if request.method == "POST" and request.url.endswith(path):
            posts.append(request)

    page.on("request", observe)
    dialog = select_label_photo(panel, image)
    expect(dialog.locator("input[name=sha256]")).to_have_value("")
    assert not posts

    confirmations = []

    def lose_confirmation(route: Route):
        try:
            response = route.fetch(max_redirects=0)
            confirmations.append(response.status)
        finally:
            route.abort()

    page.route(f"**{path}", lose_confirmation, times=1)
    submit = dialog.get_by_role("button", name=ADD_PHOTO, exact=True)
    submit.click()
    expect(dialog.get_by_text("The upload could not be confirmed.", exact=False)).to_be_visible()
    expect(submit).to_be_enabled()
    assert len(posts) == 1
    assert confirmations == [204]
    assert sha256(image["buffer"]).hexdigest().encode() in posts[0].post_data_buffer
    expect(field(dialog, "Photo file")).to_have_value(re.compile(r"bottle-label\.png$"))

    submit.click()
    expect(dialog).to_be_hidden()
    duplicate = page.get_by_text("This handover photo was already recorded.", exact=True)
    expect(duplicate).to_be_visible()
    assert len(posts) == 2
    expect(panel.get_by_text("Handover photos (1)", exact=True)).to_be_visible()
    expect(panel.get_by_role("link", name=DOWNLOAD_LABEL)).to_have_count(1)

    dialog = select_label_photo(panel, second_image)
    assert len(posts) == 2
    dialog.get_by_role("button", name=ADD_PHOTO, exact=True).click()
    expect(dialog).to_be_hidden()
    expect(page.get_by_text("Handover photo recorded.", exact=True)).to_be_visible()
    assert len(posts) == 3
    expect(panel.get_by_text("Handover photos (2)", exact=True)).to_be_visible()
    originals = {image["buffer"], second_image["buffer"]}
    assert download_label_photos(page, panel) == originals

    sign_out(page, "^demo_client")
    sign_in(page, "demo_custodian", demo.password)
    page.goto(reverse("commercial:submission-detail", args=[shipment.pk]))
    expect(panel.get_by_role("link", name=ADD_PHOTO, exact=True)).to_have_count(0)
    expect(panel.get_by_text("Handover photos (2)", exact=True)).to_be_visible()
    assert download_label_photos(page, panel) == originals
    receipt = page.get_by_role("region", name="Receive samples")
    expect(receipt.get_by_role("row").filter(has_text=sample["client_sample_id"])).to_contain_text(
        "Not received yet"
    )
    assert dispatch_events(shipment).values("id", "after", "occurred_at").get() == original
    shipment.refresh_from_db()
    assert shipment.status == Submission.Status.ACCEPTED
    assert not shipment.order.samples.exists()
    assert not CustodyEvent.objects.filter(sample__order=shipment.order).exists()
