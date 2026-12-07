"""A registered sampler hands selected bottles to a carrier before physical receipt."""

from uuid import uuid4

import pytest
from conftest import Lab
from django.core.management import call_command
from django.urls import reverse
from helpers import field, pick, sign_in, sign_out
from playwright.sync_api import Page, expect
from test_commercial_intake import inspect_shipment

from accounts.models import User
from commercial import field_devices, field_dispatch, submissions
from commercial.models import Submission

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def accepted_shipment(demo):
    call_command("seed_commercial_demo", verbosity=0)
    shipment = Submission.objects.get(coc_reference="TC-COC-2026-0301")
    return submissions.accept_submission(
        actor=User.objects.get(username="demo_custodian"),
        submission_id=shipment.pk,
        snapshot_number=shipment.snapshots.get().number,
    )


def test_carrier_dispatch_of_selected_bottles_is_visible_to_client_and_custodian(
    page: Page, demo: Lab, accepted_shipment
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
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


def test_expected_receipt_reconciles_the_sample_bottles_and_keeps_the_confirmed_handover(
    page: Page, sign_in_as, accepted_shipment
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    first, second = snapshot.data["samples"][:2]
    first_code = first["containers"][0]["bottle_codes"][0]
    remaining = first["containers"][1]["bottle_codes"][0]
    second_codes = [code for group in second["containers"] for code in group["bottle_codes"]]
    actor = shipment.created_by
    device = field_devices.register_device(actor=actor, browser_id=uuid4(), name="Receipt tablet")
    carrier = "Synthetic parcel carrier"
    tracking = "000-SYN456"
    field_dispatch.record_dispatch(
        actor=actor,
        browser_id=device.browser_id,
        submission_id=shipment.pk,
        snapshot_number=snapshot.number,
        bottle_codes=[first_code, *second_codes],
        carrier=carrier,
        tracking=tracking,
        condition="Caps secure",
    )
    sign_in_as("custodian")
    page.goto(reverse("commercial:submission-detail", args=[shipment.pk]))
    receive = page.get_by_role("region", name="Receive samples")
    receipt = page.get_by_role("dialog", name="Receive sample")
    evidence = receipt.get_by_role("region", name="Carrier dispatches for this sample")
    handover = field(receipt, "Relinquished by")
    receive.get_by_role("link", name=f"Receive {first['client_sample_id']}", exact=True).click()
    expect(handover).to_have_value("")
    for value in (carrier, tracking, first_code):
        expect(evidence).to_contain_text(value)
    for code in (remaining, *second_codes):
        expect(evidence).not_to_contain_text(code)
    receipt.get_by_role("button", name="Close form", exact=True).click()

    receive.get_by_role("link", name=f"Receive {second['client_sample_id']}", exact=True).click()
    expect(handover).to_have_value(carrier)
    for code in second_codes:
        expect(evidence).to_contain_text(code)
    expect(evidence).not_to_contain_text(first_code)
    override = "Synthetic delivery driver"
    handover.fill(override)
    receipt.get_by_role("button", name="Receive sample", exact=True).click()
    expect(receipt.get_by_text("Your entries were kept", exact=False)).to_be_visible()
    expect(handover).to_have_value(override)
    inspect_shipment(receipt, relinquished_by=override)
    receipt.get_by_role("button", name="Receive sample", exact=True).click()
    expect(receipt).to_be_hidden()
    lab_sample = shipment.samples.get(pk=second["id"]).sample
    expect(receive.get_by_role("link", name=f"Received as {lab_sample.lab_id}")).to_be_visible()
    assert lab_sample.custody_events.get(kind="receipt").relinquished_by == override
    assert not page.console_errors
