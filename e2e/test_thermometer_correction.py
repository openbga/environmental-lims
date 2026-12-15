"""A thermometer's calibration correction applied at receipt (#231), in the browser.

An analyst records a calibration of a register thermometer with a +0.4 °C correction, and a
reviewer accepts it. A custodian then receives a sample read at 7.8 °C with that thermometer: the
sample keeps 7.8 as read and the corrected 8.2, and the preservation screen judges 8.2 outside the
2 to 8 °C range. The range is the demo seed's synthetic rule, not method guidance.
"""

import re

import pytest
from helpers import choose, choose_test, field, local_input, pick, sign_in, sign_out
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.django_db(transaction=True)

THERMOMETER = "SYN-E2E-TH Synthetic receipt thermometer"


def test_an_accepted_correction_is_applied_at_receipt_and_judged(page: Page, demo):
    from datetime import timedelta
    from decimal import Decimal

    from accounts.models import User
    from analytical.models import PreservationRule
    from catalog.models import TestDefinition
    from laboratory import equipment
    from receipt.models import Sample

    asset = equipment.save_equipment(
        actor=User.objects.get(username="demo_reviewer"),
        asset_id="SYN-E2E-TH",
        name="Synthetic receipt thermometer",
        equipment_type="Thermometer",
        location="Sample receiving",
    )
    for definition in TestDefinition.objects.filter(
        analyte__name="Lead", matrix="water", is_active=True
    ):
        rule, _ = PreservationRule.objects.get_or_create(
            definition=definition,
            defaults={
                "temperature_mode": "range",
                "lower": Decimal("2"),
                "upper": Decimal("8"),
                "basis": "SYNTHETIC E2E: 2 to 8 °C range; not method guidance.",
            },
        )
        assert (rule.temperature_mode, rule.upper) == ("range", Decimal("8"))

    # The analyst records the calibration with its correction.
    sign_in(page, "demo_analyst", demo.password)
    page.goto(f"/laboratory/equipment/{asset.pk}/")
    page.get_by_role("link", name="Record calibration").click()
    field(page, "Performed by (outside provider)").fill("Synthetic Calibration Services")
    field(page, "Reference").fill("SYN-CERT-E2E")
    field(page, "Thermometer correction").fill("0.4")
    page.get_by_role("button", name="Record calibration", exact=True).click()
    expect(page.get_by_text("Event recorded.")).to_be_visible()
    sign_out(page)

    # Someone else accepts it; only then does its correction apply at receipt.
    sign_in(page, "demo_reviewer", demo.password)
    page.goto(f"/laboratory/equipment/{asset.pk}/")
    page.get_by_role("link", name="Accept").first.click()
    dialog = page.locator("#vr-form-dialog")
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name="Accept calibration", exact=True).click()
    expect(page.get_by_text("Calibration accepted.")).to_be_visible()
    expect(page.get_by_text(re.compile(r"Correction at receipt\s*\+0\.4 °C"))).to_be_visible()
    sign_out(page)

    # The custodian receives a sample read at 7.8 °C with that thermometer.
    sign_in(page, "demo_custodian", demo.password)
    page.get_by_role("link", name="Receive samples").click()
    pick(field(page, "Project"), label="Example Utilities / Test Creek Outfall 001")
    field(page, "Chain of custody reference").fill("E2E-COC-TH-231")
    page.get_by_role("button", name="Create chain of custody").click()
    page.get_by_role("link", name="Receive first sample").click()
    field(page, "Client sample ID").fill("E2E-TH-1")
    pick(field(page, "Matrix"), label="Water")
    field(page, "Collected / composite ended at").fill(local_input(timedelta(hours=-3)))
    field(page, "Collector name").fill("Synthetic Collector")
    field(page, "Collection location").fill("Synthetic Test Creek, north bank")
    field(page, "Received at").fill(local_input(timedelta(minutes=-20)))
    field(page, "Relinquished by").fill("Example Courier")
    field(page, "Cooler temperature").fill("7.8")
    pick(field(page, "Thermometer from the register"), label=THERMOMETER)
    pick(field(page, "Coolant on arrival"), label="Wet ice")
    choose(field(page, "Custody seal"), "Intact")
    choose(field(page, "Preservation check"), "Checked on receipt")
    field(page, "Storage location").fill("Receipt bench")
    choose_test(page, "Lead")
    container = page.get_by_role("group", name="Container 1", exact=True)
    choose(field(container, "Container type"), "500 mL HDPE bottle")
    choose(field(container, "Condition at receipt"), "Intact")
    page.get_by_role("button", name="Receive sample").click()
    expect(page.get_by_role("status").or_(page.get_by_role("alert")).first).to_contain_text(
        re.compile(r"Received VR-\d+")
    )

    sample = Sample.objects.get(client_sample_id="E2E-TH-1")
    assert (sample.cooler_temperature_original, sample.corrected_temperature) == (
        "7.8",
        Decimal("8.2"),
    )
    page.goto(f"/samples/{sample.pk}/")
    body = page.locator("main")
    expect(body).to_contain_text("7.8 °C as read")
    expect(body).to_contain_text(re.compile(r"Corrected temperature\s*8\.2 °C"))
    expect(body).to_contain_text("+0.4 °C")
    expect(body).to_contain_text("Outside configured temperature range")

    test = sample.requested_tests.get()
    page.goto(f"/analytical/preservation/{test.pk}/")
    findings = page.get_by_role("region", name="Current findings")
    expect(findings).to_contain_text("Outside configured temperature range")
    expect(findings).to_contain_text(re.compile(r"Recorded cooler temperature\s*7\.8 °C as read"))
    expect(findings).to_contain_text(re.compile(r"Corrected temperature \(judged\)\s*8\.2 °C"))
    assert page.console_errors == []
