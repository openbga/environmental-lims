"""Record a direct handover, attach evidence, and receive it as a different custodian."""

import re
from pathlib import Path
from urllib.parse import urljoin

import pytest
from conftest import Lab
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from helpers import choose, field, pick, sign_in
from playwright.sync_api import Page, expect
from test_commercial_intake import inspect_shipment
from test_dispatch_photos import photo_file
from test_field_dispatch import _register_browser
from test_field_dispatch import accepted_shipment as accepted_shipment

from core.models import AuditEvent

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.only_browser("chromium")]

ACTION = "Hand over to laboratory"
CONFIRM = "I received these bottles directly from the sampler"
DEVICE = "Synthetic direct handover tablet"
CONDITION = "Cooler closed with both caps intact."
SEALS = "00148-A\n00149-B"
ADD_PHOTO = "Add handover photo"
DOWNLOAD_SEAL = re.compile(r"^Download custody seal\b")


def show_help(page, toggle, *contents):
    toggle.click()
    drawer = page.get_by_role("complementary", name="Page documentation")
    for content in contents:
        expect(drawer).to_contain_text(content)
    drawer.get_by_role("button", name="Close documentation", exact=True).click()
    expect(drawer).to_be_hidden()


def check_photo_download(panel, path, uploaded_at, original):
    expect(panel.get_by_text("Handover photos (1)", exact=True)).to_be_visible()
    link = panel.get_by_role("link", name=DOWNLOAD_SEAL)
    expect(link).to_be_visible()
    assert urljoin(panel.page.url, link.get_attribute("href")) == urljoin(panel.page.url, path)
    entry = link.locator("..")
    expect(entry).to_contain_text("Uploaded")
    uploaded = entry.locator("time")
    expect(uploaded).to_be_visible()
    assert parse_datetime(uploaded.get_attribute("datetime")) == uploaded_at
    with panel.page.expect_download() as download:
        link.click()
    assert Path(download.value.path()).read_bytes() == original


