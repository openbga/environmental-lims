"""Attach a photo of damage at laboratory receipt; staff download the original, clients cannot."""

import hashlib
import os
import re
from pathlib import Path

import pytest
from conftest import NARROW, Lab
from django.urls import reverse
from helpers import choose, choose_test, field, make_user, pick, sign_in
from playwright.sync_api import Page, expect
from test_commercial_intake import inspect_shipment
from test_dispatch_photos import photo_file
from test_field_dispatch import accepted_shipment as accepted_shipment
from test_receipt import container, fill_receipt

from receipt.models import Client, ReceiptPhoto, Sample
from receipt.photos import PHOTO_EMPTY, PHOTO_TOO_LARGE

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.only_browser("chromium")]

PHOTO = "Laboratory receipt photo"
EVIDENCE = os.environ.get("RECEIPT_PHOTO_EVIDENCE_DIR")
# Larger than the 12 MiB request body limit: without the field check it never reaches the form.
LARGE_PHOTO = {
    "name": "large-damage.jpg",
    "mimeType": "image/jpeg",
    "buffer": b"\xff\xd8\xff" + bytes(15 * 1024 * 1024),
}


def shot(page, name):
    """Optional review screenshots (RECEIPT_PHOTO_EVIDENCE_DIR), light and dark, as rendered."""
    if not EVIDENCE:
        return
    target = Path(EVIDENCE)
    target.mkdir(parents=True, exist_ok=True)
    for scheme in ("light", "dark"):
        page.evaluate(
            "theme => document.documentElement.setAttribute('data-bs-theme', theme)", scheme
        )
        page.screenshot(path=target / f"{name}-{scheme}.png", full_page=True)
    page.evaluate("document.documentElement.setAttribute('data-bs-theme', 'light')")


def refuse_on_the_field(scope, upload, message, kept_label, kept_value):
    """A refused photo shows the server's message on its field, the form is not sent, every other
    entry stays, and Remove file clears the refusal."""
    page = scope if isinstance(scope, Page) else scope.page
    photo = field(scope, PHOTO)
    photo.set_input_files(upload)
    error = scope.get_by_role("alert").filter(has_text=message)
    expect(error).to_be_visible()
    expect(photo).to_have_attribute("aria-invalid", "true")
    expect(photo).to_have_attribute("aria-describedby", re.compile(r"_photo_error"))
    url = page.url
    scope.get_by_role("button", name="Receive sample", exact=True).click()
    expect(error).to_be_visible()
    expect(photo).to_be_focused()
    expect(field(scope, kept_label)).to_have_value(kept_value)
    expect(page.get_by_text("The request could not be completed")).to_have_count(0)
    assert page.url == url
    return error


def remove_refused_file(scope, error):
    scope.get_by_role("button", name="Remove file", exact=True).click()
    expect(error).to_have_count(0)
    expect(field(scope, PHOTO)).not_to_have_attribute("aria-invalid", "true")
    expect(field(scope, PHOTO)).to_be_focused()
    expect(scope.locator("[data-vr-file-name]")).to_have_text("No file chosen")


def check_history_and_download(page, sample, original, custodian_name):
    page.goto(reverse("receipt:sample-detail", args=[sample.pk]))
    history = page.get_by_role("region", name="History")
    entry = history.get_by_role("listitem").filter(has_text="Laboratory receipt photo attached")
    expect(entry).to_have_count(1)
    expect(entry).to_contain_text(f"Attached at receipt by {custodian_name}")
    photo = ReceiptPhoto.objects.get(sample=sample)
    expect(entry).to_contain_text(photo.sha256)
    link = entry.get_by_role(
        "link",
        name=f"Download original photo (laboratory receipt photo of {sample.lab_id})",
        exact=True,
    )
    with page.expect_download() as download:
        link.click()
    saved = Path(download.value.path()).read_bytes()
    assert saved == original
    assert hashlib.sha256(saved).hexdigest() == photo.sha256
    assert download.value.suggested_filename.startswith(f"receipt-photo-{sample.lab_id}.")
    return history


