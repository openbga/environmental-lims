import re
from datetime import UTC, datetime
from urllib.parse import parse_qs

import pytest
from conftest import Lab
from django.core.management import call_command
from django.urls import reverse
from helpers import field, pdf_text, pick, save_download, sign_out
from playwright.sync_api import Page, expect
from test_documentation import open_help
from test_field_collection import open_planned_samples, save_collection_on_device

from commercial import submissions
from commercial.labels import planned_labels
from commercial.models import FieldCollectionDelivery, Submission
from commercial.pricing import test_label as requested_test_label

pytestmark = pytest.mark.django_db(transaction=True)


def test_review_the_loaded_draft_without_network_or_sending(page: Page, demo: Lab):
    call_command("seed_commercial_demo", verbosity=0)
    shipment = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    planned = shipment.samples.get(client_sample_id="TC-OF001-PLAN")
    tests = list(planned.tests.all())
    containers = list(planned.containers.values("description", "preservation", "quantity"))
    collected = submissions.save_sample(
        actor=shipment.created_by,
        submission_id=shipment.pk,
        expected_revision=shipment.revision,
        client_sample_id="TC-OF002-COLLECTED",
        matrix=planned.matrix,
        collection_type="grab",
        collected_at=datetime(2025, 1, 6, 17, 15, tzinfo=UTC),
        collector_name="Synthetic Portal Sampler",
        collection_location="Synthetic portal outfall",
        field_notes="Synthetic notes from the saved collection",
        tests=tests,
        containers=containers,
    )
    shipment.refresh_from_db()
    incomplete = submissions.save_sample(
        actor=shipment.created_by,
        submission_id=shipment.pk,
        expected_revision=shipment.revision,
        client_sample_id="TC-OF003-NO-TESTS",
        matrix=planned.matrix,
        collection_type="grab",
        collection_location="Synthetic planned outfall without tests",
        tests=tests,
        containers=containers,
    )
    incomplete.tests.clear()  # A draft saved before tests became required.
    shipment.refresh_from_db()
    revision = shipment.revision
    bottle = next(
        label for label in planned_labels(shipment) if label.sample_id == planned.client_sample_id
    )
    sample_ids = list(
        shipment.samples.order_by("position", "pk").values_list("client_sample_id", flat=True)
    )
    open_planned_samples(page, demo)
    page.goto(reverse("client_commercial:submission-detail", args=[shipment.pk]))
    page.get_by_role("link", name="Prepare shipment for offline use", exact=True).click()
    prepare_url = page.url
    summary = page.locator("summary").filter(has_text="Prepared shipment declaration")
    declaration = summary.locator("..")
    expect(summary).to_be_visible()
    expect(declaration.get_by_role("heading", name=collected.client_sample_id)).to_be_hidden()
    outstanding = page.get_by_role("table", name="Uncollected samples")
    expect(outstanding.get_by_text(collected.client_sample_id, exact=True)).to_have_count(0)
    expect(outstanding.get_by_text("No tests requested", exact=True)).to_be_visible()

    open_help(page)
    help_drawer = page.locator("#vr-documentation")
    expect(help_drawer).to_contain_text("Prepared shipment declaration")
    help_drawer.get_by_role("button", name="Close documentation", exact=True).click()
    page.get_by_role("button", name="Prepare shipment for offline use", exact=True).click()
    expect(outstanding.get_by_text("Ready offline", exact=True)).to_be_visible()

    page.context.set_offline(True)
    page.wait_for_function("!navigator.onLine")
    requests = []
    page.on("request", lambda request: requests.append((request.method, request.url)))
    outstanding.get_by_role("link", name=planned.client_sample_id, exact=True).click()
    dialog = page.get_by_role("dialog", name="Record collection")
    unsent_location = "Synthetic outfall saved on this device only"
    field(dialog, "Collection location").fill(unsent_location)
    save_collection_on_device(dialog)
    dialog.get_by_role("button", name="Close form", exact=True).click()

    summary.press("Enter")
    expect(summary).to_be_focused()
    revision_fact = declaration.get_by_text("Draft revision", exact=True)
    expect(revision_fact.locator("xpath=following-sibling::dd")).to_have_text(str(revision))
    loaded = declaration.get_by_text("Loaded", exact=True).locator(
        "xpath=following-sibling::dd/time"
    )
    expect(loaded).to_have_attribute("datetime", re.compile(r"^\d{4}-\d\d-\d\dT"))
    expect(loaded).to_be_visible()
    expect(declaration).to_contain_text(re.compile(r"unsent", re.I))
    for value in (shipment.carrier, shipment.special_instructions, collected.field_notes):
        expect(declaration.get_by_text(value, exact=True)).to_be_visible()
    expect(declaration.get_by_role("heading", level=4)).to_have_text(sample_ids)
    expect(declaration.get_by_text("Not collected yet", exact=True)).to_have_count(2)
    expect(declaration.get_by_text("None requested", exact=True)).to_be_visible()
    requested_test = declaration.get_by_text(requested_test_label(tests[0]), exact=True)
    expect(requested_test.first).to_be_visible()
    expect(declaration).to_contain_text(bottle.code)
    expect(declaration).not_to_contain_text(unsent_location)
    expect(declaration.locator("a[href], button, input, select, textarea, form")).to_have_count(0)
    expect(page.get_by_role("link", name="Review shipment", exact=True)).to_be_disabled()
    expect(page).to_have_url(prepare_url)
    assert requests == []
    shipment.refresh_from_db()
    assert shipment.revision == revision
    assert shipment.status == Submission.Status.DRAFT
    assert not shipment.snapshots.exists()
    assert not FieldCollectionDelivery.objects.exists()

    page.context.set_offline(False)
    page.get_by_role("link", name="Review shipment", exact=True).click()
    expect(page.get_by_role("heading", name="Review shipment", level=1)).to_be_visible()
    expect(page.get_by_role("region", name="Samples").get_by_role("heading", level=3)).to_have_text(
        sample_ids
    )
    expect(page.get_by_role("button", name="Submit to laboratory", exact=True)).to_be_disabled()


