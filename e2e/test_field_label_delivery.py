"""Assign a printed sheet offline, retry a photo and compare the codes at intake."""

import re
from hashlib import sha256

import pytest
from django.urls import reverse
from helpers import HANDOVER_PRINT_HOOK, field, pdf_text, pick, save_download, sign_in
from playwright.sync_api import expect
from test_commercial_intake import inspect_shipment
from test_dispatch_photos import photo_file
from test_field_bottle_camera import CAMERA_BROWSER, show_codes
from test_field_labels import print_field_sheet
from test_field_new_collection import (
    PROJECT,
    SAMPLE_ID,
    fill_grab,
    prepare_project,
    save,
    saved_button,
    start_button,
    stored_collections,
    water_test,
)
from test_field_new_collection_send import SEND_URL, UNCONFIRMED, saved_panel, send_button
from test_offline_collection_photo import assert_old_tab_cannot_strip_photo, include_photo
from test_prepared_field_samples import launch_field_offline, open_field_connected

from commercial.models import CollectionPhoto, FieldLabelClaim, Submission
from core.models import AuditEvent
from receipt.models import Project

pytestmark = pytest.mark.django_db(transaction=True)


def scan(page, form, name, code):
    show_codes(page)
    form.get_by_role("button", name=name, exact=True).click()
    preview = form.locator("[data-field-camera-video]")
    expect(preview).to_be_visible()
    show_codes(page, code)
    expect(preview).to_be_hidden()
    show_codes(page)


@pytest.mark.only_browser("chromium")
def test_preprinted_labels_and_photo_stay_with_their_bottles(page, demo, new_context, tmp_path):
    intake_context = new_context()
    intake_context.add_init_script(CAMERA_BROWSER)
    intake = intake_context.new_page()
    sign_in(intake, "demo_custodian", demo.password)
    account = Project.objects.get(name=PROJECT).client
    codes = print_field_sheet(intake, account, 2, tmp_path / "sheet.pdf")[::-1]
    page.context.add_init_script(CAMERA_BROWSER)
    prepare_project(page, demo)
    offline = launch_field_offline(page)
    offline.set_viewport_size({"width": 390, "height": 844})
    start_button(offline).click()
    form = offline.locator("[data-field-offline-form]")
    fill_grab(form, water_test())
    editor = form.locator("[data-field-labels]")
    editor.get_by_role("checkbox", name="Use preprinted field labels").check()
    first = field(editor, "Bottle 1 field code")
    second = field(editor, "Bottle 2 field code")
    scan(offline, editor, "Scan with camera for bottle 1", codes[0])
    expect(first).to_have_value(codes[0])
    second.fill(codes[0].lower())
    save(form)
    expect(editor).to_contain_text("already entered for another bottle")
    assert stored_collections(offline) == []
    second.fill(codes[1])
    quantity = field(form.locator("[data-formset-row]").first, "Quantity")
    quantity.fill("1")
    save(form)
    expect(editor).to_contain_text("Restore the container or clear this code.")
    quantity.fill("2")
    expect(second).to_have_value(codes[1])
    image = photo_file("labels.png", "PNG", "green")
    include_photo(form, image, "label")
    save(form)
    expect(form.locator("[data-field-new-collection-status]")).to_contain_text(
        "Saved on this device"
    )
    [record] = stored_collections(offline)
    assert record["fields"]["containers"][0]["field_labels"] == codes
    assert_old_tab_cannot_strip_photo(offline, "vr-field-new-collections", 2)
    offline = launch_field_offline(offline)
    saved_button(offline).click()
    form = offline.locator("[data-field-offline-form]")
    for position, code in enumerate(codes, 1):
        expect(field(form, f"Bottle {position} field code")).to_have_value(code)
    expect(form.locator("[data-field-collection-photo-status]")).to_contain_text("Bottle label")
    offline.evaluate("() => { " + HANDOVER_PRINT_HOOK + " }")
    form.locator("[data-field-new-print]").click()
    expect(offline.locator("body > [data-field-print-sheet]")).to_contain_text(", ".join(codes))
    offline.evaluate("window.dispatchEvent(new Event('afterprint'))")
    device = open_field_connected(offline)
    panel = saved_panel(device)
    panel.get_by_text("View saved details").click()
    expect(panel).to_contain_text(", ".join(codes))

    def lose_reply(route):
        route.fetch()
        route.abort("connectionreset")

    device.route("**" + SEND_URL, lose_reply, times=1)
    send_button(panel).click()
    status = panel.locator("[data-field-new-recovery-status]")
    expect(status).to_contain_text(UNCONFIRMED, timeout=20000)
    assert len(stored_collections(device)) == 1
    send_button(panel).click()
    expect(status).to_contain_text("was sent to the laboratory as")
    assert stored_collections(device) == []
    assert FieldLabelClaim.objects.count() == 2
    assert CollectionPhoto.objects.get().sha256 == sha256(image["buffer"]).hexdigest()
    shipment = Submission.objects.get(samples__client_sample_id=SAMPLE_ID)
    device.goto(reverse("client_commercial:submission-detail", args=[shipment.pk]))
    expect(device.get_by_role("row").filter(has_text=SAMPLE_ID).first).to_contain_text(
        ", ".join(codes)
    )
    paper = device.get_by_role("link", name=re.compile("^Download paper custody sheet"))
    pdf = tmp_path / "paper.pdf"
    save_download(device, paper.click, pdf)
    text = pdf_text(pdf)
    assert text.index(codes[0]) < text.index(codes[1])
    staff = reverse("commercial:submission-detail", args=[shipment.pk])
    intake.goto(staff)
    intake.get_by_role("button", name="Accept into intake").click()
    expect(intake.get_by_text("Accepted into intake.")).to_be_visible()
    device.reload()
    device.get_by_role("link", name="Record carrier dispatch", exact=True).click()
    dispatch = device.get_by_role("dialog", name="Record carrier dispatch")
    scan(device, dispatch, "Scan with camera", codes[1])
    scan(device, dispatch, "Scan with camera", codes[0])
    field(dispatch, "Carrier").fill("Synthetic courier")
    field(dispatch, "Tracking number").fill("Synthetic-341")
    field(dispatch, "Bottle condition").fill("Sealed")
    dispatch.get_by_role("button", name="Record carrier dispatch").click()
    expect(dispatch).to_be_hidden()
    intake.reload()
    intake.get_by_role("link", name="Receive " + SAMPLE_ID, exact=True).click()
    receipt = intake.get_by_role("dialog", name="Receive sample", exact=True)
    expect(receipt).to_contain_text("preprinted field labels")
    inspect_shipment(receipt, relinquished_by="Synthetic courier")
    for i, code in enumerate(codes, 1):
        row = receipt.get_by_role("group", name=f"Container {i}", exact=True)
        show_codes(intake, code)
        row.get_by_role("button", name=re.compile("Scan with camera")).click()
        expect(field(row, "Planned bottle code")).to_have_value(code)
    receipt.get_by_role("button", name="Receive sample", exact=True).click()
    expect(receipt).to_be_hidden()
    labels = shipment.samples.get().sample.containers.order_by("pk").values_list("label", flat=True)
    receipt_event = AuditEvent.objects.get(
        object_id=str(shipment.pk), action="submission.sample_received"
    )
    assert receipt_event.after["planned_bottle_links"] == [
        {"planned_code": code, "lab_label": label}
        for code, label in zip(codes, labels, strict=True)
    ]


