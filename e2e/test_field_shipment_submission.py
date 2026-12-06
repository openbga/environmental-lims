import re
from urllib.parse import parse_qs

import pytest
from conftest import Lab
from django.core.management import call_command
from django.urls import reverse
from helpers import field, pdf_text, pick, save_download
from playwright.sync_api import Page, expect
from test_field_collection import open_planned_samples, save_collection_on_device

from commercial.models import FieldCollectionDelivery, Submission

pytestmark = pytest.mark.django_db(transaction=True)


def test_saved_collection_then_review_and_send_the_whole_shipment(
    page: Page, demo: Lab, live_server, tmp_path
):
    call_command("seed_commercial_demo", verbosity=0)
    shipment = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    field_sample = shipment.samples.get(client_sample_id="TC-OF001-PLAN")
    sample_ids = list(shipment.samples.values_list("client_sample_id", flat=True))
    detail_url = reverse("client_commercial:submission-detail", args=[shipment.pk])
    prepare_url = reverse("field:prepare-shipment", args=[shipment.pk])
    review_url = reverse("field:review-shipment", args=[shipment.pk])

    open_planned_samples(page, demo)
    page.goto(detail_url)
    page.get_by_role("link", name="Prepare shipment for offline use", exact=True).click()
    page.get_by_role("link", name="Review shipment", exact=True).click()
    expect(page.get_by_role("heading", name="Review shipment", level=1)).to_be_visible()
    expect(page.get_by_role("button", name="Submit to laboratory", exact=True)).to_be_disabled()
    for sample_id in sample_ids:
        expect(page.get_by_role("heading", name=sample_id, exact=True)).to_be_visible()
    expect(page.get_by_role("alert").filter(has_text="Submission blocked")).to_contain_text(
        field_sample.client_sample_id
    )

    page.goto(prepare_url)
    page.get_by_role("button", name="Prepare shipment for offline use", exact=True).click()
    expect(page.get_by_text("Ready offline", exact=True)).to_be_visible()
    page.context.set_offline(True)
    page.wait_for_function("!navigator.onLine")
    review_link = page.get_by_role("link", name="Review shipment", exact=True)
    expect(review_link).to_be_disabled()
    expect(page.get_by_text("Reconnect to review this shipment.")).to_be_visible()
    review_link.press("Enter")
    expect(page).to_have_url(re.compile(f"{re.escape(prepare_url)}$"))
    expect(page.get_by_text("Ready offline", exact=True)).to_be_visible()
    page.get_by_role("link", name=field_sample.client_sample_id, exact=True).click()
    dialog = page.get_by_role("dialog", name="Record collection")
    pick(field(dialog, "Collection time zone"), "America/Los_Angeles")
    field(dialog, "Collected at").fill("2025-01-06T09:15")
    field(dialog, "Collector").fill("Synthetic Field Sampler")
    field(dialog, "Collection location").fill("Synthetic Outfall 009")
    save_collection_on_device(dialog)
    assert not FieldCollectionDelivery.objects.exists()
    assert not shipment.snapshots.exists()

    page.context.set_offline(False)
    dialog.get_by_role("button", name="Close form", exact=True).click()
    expect(review_link).to_be_enabled()
    review_link.click()
    expect(page).to_have_url(re.compile(f"{re.escape(review_url)}$"))
    expect(page.get_by_role("button", name="Submit to laboratory", exact=True)).to_be_disabled()
    page.goto(reverse("field:device"))
    saved = page.get_by_role("region", name="Saved collections")
    saved.get_by_role("link", name=field_sample.client_sample_id, exact=True).click()
    dialog.get_by_role("button", name="Send saved collection", exact=True).click()
    expect(page.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    shipment.refresh_from_db()
    assert shipment.status == Submission.Status.DRAFT
    assert not shipment.snapshots.exists()

    # The final review and its action are normal online navigation and form submission.
    context = page.context.browser.new_context(
        base_url=live_server.url,
        storage_state=page.context.storage_state(),
        java_script_enabled=False,
    )
    try:
        review = context.new_page()
        review.goto(detail_url)
        review.get_by_role("link", name="Review shipment", exact=True).click()
        expect(review).to_have_url(re.compile(f"{re.escape(review_url)}$"))
        expect(review.get_by_role("region", name="Samples")).to_contain_text(
            "2025-01-06 09:15 UTC-08:00"
        )
        expect(review.get_by_text("Synthetic Field Sampler", exact=True)).to_be_visible()
        expect(review.get_by_text("Synthetic Outfall 009", exact=True)).to_be_visible()
        expect(review.get_by_text("America/Los_Angeles", exact=True)).to_be_visible()
        assert not shipment.snapshots.exists()

        action = review.get_by_role("button", name="Submit to laboratory", exact=True)
        with review.expect_request(
            lambda request: request.method == "POST" and request.url.endswith(review_url)
        ) as sent:
            action.press("Enter")
        payload = parse_qs(sent.value.post_data)
        assert payload["expected_revision"] == [str(shipment.revision)]
        assert payload["csrfmiddlewaretoken"]
        expect(review).to_have_url(re.compile(f"{re.escape(detail_url)}$"))
        expect(review.get_by_text("Shipment submitted for laboratory review.")).to_be_visible()
        paper = review.get_by_role("link", name=re.compile("^Download paper custody sheet"))
        pdf = tmp_path / "shipment-custody-sheet.pdf"
        assert save_download(review, paper.click, pdf).startswith(b"%PDF-")
        paper_text = " ".join(pdf_text(pdf).split())
        for text in [
            shipment.coc_reference,
            *sample_ids,
            "America/Los_Angeles",
            "2025-01-06 09:15:00-08:00",
        ]:
            assert text in paper_text
    finally:
        context.close()

    shipment.refresh_from_db()
    assert shipment.status == Submission.Status.SUBMITTED
    assert shipment.order_id is None
    assert shipment.snapshots.count() == 1
    assert not page.console_errors