def test_leaving_the_page_and_signing_out_discards_the_declaration(page: Page, demo: Lab):
    call_command("seed_commercial_demo", verbosity=0)
    shipment = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    open_planned_samples(page, demo)
    prepare_path = reverse("field:prepare-shipment", args=[shipment.pk])
    page.goto(prepare_path)
    summary = page.locator("summary").filter(has_text="Prepared shipment declaration")
    sample = summary.locator("..").get_by_role("heading", name="TC-OF001-PLAN", exact=True)
    summary.click()
    expect(sample).to_be_visible()

    # Carry the DOM observation to the next page even when Chromium reloads on Back.
    summary.evaluate(
        """summary => {
          const declaration = summary.closest("details");
          window.addEventListener("pagehide", () => {
            sessionStorage.setItem("e2e-declaration-discarded", String(!declaration.isConnected));
          }, { once: true });
        }"""
    )
    page.get_by_role("link", name="Review shipment", exact=True).click()
    expect(page.get_by_role("heading", name="Review shipment", level=1)).to_be_visible()
    assert page.evaluate("sessionStorage.getItem('e2e-declaration-discarded')") == "true"

    page.goto(prepare_path)
    summary.click()
    expect(sample).to_be_visible()
    other_tab = page.context.new_page()
    other_tab.goto(reverse("field:device"))
    sign_out(other_tab, "^demo_client")
    expect(summary).to_have_count(0)
    expect(sample).to_have_count(0)
    declaration_status = page.locator("[data-field-shipment-declaration]").get_by_role("status")
    expect(declaration_status).to_contain_text("This browser registration could not be verified.")
    other_tab.close()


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
    expect(page.get_by_text("Reconnect to review the latest draft.", exact=True)).to_be_visible()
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