@pytest.mark.only_browser("chromium")
def test_unavailable_code_keeps_both_groups_and_photo_for_correction(
    page, demo, new_context, tmp_path
):
    intake = new_context().new_page()
    sign_in(intake, "demo_custodian", demo.password)
    account = Project.objects.get(name=PROJECT).client
    codes = print_field_sheet(intake, account, 3, tmp_path / "unassigned.pdf")
    prepare_project(page, demo)
    offline = launch_field_offline(page)
    start_button(offline).click()
    form = offline.locator("[data-field-offline-form]")
    fill_grab(form, water_test())
    form.get_by_role("button", name="Add container type").click()
    extra = form.locator("[data-formset-row]").nth(1)
    pick(field(extra, "Container type"), label="250 mL amber glass")
    pick(field(extra, "Preservative"), label="None")
    field(extra, "Quantity").fill("1")
    form.get_by_role("checkbox", name="Use preprinted field labels").check()
    attempted = codes[:2] + [codes[-1][:-3] + "004"]
    for i, code in enumerate(attempted, 1):
        field(form, f"Bottle {i} field code").fill(code)
    image = photo_file("field.png", "PNG", "green")
    include_photo(form, image, "sample")
    save(form)
    expect(form.locator("[data-field-new-collection-status]")).to_contain_text(
        "Saved on this device"
    )
    device = open_field_connected(offline)
    panel = saved_panel(device)
    send_button(panel).click()
    expect(panel).to_contain_text("Bottle 3 code unavailable")
    assert not FieldLabelClaim.objects.exists()
    assert not CollectionPhoto.objects.exists()
    [saved] = stored_collections(device)
    assert saved["photo"]["sha256"] == sha256(image["buffer"]).hexdigest()
    offline = launch_field_offline(device)
    saved_button(offline).click()
    form = offline.locator("[data-field-offline-form]")
    expect(field(form, "Bottle 3 field code")).to_have_value(attempted[2])
    field(form, "Bottle 3 field code").fill(codes[2])
    expect(form.locator("[data-field-new-collection-status]")).to_contain_text("Unsaved changes")
    save(form)
    expect(form.locator("[data-field-new-collection-status]")).to_contain_text(
        "Saved on this device"
    )
    device = open_field_connected(offline)
    panel = saved_panel(device)
    expect(panel).not_to_contain_text("Bottle 3 code unavailable")
    send_button(panel).click()
    expect(panel).to_contain_text("was sent to the laboratory as")
    assert FieldLabelClaim.objects.count() == 3
    assert CollectionPhoto.objects.get().sha256 == saved["photo"]["sha256"]
    submission = Submission.objects.get(samples__client_sample_id=SAMPLE_ID)
    first, last = submission.snapshots.get().data["samples"][0]["containers"]
    assert first["bottle_codes"] == codes[:2] and first["quantity"] == 2
    assert last["bottle_codes"] == codes[2:] and last["preservation"] == "None"
    assert last["description"] == "250 mL amber glass"
