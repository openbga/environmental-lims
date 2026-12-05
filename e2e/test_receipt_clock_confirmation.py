"""An intake custodian confirms a field sample’s collection time before receiving it."""

import re

import pytest
from conftest import Lab
from django.core.management import call_command
from django.urls import reverse
from helpers import field, pick, sign_in, sign_out
from playwright.sync_api import Page, expect
from test_commercial_intake import inspect_shipment
from test_field_collection import open_planned_samples

from commercial.models import Submission
from core.models import AuditEvent
from receipt.models import Sample

pytestmark = pytest.mark.django_db(transaction=True)


def test_receipt_requires_explicit_confirmation_of_a_collection_with_clock_skew(
    page: Page, demo: Lab
):
    call_command("seed_commercial_demo", verbosity=0)
    submission = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    declared = submission.samples.get(client_sample_id="TC-OF001-PLAN")
    entered_time = "2025-01-15 08:45"

    open_planned_samples(page, demo)
    page.get_by_role("link", name=declared.client_sample_id, exact=True).click()
    dialog = page.get_by_role("dialog", name="Record collection")
    expect(dialog).to_be_visible()
    pick(field(dialog, "Collection time zone"), "America/New_York")
    field(dialog, "Collected at").fill(entered_time)

    # Advance the wall clock by seven minutes while the monotonic timer measures actual transit.
    page.evaluate("""() => {
        const actualNow = Date.now.bind(Date);
        Date.now = () => actualNow() + 420_000;
    }""")
    dialog.get_by_role("button", name="Check device clock", exact=True).click()
    expect(dialog.locator("[data-field-collection-clock-reading]")).to_contain_text(
        "ahead of the laboratory server"
    )
    dialog.get_by_role("button", name="Record collection", exact=True).click()
    expect(page.get_by_text("Collection recorded.", exact=True)).to_be_visible()

    declared.refresh_from_db()
    collection_event = AuditEvent.objects.get(
        object_id=str(submission.pk),
        action="submission.sample_collected",
        after__sample_id=declared.pk,
    )
    clock = collection_event.after["collection_clock_check"]
    assert 300_000 < clock["low_ms"] <= clock["high_ms"]

    page.goto(reverse("client_commercial:submission-detail", args=[submission.pk]))
    page.get_by_role("button", name="Submit to laboratory").click()
    expect(page.get_by_text("Submitted. The laboratory will review it")).to_be_visible()
    sign_out(page, "^demo_client")

    sign_in(page, "demo_custodian", demo.password)
    detail = reverse("commercial:submission-detail", args=[submission.pk])
    page.goto(detail)
    page.get_by_role("button", name="Accept into intake").click()
    expect(page.get_by_text("Accepted into intake.")).to_be_visible()
    receive_link = page.get_by_role("link", name=f"Receive {declared.client_sample_id}", exact=True)
    receipt_url = receive_link.get_attribute("href")
    receive_link.click()
    receipt_dialog = page.get_by_role("dialog", name="Receive sample")
    warning = receipt_dialog.get_by_role("alert").filter(
        has_text="Collection device clock outside the limit"
    )
    expect(
        warning.get_by_text("Collection device clock outside the limit", exact=True)
    ).to_be_visible()
    expect(warning.get_by_text("Checked at (UTC)", exact=True)).to_be_visible()
    expect(warning.get_by_text("Lab clock difference limit", exact=True)).to_be_visible()
    estimate = f"{clock['low_ms']:,} to {clock['high_ms']:,} ms ahead of the laboratory server"
    expect(warning.get_by_text(estimate, exact=True)).to_be_visible()

    confirmation = receipt_dialog.get_by_role(
        "checkbox", name="I checked the collection time against the field record"
    )
    expect(confirmation).not_to_be_checked()
    receipt_dialog.get_by_role("button", name="Help", exact=True).press("Enter")
    help_drawer = page.get_by_role("complementary", name="Page documentation")
    expect(
        help_drawer.get_by_text(
            "Check a collection time when the field device clock was outside the limit"
        )
    ).to_be_visible()
    page.keyboard.press("Escape")
    expect(help_drawer).to_be_hidden()
    collected = field(receipt_dialog, "Collected / composite ended at")
    expect(collected).to_have_value(entered_time)
    inspect_shipment(receipt_dialog)

    receive = receipt_dialog.get_by_role("button", name="Receive sample", exact=True)
    with page.expect_response(
        lambda response: response.request.method == "POST" and response.url.endswith(receipt_url)
    ) as attempted:
        receive.click()
    assert attempted.value.ok
    expect(
        receipt_dialog.get_by_text("Confirm the collection time against the field record.")
    ).to_be_visible()
    expect(confirmation).to_have_attribute("aria-invalid", "true")
    expect(confirmation).not_to_be_checked()
    expect(collected).to_have_value(entered_time)
    expect(field(receipt_dialog, "Cooler temperature")).to_have_value("3.900")
    assert not Sample.objects.filter(order__coc_reference=submission.coc_reference).exists()
    receipt_events = AuditEvent.objects.filter(
        object_id=str(submission.pk), action="submission.sample_received"
    )
    assert not receipt_events.exists()

    confirmation.check()
    receive.click()
    expect(receipt_dialog).to_be_hidden()
    expect(page).to_have_url(re.compile(f"{re.escape(detail)}$"))
    declared.refresh_from_db()
    received = declared.sample
    expect(page.get_by_role("link", name=f"Received as {received.lab_id}")).to_be_visible()
    assert received.collected_at == declared.collected_at
    assert received.custody_events.count() == 1
    assert receipt_events.get().actor.username == "demo_custodian"

    history = page.get_by_role("region", name="History")
    entry = history.get_by_text("Submission sample received", exact=True).locator(
        "xpath=ancestor::li[1]"
    )
    confirmation_history = entry.get_by_text("Collection time confirmed", exact=True)
    expect(confirmation_history).to_be_visible()
    expect(entry.get_by_text(estimate, exact=True)).to_be_visible()
    expect(entry).to_contain_text(received.lab_id)
    expect(entry).to_contain_text("Received against submitted version 1")
    assert not page.console_errors
