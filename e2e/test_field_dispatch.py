"""A registered sampler hands selected bottles to a carrier before physical receipt."""

import pytest
from conftest import Lab
from django.core.management import call_command
from django.urls import reverse
from helpers import field, pick, sign_in, sign_out
from playwright.sync_api import Page, expect

from accounts.models import User
from commercial import submissions
from commercial.models import Submission

pytestmark = pytest.mark.django_db(transaction=True)


def test_carrier_dispatch_of_selected_bottles_is_visible_to_client_and_custodian(
    page: Page, demo: Lab
):
    call_command("seed_commercial_demo", verbosity=0)
    shipment = Submission.objects.get(coc_reference="TC-COC-2026-0301")
    snapshot = shipment.snapshots.get()
    submissions.accept_submission(
        actor=User.objects.get(username="demo_custodian"),
        submission_id=shipment.pk,
        snapshot_number=snapshot.number,
    )
    first, second = snapshot.data["samples"][:2]
    selected = [sample["containers"][0]["bottle_codes"][0] for sample in (first, second)]
    remaining = first["containers"][1]["bottle_codes"][0]
    detail = reverse("client_commercial:submission-detail", args=[shipment.pk])
    action = "Record carrier dispatch"
    sign_in(page, "demo_client", demo.password)
    page.goto(reverse("field:device"))
    field(page, "Device name").fill("Synthetic dispatch tablet")
    page.get_by_role("button", name="Register this browser").click()
    expect(page.locator(".vr-page-meta .vr-status")).to_have_text("Active")
    expect(page.get_by_text("No collections are saved on this device.", exact=True)).to_be_visible()

    page.goto(detail)
    page.get_by_role("link", name=action, exact=True).click()
    dialog = page.get_by_role("dialog", name=action)
    pick(field(dialog, "Bottles handed over"), selected)
    details = {
        "Carrier": "Example parcel carrier",
        "Tracking number": "000491-SYN",
        "Bottle condition": "Intact inside the sealed cooler",
        "Observed seal numbers": "00032-A",
    }
    for label, value in details.items():
        field(dialog, label).fill(value)
    dialog.get_by_role("button", name=action, exact=True).click()
    expect(page.get_by_text("Carrier dispatch recorded.", exact=True)).to_be_visible()
    panel = page.get_by_role("region", name="Carrier dispatches")
    for value in (*selected, *details.values(), "Synthetic dispatch tablet"):
        expect(panel).to_contain_text(value)
    expect(panel).not_to_contain_text(remaining)

    page.get_by_role("link", name=action, exact=True).click()
    options = dialog.locator("select[name=bottle_codes] option")
    expect(options.filter(has_text=remaining)).to_have_count(1)
    for code in selected:
        expect(options.filter(has_text=code)).to_have_count(0)
    dialog.get_by_role("button", name="Close form", exact=True).click()
    sign_out(page, "^demo_client")
    sign_in(page, "demo_custodian", demo.password)
    page.goto(reverse("commercial:submission-detail", args=[shipment.pk]))
    for value in (*selected, *details.values(), "Synthetic dispatch tablet"):
        expect(panel).to_contain_text(value)
    expect(panel).not_to_contain_text(remaining)
    receive = page.get_by_role("region", name="Receive samples")
    for sample in (first, second):
        row = receive.get_by_role("row").filter(has_text=sample["client_sample_id"])
        expect(row).to_contain_text("Not received yet")
    assert not shipment.samples.filter(sample_id__isnull=False).exists()
    assert not page.console_errors