def test_receipt_photos_stay_staff_evidence_through_a_correction(
    page: Page, new_context, demo: Lab, accepted_shipment
):
    shipment = accepted_shipment
    declared = shipment.snapshots.get().data["samples"][0]
    sign_in(page, "demo_custodian", demo.password)

    # ---- an expected sample from an accepted portal submission, with one broken bottle
    page.goto(reverse("commercial:submission-detail", args=[shipment.pk]))
    page.get_by_role("link", name=f"Receive {declared['client_sample_id']}", exact=True).click()
    receipt = page.get_by_role("dialog", name="Receive sample", exact=True)
    expect(field(receipt, PHOTO)).to_be_attached()
    inspect_shipment(receipt)
    choose(field(container(receipt, 2), "Condition at receipt"), "Broken or cracked")
    field(receipt, "Discrepancy").fill("One bottle arrived broken in the cooler.")
    pick(field(receipt, "Disposition"), label="Qualify")
    field(receipt, "Disposition note").fill("Client informed; analyse the intact bottle.")
    if EVIDENCE:
        receipt.locator(".vr-file-field").scroll_into_view_if_needed()
        page.screenshot(path=Path(EVIDENCE) / "intake-receive-dialog-light.png")

    # A file over the request body limit is refused on the field before anything is sent.
    error = refuse_on_the_field(
        receipt,
        LARGE_PHOTO,
        PHOTO_TOO_LARGE,
        "Discrepancy",
        "One bottle arrived broken in the cooler.",
    )
    expect(field(receipt, "Cooler temperature")).to_have_value("3.900")
    assert not shipment.order.samples.exists()
    remove_refused_file(receipt, error)

    # A renamed non-image is refused inline; the entries stay and nothing is received.
    field(receipt, PHOTO).set_input_files(
        {"name": "broken-bottle.png", "mimeType": "image/png", "buffer": b"%PDF-1.7 synthetic"}
    )
    receipt.get_by_role("button", name="Receive sample", exact=True).click()
    expect(receipt.get_by_text("Upload a readable, still JPEG or PNG photo.")).to_be_visible()
    expect(field(receipt, "Discrepancy")).to_have_value("One bottle arrived broken in the cooler.")
    expect(field(receipt, "Cooler temperature")).to_have_value("3.900")
    expect(receipt.get_by_text("Reselect any files before submitting again.")).to_be_visible()
    assert not shipment.order.samples.exists()

    intake_image = photo_file("synthetic-broken-bottle.png", "PNG", "firebrick")
    field(receipt, PHOTO).set_input_files(intake_image)
    receipt.get_by_role("button", name="Receive sample", exact=True).click()
    expect(receipt).to_be_hidden()
    intake_sample = shipment.order.samples.get()
    expect(page.get_by_role("link", name=f"Received as {intake_sample.lab_id}")).to_be_visible()

    # ---- a sample from a paper chain of custody, with a JPEG of a damaged seal
    page.goto(reverse("receipt:order-create"))
    pick(field(page, "Project"), label="Example Utilities / Test Creek Outfall 001")
    field(page, "Chain of custody reference").fill("E2E-COC-PHOTO")
    page.get_by_role("button", name="Create chain of custody").click()
    page.get_by_role("link", name="Receive first sample").click()
    fill_receipt(
        page, client_id="E2E-PHOTO-1", location="Synthetic creek, north bank", temperature="4.4"
    )
    pick(field(page, "Matrix"), label="Water")
    field(page, "Collector name").fill("Synthetic Collector")
    field(page, "Relinquished by").fill("Example Courier")
    choose(field(page, "Custody seal"), "Broken or damaged")
    choose_test(page, "Lead")
    choose(field(container(page, 1), "Container type"), "500 mL HDPE bottle")
    choose(field(container(page, 1), "Condition at receipt"), "Intact")
    field(page, "Discrepancy").fill("Custody seal torn on arrival.")
    pick(field(page, "Disposition"), label="Qualify")
    field(page, "Disposition note").fill("Client informed of the torn seal.")
    refuse_on_the_field(
        page, LARGE_PHOTO, PHOTO_TOO_LARGE, "Discrepancy", "Custody seal torn on arrival."
    )
    assert not Sample.objects.filter(order__coc_reference="E2E-COC-PHOTO").exists()
    # Choosing an acceptable file clears the refusal.
    paper_image = photo_file("synthetic-torn-seal.jpg", "JPEG", "slategray")
    field(page, PHOTO).set_input_files(paper_image)
    expect(page.get_by_text(PHOTO_TOO_LARGE)).to_have_count(0)
    expect(page.locator("[data-vr-file-name]")).to_contain_text("synthetic-torn-seal.jpg")
    page.get_by_role("button", name="Receive sample", exact=True).click()
    expect(page.get_by_role("status").first).to_contain_text(re.compile(r"Received VR-\d+"))
    paper_sample = intake_sample.__class__.objects.get(order__coc_reference="E2E-COC-PHOTO")

    # ---- a different staff member opens each history and downloads the identical original
    staff = new_context().new_page()
    sign_in(staff, "demo_analyst", demo.password)
    custodian = intake_sample.received_by
    name = custodian.get_full_name() or custodian.get_username()
    check_history_and_download(staff, intake_sample, intake_image["buffer"], name)
    check_history_and_download(staff, paper_sample, paper_image["buffer"], name)
    expect(staff.get_by_role("region", name="Collection and receipt")).to_contain_text(
        "Receipt photo"
    )
    shot(staff, "sample-detail-desktop")
    staff.set_viewport_size(NARROW)
    staff.goto(reverse("receipt:sample-detail", args=[paper_sample.pk]))
    expect(staff.get_by_role("region", name="History")).to_contain_text(
        "Laboratory receipt photo attached"
    )
    overflow = staff.evaluate("document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 0, overflow
    shot(staff, "sample-detail-390")

    # ---- the owning client and another client are refused, and the portal shows no staff photo
    owner = make_user("e2e_photo_owner", demo.password, client=shipment.client)
    stranger = make_user(
        "e2e_photo_other", demo.password, client=Client.objects.create(name="Other Synthetic Co")
    )
    for user in (owner, stranger):
        portal = new_context().new_page()
        sign_in(portal, user.username, demo.password)
        for sample in (intake_sample, paper_sample):
            url = reverse("receipt:sample-receipt-photo", args=[sample.pk])
            assert portal.request.get(url, max_redirects=0).status == 403
        if user == owner:
            portal.goto(reverse("client_commercial:submission-detail", args=[shipment.pk]))
            expect(portal.get_by_text(intake_sample.lab_id).first).to_be_visible()
            content = portal.content()
            assert "receipt-photo" not in content and "Laboratory receipt photo" not in content
        portal.close()

    # ---- correcting the receipt observations keeps the photo with the original inspection
    page.goto(reverse("receipt:sample-correct", args=[paper_sample.pk, "observations"]))
    expect(page.get_by_text("A receipt photo stays with the original inspection")).to_be_visible()
    choose(field(page, "Custody seal"), "Intact")
    field(page, "Reason").fill("The torn seal belonged to another cooler.")
    page.get_by_role("button", name="Correct receipt observations", exact=True).click()
    expect(page.get_by_text("Receipt correction recorded.")).to_be_visible()
    history = check_history_and_download(staff, paper_sample, paper_image["buffer"], name)
    corrected = history.get_by_role("listitem").filter(has_text="Record corrected")
    expect(corrected).to_contain_text("Broken or damaged")
    expect(corrected).to_contain_text("Intact")
    assert ReceiptPhoto.objects.count() == 2
    assert not page.console_errors

    # ---- the receive form's photo field on desktop and at 390 px (review screenshots only)
    if EVIDENCE:
        form_url = reverse("receipt:order-add-sample", args=[paper_sample.order_id])
        for size, label in ((None, "desktop"), (NARROW, "390")):
            if size:
                page.set_viewport_size(size)
            page.goto(form_url)
            page.get_by_text(PHOTO, exact=True).scroll_into_view_if_needed()
            for scheme in ("light", "dark"):
                page.evaluate(
                    "theme => document.documentElement.setAttribute('data-bs-theme', theme)",
                    scheme,
                )
                page.screenshot(path=Path(EVIDENCE) / f"receive-form-{label}-{scheme}.png")


def test_new_sample_receive_refuses_an_empty_or_oversized_photo_at_390_px_dark(
    page: Page, demo: Lab
):
    samples = Sample.objects.count()
    sign_in(page, "demo_custodian", demo.password)
    page.set_viewport_size(NARROW)
    page.goto(reverse("receipt:sample-create"))
    page.evaluate("document.documentElement.setAttribute('data-bs-theme', 'dark')")
    field(page, "Discrepancy").fill("Seal torn.")
    empty = {"name": "empty.png", "mimeType": "image/png", "buffer": b""}
    error = refuse_on_the_field(page, empty, PHOTO_EMPTY, "Discrepancy", "Seal torn.")
    error.scroll_into_view_if_needed()
    if EVIDENCE:
        page.screenshot(path=Path(EVIDENCE) / "photo-refused-390-dark.png")
    # The message replaces the earlier one when another file is refused.
    error = refuse_on_the_field(page, LARGE_PHOTO, PHOTO_TOO_LARGE, "Discrepancy", "Seal torn.")
    expect(page.get_by_role("alert").filter(has_text=PHOTO_EMPTY)).to_have_count(0)
    overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 0, overflow
    remove_refused_file(page, error)
    assert Sample.objects.count() == samples
    assert not page.console_errors
