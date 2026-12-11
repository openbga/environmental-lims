"""An admin turns on equipment use checks; an analyst is refused uncalibrated equipment, then
chooses it once it is calibrated and the evidence shows on the batch and the equipment record."""

import pytest
from helpers import field, pick, sign_in, sign_out
from playwright.sync_api import expect

pytestmark = pytest.mark.django_db(transaction=True)


def test_admin_turns_on_checks_and_analyst_is_refused_then_accepted(page, demo):
    from datetime import timedelta

    from django.utils import timezone

    from accounts.models import User
    from analytical import services
    from analytical.models import BatchEquipmentCheck
    from catalog.models import Method
    from laboratory import calibration, equipment

    analyst = User.objects.get(username="demo_analyst")
    reviewer = User.objects.get(username="demo_reviewer")
    asset = equipment.save_equipment(
        actor=reviewer,
        asset_id="SYN-USE-1",
        name="Synthetic use-check balance",
        equipment_type="balance",
        location="Synthetic weigh room",
    )
    batch = services.create_batch(
        actor=analyst, method=Method.objects.filter(is_active=True).first(), matrix="water"
    )

    sign_in(page, "demo_admin", demo.password)
    page.goto("/laboratory/equipment/")
    expect(page.get_by_text("Use checks on")).to_have_count(0)
    page.get_by_role("link", name="Use checks", exact=True).click()
    dialog = page.locator("#vr-form-dialog")
    expect(dialog).to_be_visible()
    field(dialog, "Check equipment when it is chosen for a batch").check()
    field(dialog, "Reason").fill("Synthetic policy: check equipment at use.")
    dialog.get_by_role("button", name="Save setting", exact=True).click()
    expect(page.get_by_text("Equipment use checks are on.")).to_be_visible()
    expect(page.get_by_text("Use checks on", exact=True)).to_be_visible()
    sign_out(page)

    sign_in(page, "demo_analyst", demo.password)
    page.goto(f"/analytical/batches/{batch.pk}/")
    page.locator("#equipment > summary").click()

    def choose_equipment():
        page.locator("#equipment").get_by_role("button", name="Save equipment").click()
        dialog = page.locator("#vr-form-dialog")
        expect(dialog).to_be_visible()
        pick(field(dialog, "Instrument or equipment"), value=str(asset.pk))
        dialog.get_by_role("button", name="Save equipment", exact=True).click()

    choose_equipment()
    expect(page.get_by_text("SYN-USE-1 has no calibration recorded.")).to_be_visible()
    assert not BatchEquipmentCheck.objects.exists()

    event = equipment.record_equipment_event(
        actor=analyst,
        equipment_id=asset.pk,
        kind="calibration",
        performed_on=timezone.localdate() - timedelta(days=1),
        performed_by=analyst,
        outcome="acceptable",
    )
    page.reload()
    page.locator("#equipment > summary").click()
    choose_equipment()
    expect(page.get_by_text("awaits acceptance")).to_be_visible()
    calibration.accept_calibration(actor=reviewer, equipment_id=asset.pk, event_id=event.pk)
    page.reload()
    page.locator("#equipment > summary").click()
    choose_equipment()
    expect(page.get_by_text("Equipment saved. It passed the use check")).to_be_visible()
    panel = page.get_by_role("region", name="Equipment use checks", exact=True)
    expect(panel).to_contain_text("SYN-USE-1")
    expect(panel).to_contain_text("No due date recorded")
    assert (
        BatchEquipmentCheck.objects.filter(batch=batch, calibration_due_on__isnull=True).count()
        == 1
    )

    page.goto(f"/laboratory/equipment/{asset.pk}/")
    use = page.get_by_role("region", name="Use in batches", exact=True)
    expect(use).to_contain_text(batch.number)
    expect(use).to_contain_text("No due date recorded")
    assert page.console_errors == []
