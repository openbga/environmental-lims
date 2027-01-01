"""Two registered samplers compare a transfer with the carrier and intake records."""

import pytest
from django.urls import reverse
from helpers import field, pdf_text, pick, save_download, sign_in
from playwright.sync_api import expect
from test_direct_intake_handover import show_help
from test_field_dispatch import _register_browser
from test_field_dispatch import accepted_shipment as accepted_shipment

from core.management.commands._demo_full import seed_second_sampler

pytestmark = pytest.mark.django_db(transaction=True)


def _open(page, action):
    page.get_by_role("link", name=action, exact=True).click()
    dialog = page.get_by_role("dialog", name=action, exact=True)
    expect(dialog).to_be_visible()
    return dialog


@pytest.mark.only_browser("chromium")
def test_full_page_transfer_protects_unsent_observations(page, demo, accepted_shipment):
    partner = seed_second_sampler(demo.password)
    _register_browser(page, demo.password, "Field phone")
    page.route("**/htmx.min.js", lambda route: route.abort())
    shipment = accepted_shipment
    page.goto(
        reverse("field:sampler-transfer", args=[shipment.pk, shipment.snapshots.get().number])
    )
    cancel = page.get_by_role("link", name="Cancel", exact=True)
    submit = page.get_by_role("button", name="Transfer bottles", exact=True)
    prompts = []

    def stay(dialog):
        prompts.append(dialog.type)
        dialog.dismiss()

    page.on("dialog", stay)
    search = page.get_by_role("combobox", name="Bottles handed over")
    search.fill("unused search")
    search.press("Escape")
    assert page.evaluate("window.dispatchEvent(new Event('beforeunload', {cancelable: true}))")

    pick(field(page, "Bottles handed over"), index=0)
    cancel.click()
    assert prompts == ["beforeunload"]
    pick(field(page, "Receiving sampler"), str(partner.pk))
    submit.click()
    expect(page.get_by_text("This field is required.", exact=True)).to_be_visible()
    # The server returned the selections, but neither has been recorded yet.
    cancel.click()
    assert prompts == ["beforeunload", "beforeunload"]
    expect(page.locator("select[name=bottle_codes] option:checked")).to_have_count(1)
    field(page, "Bottle condition").fill("Caps closed")
    submit.click()
    transfers = page.get_by_role("region", name="Transfers between samplers")
    expect(transfers).to_contain_text("Awaiting confirmation")
    assert prompts == ["beforeunload", "beforeunload"]

    transfers.get_by_role("link", name="Withdraw transfer").click()
    reason = field(page, "Reason for withdrawal")
    reason.fill("Wrong bottle selected")
    cancel.click()
    assert prompts == ["beforeunload"] * 3
    expect(reason).to_have_value("Wrong bottle selected")


