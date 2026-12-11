"""A failed calibration to the equipment back in service: the review of the batches that used it,
a decision on each, the closing, a later calibration accepted by someone else, and the return."""

from datetime import timedelta

import pytest
from helpers import field, pick, sign_in, sign_out
from playwright.sync_api import expect

pytestmark = pytest.mark.django_db(transaction=True)


def test_failed_calibration_review_to_return_to_service(page, demo):
    from django.utils import timezone

    from accounts.models import User
    from analytical.models import Batch
    from catalog.models import Method
    from laboratory import calibration, equipment

    analyst = User.objects.get(username="demo_analyst")
    reviewer = User.objects.get(username="demo_reviewer")
    admin = User.objects.get(username="demo_admin")
    today = timezone.localdate()
    asset = equipment.save_equipment(
        actor=reviewer,
        asset_id="SYN-REV-1",
        name="Synthetic review balance",
        equipment_type="balance",
        location="Synthetic weigh room",
    )
    good = equipment.record_equipment_event(
        actor=analyst,
        equipment_id=asset.pk,
        kind="calibration",
        performed_on=today - timedelta(days=10),
        performed_by=analyst,
        outcome="acceptable",
    )
    calibration.accept_calibration(actor=reviewer, equipment_id=asset.pk, event_id=good.pk)
    method = Method.objects.filter(is_active=True).first()
    batches = [
        Batch.objects.create(method=method, matrix="water", created_by=analyst, equipment=asset)
        for _ in range(2)
    ]
    equipment.record_equipment_event(
        actor=analyst,
        equipment_id=asset.pk,
        kind="calibration",
        performed_on=today,
        performed_by=analyst,
        outcome="not_acceptable",
    )
    review = asset.failure_reviews.get()
    assert review.items.count() == 2

    sign_in(page, "demo_reviewer", demo.password)
    page.goto(f"/laboratory/equipment/{asset.pk}/")
    expect(page.get_by_text("Failure review open", exact=True)).to_be_visible()
    expect(page.get_by_text("Cannot return to service yet")).to_be_visible()
    page.get_by_role("link", name="Review the batches").click()
    expect(page.get_by_role("heading", name="Failure review SYN-REV-1")).to_be_visible()
    expect(page.get_by_text("Needs a decision")).to_have_count(2)

    # closing is refused while batches need a decision
    page.get_by_role("link", name="Close review").first.click()
    dialog = page.locator("#vr-form-dialog")
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name="Close review", exact=True).click()
    expect(dialog.get_by_text("2 items still need a decision")).to_be_visible()
    dialog.get_by_role("button", name="Close form").click()
    expect(dialog).to_be_hidden()

    for batch in batches:
        page.get_by_role("link", name=f"Decide {batch.number}").click()
        dialog = page.locator("#vr-form-dialog")
        expect(dialog).to_be_visible()
        pick(field(dialog, "Decision"), value="not_affected")
        field(dialog, "Reason").fill("Data checked against the control standard.")
        dialog.get_by_role("button", name="Record decision", exact=True).click()
        expect(page.get_by_text(f"Decision recorded for {batch.number}.")).to_be_visible()
    expect(page.get_by_text("Needs a decision")).to_have_count(0)
    page.get_by_role("link", name="Close review").first.click()
    dialog = page.locator("#vr-form-dialog")
    field(dialog, "Note").fill("Both batches unaffected.")
    dialog.get_by_role("button", name="Close review", exact=True).click()
    expect(page.get_by_text("Review closed.")).to_be_visible()

    # the review is closed, but the latest calibration failed: the status stays refused
    page.goto(f"/laboratory/equipment/{asset.pk}/status/")
    dialog = page.locator("#vr-form-dialog")
    expect(dialog).to_be_visible()
    pick(field(dialog, "Status"), value="in_service")
    field(dialog, "Reason").fill("Repaired.")
    dialog.get_by_role("button", name="Change status", exact=True).click()
    expect(dialog.get_by_text("has not been followed by a passing calibration")).to_be_visible()
    page.goto("/laboratory/equipment/")  # leave the refused form
    sign_out(page)

    # a later passing calibration is accepted by someone other than who recorded it
    later = equipment.record_equipment_event(
        actor=analyst,
        equipment_id=asset.pk,
        kind="calibration",
        performed_on=today,
        performed_by=analyst,
        outcome="acceptable",
    )
    sign_in(page, "demo_admin", demo.password)
    page.goto(f"/laboratory/equipment/{asset.pk}/")
    expect(page.get_by_text("Awaiting acceptance")).to_be_visible()
    page.get_by_role("link", name="Accept").first.click()
    dialog = page.locator("#vr-form-dialog")
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name="Accept calibration", exact=True).click()
    expect(page.get_by_text("Calibration accepted.")).to_be_visible()
    later.refresh_from_db()
    assert later.acceptance.accepted_by_id == admin.pk
    sign_out(page)

    sign_in(page, "demo_reviewer", demo.password)
    page.goto(f"/laboratory/equipment/{asset.pk}/status/")
    dialog = page.locator("#vr-form-dialog")
    pick(field(dialog, "Status"), value="in_service")
    field(dialog, "Reason").fill("Review closed and the new calibration accepted.")
    dialog.get_by_role("button", name="Change status", exact=True).click()
    expect(page.get_by_text("Status changed.")).to_be_visible()
    expect(page.get_by_text("In service", exact=True).first).to_be_visible()
    # the two refused forms answer 422 by design; nothing else may be logged
    assert [e for e in page.console_errors if "422" not in e] == []
