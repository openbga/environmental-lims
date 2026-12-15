"""Two registered samplers compare a transfer with the carrier and intake records."""

import pytest
from django.urls import reverse
from helpers import field, pick, sign_in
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


def test_two_samplers_pass_two_bottles_to_carrier_and_intake(
    page, new_context, demo, accepted_shipment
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
