"""A client records an actual collection on the original portal draft from a field browser."""

import re
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs
from uuid import UUID

import pytest
from conftest import Lab
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone
from helpers import (
    field,
    local_input,
    pdf_text,
    pick,
    save_download,
    sign_in,
    sign_out,
)
from playwright.sync_api import Page, Playwright, Route, expect

from commercial import submissions
from commercial.models import FieldCollectionDelivery, Submission
from core.models import AuditEvent

pytestmark = pytest.mark.django_db(transaction=True)


def open_planned_samples(page: Page, demo: Lab):
    sign_in(page, "demo_client", demo.password)
    page.get_by_role("navigation", name="Portal").get_by_role("link", name="Submissions").click()
    page.get_by_role("link", name="Field device", exact=True).click()
    field(page, "Device name").fill("Creek crew tablet")
    page.get_by_role("button", name="Register this browser").click()
    expect(page.locator(".vr-page-meta .vr-status")).to_have_text("Active")
    page.get_by_role("link", name="Planned samples", exact=True).click()
    expect(page.get_by_role("heading", name="Planned samples", level=1)).to_be_visible()


def test_record_collection_on_the_existing_portal_draft(page: Page, demo: Lab, tmp_path):
    call_command("seed_commercial_demo", verbosity=0)
    submission = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    sample = submission.samples.get(client_sample_id="TC-OF001-PLAN")
    tests = list(sample.tests.select_related("analyte", "method"))
    containers = [
        {"description": "250 mL HDPE", "preservation": "HNO3 to pH < 2", "quantity": 2},
        {"description": "500 mL glass", "preservation": "", "quantity": 1},
    ]
    field_notes = "Use the marked access point.\nMeet the site contact at the gate."
    submissions.save_sample(
        actor=submission.created_by,
        submission_id=submission.pk,
        expected_revision=submission.revision,
        sample_id=sample.pk,
        tests=tests,
        containers=containers,
        client_sample_id=sample.client_sample_id,
        matrix=sample.matrix,
        collection_type="composite",
        planned_collection_on=sample.planned_collection_on,
        collector_name=sample.collector_name,
        collection_location=sample.collection_location,
        field_notes=field_notes,
    )
    planned_url = reverse("field:planned-samples")
    collect_url = reverse("field:collect-sample", args=[submission.pk, sample.pk])
    sample_url = reverse("client_commercial:sample-edit", args=[submission.pk, sample.pk])

    open_planned_samples(page, demo)
    row = page.get_by_role("row").filter(has_text=sample.client_sample_id)
    expect(row).to_contain_text(submission.coc_reference)
    submission_link = row.get_by_role("link", name=submission.number, exact=True)
    submission_url = submission_link.get_attribute("href")
    sample_link = row.get_by_role("link", name=sample.client_sample_id, exact=True)
    expect(sample_link).to_have_attribute("href", collect_url)
    sample_link.click()

    dialog = page.get_by_role("dialog", name="Record collection")
    expect(dialog).to_be_visible()
    plan = dialog.get_by_role("region", name="Collection plan")
    expect(plan).to_be_visible()
    expect(plan.get_by_text("Field notes", exact=True)).to_be_visible()
    for line in field_notes.splitlines():
        expect(plan).to_contain_text(line)
    for test in tests:
        expect(plan).to_contain_text(test.analyte.name)
        expect(plan).to_contain_text(test.method.code)
    recorded_preservation = plan.get_by_role("row").filter(has_text="250 mL HDPE")
    expect(recorded_preservation.get_by_role("cell", name="2", exact=True)).to_be_visible()
    expect(recorded_preservation).to_contain_text("HNO3 to pH < 2")
    unspecified_preservation = plan.get_by_role("row").filter(has_text="500 mL glass")
    expect(unspecified_preservation).to_contain_text("Preservative not stated")
    expect(plan.get_by_text("1 L amber glass", exact=True)).to_have_count(0)

    collection_zone = "America/Los_Angeles"
    started_at = datetime(2024, 11, 3, 8, 15, tzinfo=UTC)
    collected_at = datetime(2024, 11, 3, 9, 45, tzinfo=UTC)
    collector = "Example Field Sampler"
    location = "Synthetic Test Creek outfall 002"
    page.clock.set_fixed_time(datetime(2025, 1, 15, 7, 10, tzinfo=UTC))
    pick(field(dialog, "Collection time zone"), collection_zone)
    expect(dialog.get_by_text("Collection site time, currently PST", exact=False)).to_have_count(2)
    collected_field = field(dialog, "Collected at")
    collected_field.press("Alt+ArrowDown")
    calendar = dialog.get_by_role("dialog", name="Choose a date and time")
    calendar.get_by_role("button", name="Now", exact=True).click()
    expect(collected_field).to_have_value("2025-01-14 23:10")
    field(dialog, "Collection started at").fill("2024-11-03T01:15")
    collected_field.fill("2024-11-03T01:45")
    field(dialog, "Collector").fill(collector)
    field(dialog, "Collection location").fill(location)
    record = dialog.get_by_role("button", name="Record collection", exact=True)
    record.click()
    dialog.get_by_role("group", name="Collection start occurrence").get_by_role(
        "radio", name="First occurrence (PDT, UTC-07:00)"
    ).check()
    dialog.get_by_role("group", name="Collected time occurrence").get_by_role(
        "radio", name="Second occurrence (PST, UTC-08:00)"
    ).check()
    record.click()
    expect(dialog).to_be_hidden()
    expect(page.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    expect(page).to_have_url(re.compile(f"{re.escape(planned_url)}$"))
    expect(row).to_have_count(0)

    page.goto(submission_url)
    expect(page.get_by_role("heading", name=submission.number, level=1)).to_be_visible()
    expect(page.locator(".vr-page-meta .vr-status")).to_have_text("Draft")
    expect(row.get_by_role("link", name=sample.client_sample_id, exact=True)).to_have_attribute(
        "href", sample_url
    )
    expect(row).to_contain_text(timezone.localtime(collected_at).strftime("%Y-%m-%d %H:%M"))
    expect(row).to_contain_text(collector)
    expect(row).to_contain_text(location)
    assert set(sample.tests.all()) == set(tests)
    assert list(sample.containers.order_by("pk").values(*containers[0])) == containers
    sample.refresh_from_db(fields=["field_notes", "collection_started_at", "collected_at"])
    assert sample.field_notes == field_notes
    assert sample.collection_started_at == started_at
    assert sample.collected_at == collected_at
    event = AuditEvent.objects.get(
        action="submission.sample_collected", object_id=str(submission.pk)
    )
    assert event.after["time_zone"] == collection_zone
    assert event.after["collection_started_at"] == started_at.isoformat()
    assert event.after["collected_at"] == collected_at.isoformat()

    page.get_by_role("button", name="Submit to laboratory").click()
    expect(page.get_by_text("Submitted. The laboratory will review it")).to_be_visible()
    paper_path = tmp_path / "portal-paper-custody.pdf"
    portal_link = page.get_by_role("link", name="Download paper custody sheet for version 1")
    assert save_download(page, portal_link.click, paper_path).startswith(b"%PDF-")
    text = " ".join(pdf_text(paper_path).split())
    assert collection_zone in text
    assert "2024-11-03 01:15:00-07:00" in text
    assert "2024-11-03 01:45:00-08:00" in text
    sign_out(page, "^demo_client")

    sign_in(page, "demo_custodian", demo.password)
    page.goto(reverse("commercial:submission-detail", args=[submission.pk]))
    expect(page.get_by_role("heading", name="Submitted version 1")).to_be_visible()
    declared = (
        page.get_by_role("region", name="Declared samples")
        .get_by_role("row")
        .filter(has_text=sample.client_sample_id)
    )
    expect(declared).to_contain_text(collection_zone)
    expect(declared).to_contain_text(re.compile(r"2024-11-03 01:15[^→]*-07:00"))
    expect(declared).to_contain_text(re.compile(r"2024-11-03 01:45.*-08:00"))
    staff_link = page.get_by_role("link", name="Download paper custody sheet", exact=True)
    staff_paper_path = tmp_path / "staff-paper-custody.pdf"
    assert save_download(page, staff_link.click, staff_paper_path).startswith(b"%PDF-")
    assert " ".join(pdf_text(staff_paper_path).split()) == text

    page.get_by_role("button", name="Accept into intake").click()
    page.get_by_role("link", name=f"Receive {sample.client_sample_id}", exact=True).click()
    for label, instant in (
        ("Composite started at", started_at),
        ("Collected / composite ended at", collected_at),
    ):
        control = field(page, label)
        lab_time = timezone.localtime(instant)
        expect(control).to_have_value(lab_time.strftime("%Y-%m-%d %H:%M"))
        expect(
            page.get_by_text(f"Declared {lab_time.isoformat(sep=' ')}.", exact=False)
        ).to_be_visible()
    assert not page.console_errors


def test_record_collection_requires_requested_tests(page: Page, demo: Lab):
    call_command("seed_commercial_demo", verbosity=0)
    submission = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    sample = submission.samples.get(client_sample_id="TC-OF001-PLAN")
    sample.tests.clear()  # Legacy plan created without requested tests.
    sample_url = reverse("client_commercial:sample-edit", args=[submission.pk, sample.pk])

    open_planned_samples(page, demo)
    page.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    dialog = page.get_by_role("dialog", name="Record collection")
    expect(dialog).to_be_visible()
    expect(dialog.get_by_role("button", name="Record collection", exact=True)).to_have_count(0)
    edit_sample = dialog.get_by_role("link", name="Edit sample", exact=True)
    expect(edit_sample).to_have_attribute("href", re.compile(f"{re.escape(sample_url)}$"))
    edit_sample.click()
    expect(page.get_by_role("dialog", name=f"Edit {sample.client_sample_id}")).to_be_visible()
    sample.refresh_from_db()
    assert sample.collected_at is None
    assert not page.console_errors


@pytest.mark.parametrize(
    ("gateway_timeout", "change_location"),
    [(False, False), (False, True), (True, False)],
    ids=["replay-after-disconnect", "conflict-after-disconnect", "replay-after-gateway-timeout"],
)
def test_record_collection_after_lost_confirmation(
    page: Page, playwright: Playwright, demo: Lab, gateway_timeout, change_location
):
    call_command("seed_commercial_demo", verbosity=0)
    submission = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    sample = submission.samples.get(client_sample_id="TC-OF001-PLAN")
    original_revision = submission.revision
    planned_url = reverse("field:planned-samples")
    collect_url = reverse("field:collect-sample", args=[submission.pk, sample.pk])
    post_url = re.compile(f"{re.escape(collect_url)}$")
    browser_delivery_id = "5deb470c-7bdd-4da1-979d-705956de3d64"
    page.add_init_script(f"crypto.randomUUID = () => '{browser_delivery_id}'")

    open_planned_samples(page, demo)
    page.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    dialog = page.get_by_role("dialog", name="Record collection")
    expect(dialog).to_be_visible()
    collected_at = f"{local_input(timedelta(days=-1))[:10]}T08:45"
    location = "Synthetic Test Creek outfall 002"
    collected_field = field(dialog, "Collected at")
    location_field = field(dialog, "Collection location")
    collection_zone = "America/Los_Angeles"
    pick(field(dialog, "Collection time zone"), collection_zone)
    collected_field.fill(collected_at)
    location_field.fill(location)

    sent = []
    # Use a separate request context so the lost response cannot set the browser's
    # success-message cookie.
    server = playwright.request.new_context(storage_state=page.context.storage_state())

    def lose_confirmation(route: Route):
        try:
            response = server.fetch(route.request, max_redirects=0)
            sent.append((route.request.post_data, response.status, response.headers))
        finally:
            server.dispose()
            if gateway_timeout:
                route.fulfill(status=504)
            else:
                route.abort()

    page.route(post_url, lose_confirmation, times=1)
    submit = dialog.get_by_role("button", name="Record collection", exact=True)
    submit.click()
    expect(dialog).to_contain_text(
        "Your confirmation did not arrive. "
        "Check the connection and select Record collection again with the same details."
    )
    expect(dialog.get_by_role("button", name="Try again", exact=True)).to_have_count(0)
    [(first_payload, first_status, first_headers)] = sent
    assert first_status == 204
    assert first_headers["hx-redirect"] == planned_url
    assert parse_qs(first_payload)["delivery_id"] == [browser_delivery_id]
    assert parse_qs(first_payload)["time_zone"] == [collection_zone]
    sample.refresh_from_db()
    recorded_at = sample.collected_at
    assert recorded_at is not None
    assert sample.collection_location == location
    expect(collected_field).to_have_value(collected_at.replace("T", " "))
    expect(location_field).to_have_value(location)

    amended_location = "Synthetic Test Creek outfall 003"
    if change_location:
        location_field.fill(amended_location)
    with page.expect_request(
        lambda request: request.method == "POST" and post_url.search(request.url)
    ) as retry:
        submit.click()

    retry_payload = retry.value.post_data
    conflicts = AuditEvent.objects.filter(
        action="submission.collection_delivery_conflict",
        object_id=str(submission.pk),
    )
    expect(dialog).to_be_hidden()
    expect(page).to_have_url(re.compile(f"{re.escape(planned_url)}$"))
    expect(page.get_by_text("Collection recorded.", exact=True)).to_have_count(0)
    if change_location:
        expected_fields = parse_qs(first_payload)
        expected_fields["collection_location"] = [amended_location]
        assert parse_qs(retry_payload) == expected_fields
        expect(
            page.get_by_text(
                "This delivery was already used with different collection details. "
                "The laboratory has kept both entries for review.",
                exact=True,
            )
        ).to_be_visible()
        conflict = conflicts.get()
        assert conflict.before["collection_location"] == location
        assert conflict.after["collection_location"] == amended_location
    else:
        assert retry_payload == first_payload
        expect(page.get_by_text("Collection already recorded.", exact=True)).to_be_visible()
        assert not conflicts.exists()

    sample.refresh_from_db()
    submission.refresh_from_db()
    assert sample.collected_at == recorded_at
    assert sample.collection_location == location
    assert submission.revision == original_revision + 1
    event = AuditEvent.objects.get(
        action="submission.sample_collected", object_id=str(submission.pk)
    )
    assert FieldCollectionDelivery.objects.get(event=event).delivery_id == UUID(browser_delivery_id)


@pytest.mark.browser_context_args(java_script_enabled=False)
def test_record_collection_with_server_delivery_id(page: Page, demo: Lab):
    call_command("seed_commercial_demo", verbosity=0)
    submission = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    sample = submission.samples.get(client_sample_id="TC-OF001-PLAN")
    collect_url = reverse("field:collect-sample", args=[submission.pk, sample.pk])
    planned_url = reverse("field:planned-samples")

    open_planned_samples(page, demo)
    page.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    expect(page).to_have_url(re.compile(f"{re.escape(collect_url)}$"))
    expect(page.get_by_role("heading", name="Record collection", level=1)).to_be_visible()
    delivery_id = page.locator('input[type="hidden"][name="delivery_id"]').input_value()
    assert UUID(delivery_id).version == 4
    collection_zone = "America/Phoenix"
    field(page, "Collection time zone").select_option(collection_zone)
    field(page, "Collected at").fill("2025-01-15T08:45")

    with page.expect_request(
        lambda request: request.method == "POST" and request.url.endswith(collect_url)
    ) as request:
        page.get_by_role("button", name="Record collection", exact=True).click()

    assert parse_qs(request.value.post_data)["delivery_id"] == [delivery_id]
    assert parse_qs(request.value.post_data)["time_zone"] == [collection_zone]
    expect(page).to_have_url(re.compile(f"{re.escape(planned_url)}$"))
    expect(page.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    sample.refresh_from_db()
    assert sample.collected_at == datetime(2025, 1, 15, 15, 45, tzinfo=UTC)
    delivery = FieldCollectionDelivery.objects.get(delivery_id=delivery_id)
    assert delivery.event.after["time_zone"] == collection_zone
