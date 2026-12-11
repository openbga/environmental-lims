"""Bottle catalog, kit template and packed kit journey: each role does its own step."""

import re
from decimal import Decimal

import pytest
from django.urls import reverse
from helpers import choose, field, lead_water, pick
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.django_db(transaction=True)


def test_admin_adds_a_bottle_a_manager_defines_the_kit_and_a_custodian_packs_and_prints(
    page: Page, sign_in_as
):
    from catalog.models import BottleType
    from receipt.kit_models import Kit, KitTemplate
    from receipt.models import Project

    lead = lead_water()
    project = Project.objects.get(name="Test Creek Outfall 001")

    # An administrator adds the bottle type and says which test it serves.
    sign_in_as("admin")
    page.goto(reverse("catalog:bottle-type-list"))
    page.get_by_role("link", name="New bottle type").first.click()
    dialog = page.locator("#vr-form-dialog")
    expect(dialog).to_be_visible()
    field(dialog, "Code").fill("E2E-HDPE-500")
    field(dialog, "Name").fill("E2E 500 mL HDPE, nitric acid")
    choose(field(dialog, "Container type"), "Plastic (HDPE)")
    choose(field(dialog, "Preservative"), "Nitric acid (HNO3) to pH < 2")
    field(dialog, "Nominal volume").fill("500.125")
    field(dialog, "Volume unit").fill("mL")
    pick(field(dialog, "Tests this bottle serves"), value=str(lead.pk))
    dialog.get_by_role("button", name="Create bottle type", exact=True).click()
    expect(dialog).to_be_hidden()
    bottle = BottleType.objects.get(code="E2E-HDPE-500")
    assert bottle.nominal_volume == Decimal("500.125")
    assert list(bottle.served.values_list("test_id", flat=True)) == [lead.pk]
    page.get_by_role("button", name=re.compile(r"^(Demo |E2E )")).click()
    page.get_by_role("button", name="Sign out").click()

    # A project manager defines the kit for the project.
    sign_in_as("project_manager")
    page.goto(reverse("receipt:kit-template-list"))
    expect(page.get_by_text("No kit templates yet")).to_be_visible()
    page.get_by_role("link", name="New kit template").first.click()
    dialog = page.locator("#vr-form-dialog")
    expect(dialog).to_be_visible()
    pick(field(dialog, "Project"), label=str(project))
    field(dialog, "Name").fill("E2E quarterly metals")
    pick(field(dialog, "Bottle type").first, value=str(bottle.pk))
    field(dialog, "Quantity").first.fill("2")
    pick(field(dialog, "Tests").first, value=str(lead.pk))
    dialog.get_by_role("button", name="Create kit template", exact=True).click()
    expect(page.get_by_role("heading", level=1, name="E2E quarterly metals")).to_be_visible()
    template = KitTemplate.objects.get(name="E2E quarterly metals")
    expect(page.get_by_text("E2E-HDPE-500").first).to_be_visible()
    page.get_by_role("button", name=re.compile(r"^(Demo |E2E )")).click()
    page.get_by_role("button", name="Sign out").click()

    # A custodian packs a kit and prints its planned bottle labels.
    sign_in_as("custodian")
    page.goto(reverse("receipt:kit-list"))
    expect(page.get_by_text("No kits packed yet")).to_be_visible()
    page.get_by_role("link", name="Pack a kit").first.click()
    dialog = page.locator("#vr-form-dialog")
    expect(dialog).to_be_visible()
    pick(field(dialog, "Kit template"), label=f"{project.client.name} / {template}")
    field(dialog, "Order number").fill("SO-E2E-1")
    dialog.get_by_role("button", name="Pack kit", exact=True).click()
    expect(page.get_by_role("heading", level=1, name=re.compile(r"^KIT-\d{6}$"))).to_be_visible()
    kit = Kit.objects.get()
    assert kit.order_reference == "SO-E2E-1" and kit.bottles.count() == 2
    expect(page.get_by_text("500.125 mL").first).to_be_visible()
    expect(page.get_by_text(f"{kit.number}-002")).to_be_visible()
    labels = page.get_by_role("link", name="Print labels")
    response = page.request.get(labels.get_attribute("href"))
    assert response.ok and response.headers["content-type"] == "application/pdf"
    assert response.body().startswith(b"%PDF-")
    page.goto(reverse("receipt:kit-list"))
    expect(page.get_by_role("link", name=kit.number)).to_be_visible()
