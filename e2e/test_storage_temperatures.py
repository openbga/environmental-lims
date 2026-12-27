"""A custodian can save and correct a storage reading through the form dialog."""

import os
from pathlib import Path

import pytest
from django.core.management import call_command
from django.urls import reverse
from helpers import field, sign_in, sign_out
from playwright.sync_api import expect

from laboratory.models import Equipment

pytestmark = pytest.mark.django_db(transaction=True)


def test_record_and_correct_storage_temperature(page, sign_in_as, demo):
    call_command("seed_laboratory_demo", verbosity=0)
    sign_in_as("reviewer")
    unit = Equipment.objects.get(asset_id="DEMO-COOLER-01")
    page.goto(reverse("laboratory:equipment-detail", args=[unit.pk]))
    page.get_by_role("link", name="Edit", exact=True).click()
    dialog = page.locator("#vr-form-dialog")
    expect(field(dialog, "Minimum temperature")).to_have_value("0")
    expect(field(dialog, "Maximum temperature")).to_have_value("6")
    dialog.get_by_role("button", name="Help", exact=True).click()
    drawer = page.locator("#vr-documentation")
    expect(drawer.get_by_text("Set a range for sample cold storage")).to_be_visible()
    drawer.get_by_role("button", name="Close documentation", exact=True).click()
    field(dialog, "Maximum temperature").fill("5.5")
    field(dialog, "Reason").fill("Updated synthetic storage range")
    dialog.get_by_role("button", name="Save changes", exact=True).click()
    expect(dialog).to_be_hidden()
    storage = page.get_by_role("region", name="Storage temperatures")
    expect(storage.get_by_text("0 to 5.5 °C")).to_be_visible()

    sign_out(page)
    sign_in(page, "demo_custodian", demo.password)
    page.get_by_role("button", name="Menu", exact=True).click()
    page.locator(".vr-menu-links").get_by_role("link", name="Equipment", exact=True).click()
    page.get_by_role("button", name="Help", exact=True).click()
    expect(drawer.get_by_text("Find storage units and their last reading")).to_be_visible()
    drawer.get_by_role("button", name="Close documentation", exact=True).click()
    page.get_by_role("link", name=unit.asset_id, exact=True).click()
    page.set_viewport_size({"width": 390, "height": 844})
    page.emulate_media(color_scheme="dark")
    page.get_by_role("link", name="Record temperature", exact=True).press("Enter")
    dialog.get_by_role("button", name="Help", exact=True).click()
    expect(drawer.get_by_text("Enter the observation")).to_be_visible()
    drawer.get_by_role("button", name="Close documentation", exact=True).click()
    field(dialog, "Temperature").fill("6.100")
    field(dialog, "Thermometer not in the register").fill("Synthetic dial")
    dialog.get_by_role("button", name="Record temperature", exact=True).click()
    expect(dialog).to_be_hidden()
    row = storage.get_by_role("row").filter(has_text="6.100")
    expect(row.get_by_text("Out of range", exact=True)).to_be_visible()

    row.get_by_role("link", name="Correct reading", exact=False).click()
    expect(field(dialog, "Temperature")).to_have_value("6.100")
    field(dialog, "Temperature").fill("5.200")
    field(dialog, "Correction reason").fill("Synthetic transcription correction")
    dialog.get_by_role("button", name="Correct temperature reading", exact=True).click()
    expect(dialog).to_be_hidden()
    expect(row.get_by_text("Corrected by reading", exact=False)).to_be_visible()
    replacement = storage.get_by_role("row").filter(has_text="5.200")
    expect(replacement.get_by_text("In range", exact=True)).to_be_visible()
    expect(
        replacement.get_by_text("Synthetic transcription correction", exact=False)
    ).to_be_visible()
    if directory := os.environ.get("STORAGE_SCREENSHOTS"):
        output = Path(directory)
        output.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=output / "equipment-detail-dark.png", full_page=True)
        page.set_viewport_size({"width": 1440, "height": 900})
        page.emulate_media(color_scheme="light")
        page.screenshot(path=output / "equipment-detail-light.png", full_page=True)