def test_sampler_handover_and_intake_confirmation_record_independent_observations(
    page: Page, new_context, demo: Lab, accepted_shipment
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    declared, unrelated = snapshot.data["samples"][:2]
    sample_id = declared["client_sample_id"]
    codes = [code for group in declared["containers"] for code in group["bottle_codes"]]
    assert len(codes) == 2
    other_code = unrelated["containers"][0]["bottle_codes"][0]
    client_path = reverse("client_commercial:submission-detail", args=[shipment.pk])
    staff_path = reverse("commercial:submission-detail", args=[shipment.pk])
    handover_path = reverse(
        "field:direct-handover", args=[shipment.pk, snapshot.number, declared["id"]]
    )
    events = AuditEvent.objects.filter(object_id=str(shipment.pk))

    _register_browser(page, demo.password, DEVICE)
    page.goto(client_path)
    direct = page.get_by_role("region", name="Direct handovers")
    show_help(page, page.locator(".vr-topbar [data-vr-documentation-toggle]"), ACTION, ADD_PHOTO)
    trigger = (
        direct.get_by_role("row")
        .filter(has_text=sample_id)
        .get_by_role("link", name=re.compile(rf"^{ACTION}\b"))
    )
    expect(trigger).to_have_attribute("href", handover_path)
    trigger.click()
    dialog = page.get_by_role("dialog", name=ACTION, exact=True)
    show_help(
        page, dialog.get_by_role("button", name="Help", exact=True), "Record handover", ADD_PHOTO
    )
    for value in (sample_id, *codes):
        expect(dialog).to_contain_text(value)
    expect(dialog).not_to_contain_text(other_code)
    field(dialog, "Bottle condition").fill(CONDITION)
    field(dialog, "Observed seal numbers").fill(SEALS)
    dialog.get_by_role("button", name="Record handover", exact=True).click()
    expect(dialog).to_be_hidden()
    expect(
        page.get_by_text("Handover recorded. Laboratory confirmation is pending.")
    ).to_be_visible()
    expect(direct).to_contain_text("Pending laboratory confirmation")
    for value in (*codes, DEVICE, CONDITION, SEALS):
        expect(direct).to_contain_text(value)
    expect(trigger).to_have_count(0)

    handover = events.get(action="submission.direct_handover")
    assert handover.actor.username == "demo_client"
    assert handover.after["bottle_codes"] == codes
    assert handover.after["condition"] == CONDITION
    assert handover.after["seal_numbers"] == SEALS
    assert not shipment.order.samples.exists()
    receipts = events.filter(action="submission.sample_received")
    assert not receipts.exists()

    add_photo = direct.get_by_role("link", name=ADD_PHOTO)
    expect(add_photo).to_have_attribute(
        "href", reverse("field:add-dispatch-photo", args=[shipment.pk, handover.pk])
    )
    add_photo.click()
    upload = page.get_by_role("dialog", name=ADD_PHOTO, exact=True)
    show_help(page, upload.get_by_role("button", name="Help", exact=True), "direct delivery")
    for value in (sample_id, *codes, f"Accepted version {snapshot.number}", DEVICE):
        expect(upload).to_contain_text(value)
    expect(upload).not_to_contain_text(other_code)
    image = photo_file("synthetic-direct-custody-seal.png", "PNG", "darkgreen")
    pick(field(upload, "Photo type"), "seal")
    field(upload, "Photo file").set_input_files(image)
    upload.get_by_role("button", name=ADD_PHOTO, exact=True).click()
    expect(upload).to_be_hidden()
    expect(page.get_by_text("Handover photo recorded.", exact=True)).to_be_visible()
    photo = handover.photos.get()
    download_args = (shipment.pk, handover.pk, photo.pk)
    client_download = reverse("client_commercial:dispatch-photo-download", args=download_args)
    staff_download = reverse("commercial:dispatch-photo-download", args=download_args)
    original = image["buffer"]
    assert photo.uploaded_at >= handover.occurred_at
    assert not shipment.order.samples.exists() and not receipts.exists()

    staff = new_context().new_page()
    staff_errors = []
    staff.on("pageerror", lambda error: staff_errors.append(str(error)))
    sign_in(staff, "demo_custodian", demo.password)
    staff.goto(staff_path)
    staff_direct = staff.get_by_role("region", name="Direct handovers")
    for value in (sample_id, *codes, CONDITION, SEALS, "Pending laboratory confirmation"):
        expect(staff_direct).to_contain_text(value)
    show_help(
        staff,
        staff.locator(".vr-topbar [data-vr-documentation-toggle]"),
        "Direct handovers",
        "Handover photos",
    )
    staff.get_by_role("link", name=f"Receive {unrelated['client_sample_id']}", exact=True).click()
    receipt = staff.get_by_role("dialog", name="Receive sample", exact=True)
    expect(receipt).to_be_visible()
    expect(receipt.get_by_role("link", name=DOWNLOAD_SEAL)).to_have_count(0)
    receipt.get_by_role("button", name="Close form", exact=True).click()
    expect(receipt).to_be_hidden()
    staff.get_by_role("link", name=f"Receive {sample_id}", exact=True).click()
    show_help(
        staff, receipt.get_by_role("button", name="Help", exact=True), CONFIRM, "Handover photos"
    )
    for value in (*codes, CONDITION, SEALS):
        expect(receipt).to_contain_text(value)
    evidence = receipt.get_by_role("region", name="Direct handover from the sampler")
    check_photo_download(evidence, staff_download, photo.uploaded_at, original)

    confirmation = receipt.get_by_role("checkbox", name=CONFIRM, exact=True)
    expect(confirmation).not_to_be_checked()
    sampler = handover.after["sampler_name"]
    expect(field(receipt, "Relinquished by")).to_have_value(sampler)
    first = receipt.get_by_role("group", name="Container 1", exact=True)
    second = receipt.get_by_role("group", name="Container 2", exact=True)
    first_code, second_code = (field(group, "Planned bottle code") for group in (first, second))
    for control in (first_code, second_code):
        expect(control).to_have_value("")
    inspect_shipment(receipt, relinquished_by=sampler)
    field(receipt, "Received at").fill(
        timezone.localtime(handover.occurred_at).strftime("%Y-%m-%d %H:%M")
    )
    choose(field(second, "Condition at receipt"), "Cap loose on arrival")
    first_code.fill(codes[0])
    confirmation.check()
    receive = receipt.get_by_role("button", name="Receive sample", exact=True)
    receive.click()
    expect(
        receipt.get_by_text(
            "Match every signed bottle code to a container before confirming this handover."
        )
    ).to_be_visible()
    expect(confirmation).to_be_checked()
    expect(first_code).to_have_value(codes[0])
    expect(second_code).to_have_value("")
    expect(field(receipt, "Cooler temperature")).to_have_value("3.900")
    assert not shipment.order.samples.exists() and not receipts.exists()

    second_code.fill(codes[1])
    receive.click()
    expect(receipt).to_be_hidden()
    lab_sample = shipment.order.samples.get()
    link = staff.get_by_role("link", name=f"Received as {lab_sample.lab_id}", exact=True)
    expect(link).to_be_visible()
    custody = lab_sample.custody_events.get(kind="receipt")
    assert custody.actor.username == "demo_custodian"
    assert custody.relinquished_by == sampler
    receipt_event = receipts.get()
    assert receipt_event.actor_id == custody.actor_id != handover.actor_id
    assert receipt_event.occurred_at >= handover.occurred_at
    confirmation_data = receipt_event.after["direct_handover"]
    assert confirmation_data["handover_id"] == str(handover.pk)
    assert confirmation_data["seal_condition"] == "Intact"
    bottles = list(lab_sample.containers.order_by("pk"))
    assert confirmation_data["bottles"] == {
        code: {"lab_label": bottle.label, "condition": condition}
        for code, bottle, condition in zip(
            codes, bottles, ("Intact", "Cap loose on arrival"), strict=True
        )
    }
    expect(staff_direct).to_contain_text("Confirmed by laboratory")
    for label, moment in (
        ("Handed over", handover.occurred_at),
        ("Received at", lab_sample.received_at),
        ("Confirmed at", receipt_event.occurred_at),
    ):
        time = staff_direct.get_by_text(label, exact=True).locator(
            "xpath=following-sibling::dd/time"
        )
        expect(time).to_be_visible()
        assert parse_datetime(time.get_attribute("datetime")) == moment
    for bottle in bottles:
        expect(staff_direct).to_contain_text(bottle.label)
    check_photo_download(staff_direct, staff_download, photo.uploaded_at, original)
    link.click()
    container_table = staff.get_by_role("region", name="Containers")
    for bottle in bottles:
        expect(container_table.get_by_role("row", name=re.compile(bottle.label))).to_contain_text(
            bottle.condition
        )

    page.reload()
    expect(direct).to_contain_text("Confirmed by laboratory")
    for bottle in bottles:
        expect(direct).to_contain_text(bottle.label)
    check_photo_download(direct, client_download, photo.uploaded_at, original)
    assert not page.console_errors and not staff_errors