def test_two_samplers_pass_two_bottles_to_carrier_and_intake(
    page, new_context, demo, accepted_shipment, tmp_path
):
    partner = seed_second_sampler(demo.password)
    shipment = accepted_shipment
    detail = reverse("client_commercial:submission-detail", args=[shipment.pk])
    staff_path = reverse("commercial:submission-detail", args=[shipment.pk])
    sample = shipment.snapshots.get().data["samples"][0]
    codes = [code for group in sample["containers"] for code in group["bottle_codes"]]
    assert len(codes) == 2

    page.set_viewport_size({"width": 390, "height": 844})
    _register_browser(page, demo.password, "Field phone")
    page.goto(detail)
    offer = _open(page, "Transfer bottles")
    show_help(page, offer.get_by_role("button", name="Help"), "Receiving sampler")
    pick(field(offer, "Receiving sampler"), str(partner.pk))
    pick(field(offer, "Bottles handed over"), codes)
    field(offer, "Bottle condition").fill("Caps closed")
    field(offer, "Observed seal numbers").fill("007-A")
    offer.get_by_role("button", name="Transfer bottles", exact=True).click()
    expect(offer).to_be_hidden()
    pending = page.get_by_role("region", name="Transfers between samplers")
    expect(pending).to_contain_text("Awaiting confirmation")
    download = "Download field custody record"
    initial = tmp_path / "awaiting.pdf"
    save_download(page, page.get_by_role("link", name=download).click, initial)
    first = pdf_text(initial)
    assert "Awaiting confirmation" in first and "Caps closed" in first
    assert "Chilled, no leakage" not in first
    withdraw = _open(page, "Withdraw transfer")
    show_help(page, withdraw.get_by_role("button", name="Help"), "Reason for withdrawal")
    withdraw.get_by_role("button", name="Close form", exact=True).click()
    expect(withdraw).to_be_hidden()

    staff = new_context().new_page()
    sign_in(staff, "demo_custodian", demo.password)
    staff.goto(staff_path)
    history = staff.get_by_role("region", name="Transfers between samplers")
    expect(history).to_contain_text("Awaiting confirmation")

    receiver = new_context().new_page()
    sign_in(receiver, partner.username, demo.password)
    receiver.goto(reverse("field:device"))
    field(receiver, "Device name").fill("Crew tablet")
    receiver.get_by_role("button", name="Register this browser").click()
    expect(receiver.locator(".vr-page-meta .vr-status")).to_have_text("Active")
    receiver.goto(detail)
    confirm = _open(receiver, "Confirm receiving bottles")
    show_help(receiver, confirm.get_by_role("button", name="Help"), "Record what you received")
    for value in ("Field phone", "Caps closed", "007-A", *codes):
        expect(confirm).to_contain_text(value)
    field(confirm, "Bottle condition").fill("Chilled, no leakage")
    confirm.get_by_role("button", name="Confirm receiving bottles", exact=True).click()
    expect(confirm).to_be_hidden()
    page.reload()
    expect(pending).to_contain_text("Confirmed")
    expect(pending).to_contain_text("Chilled, no leakage")
    expect(pending.get_by_role("link", name="Withdraw transfer")).to_have_count(0)

    action = "Record carrier dispatch"
    dispatch = _open(receiver, action)
    last = dispatch.get_by_role("region", name="Last confirmed receiving sampler")
    for value in ("demo_sampler", *codes):
        expect(last).to_contain_text(value)
    pick(field(dispatch, "Bottles handed over"), codes)
    field(dispatch, "Carrier").fill("Synthetic Courier")
    field(dispatch, "Tracking number").fill("EX-421")
    field(dispatch, "Bottle condition").fill("Sealed for pickup")
    dispatch.get_by_role("button", name=action, exact=True).click()
    expect(receiver.get_by_text("Carrier dispatch recorded.", exact=True)).to_be_visible()

    staff.reload()
    current = tmp_path / "carrier.pdf"
    save_download(staff, staff.get_by_role("link", name=download).click, current)
    rendered = pdf_text(current)
    for value in (
        "Field custody record",
        "Field phone",
        "Crew tablet",
        "Caps closed",
        "007-A",
        "Chilled, no leakage",
        "EX-421",
        "Synthetic Courier",
        *codes,
    ):
        assert value in rendered
    assert "Awaiting confirmation" not in rendered
    saved = page.get_by_role("region", name="Field custody record")
    saved.get_by_text("Saved copies", exact=False).click()
    prior = tmp_path / "saved.pdf"
    save_download(page, saved.get_by_role("link", name="1 action").click, prior)
    assert prior.read_bytes() == initial.read_bytes()
    for value in ("Field phone", "Crew tablet", "demo_client", "demo_sampler", *codes):
        expect(history).to_contain_text(value)
    staff.get_by_role("link", name=f"Receive {sample['client_sample_id']}", exact=True).click()
    receipt = staff.get_by_role("dialog", name="Receive sample", exact=True)
    for value in (
        "Last confirmed receiving sampler",
        "demo_sampler",
        "Caps closed",
        "007-A",
        "Chilled, no leakage",
        "EX-421",
        *codes,
    ):
        expect(receipt).to_contain_text(value)
    show_help(staff, receipt.get_by_role("button", name="Help"), "Transfers between samplers")
