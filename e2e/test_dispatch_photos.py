"""Add connected photo evidence from the recorded handover and download the originals."""

import re
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import pytest
from conftest import Lab
from django.urls import reverse
from helpers import field, pick, sign_in, sign_out
from PIL import Image
from playwright.sync_api import Page, Request, Route, expect
from test_field_dispatch import _register_browser
from test_field_dispatch import accepted_shipment as accepted_shipment

from commercial.field_dispatch import dispatch_events
from commercial.models import Submission
from receipt.models import CustodyEvent

pytestmark = pytest.mark.django_db(transaction=True)
ADD_PHOTO = "Add handover photo"
DOWNLOAD_LABEL = re.compile(r"^Download bottle label\b", re.IGNORECASE)


def photo_file(filename, image_format, color):
    image = BytesIO()
    Image.new("RGB", (32, 24), color).save(image, format=image_format)
    return {
        "name": filename,
        "mimeType": Image.MIME[image_format],
        "buffer": image.getvalue(),
    }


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
