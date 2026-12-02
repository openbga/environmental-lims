"""A client records an actual collection on the original portal draft from a field browser."""

import re
from datetime import timedelta

import pytest
from conftest import Lab
from django.core.management import call_command
from django.urls import reverse
from helpers import field, local_input, sign_in
from playwright.sync_api import Page, expect

from commercial import submissions
from commercial.models import Submission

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


def test_record_collection_on_the_existing_portal_draft(page: Page, demo: Lab):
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
        collection_type=sample.collection_type,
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

    collected_at = f"{local_input(timedelta(days=-1))[:10]}T08:45"
    collector = "Example Field Sampler"
    location = "Synthetic Test Creek outfall 002"
    field(dialog, "Collected at").fill(collected_at)
    field(dialog, "Collector").fill(collector)
    field(dialog, "Collection location").fill(location)
    dialog.get_by_role("button", name="Record collection", exact=True).click()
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
    expect(row).to_contain_text(collected_at.replace("T", " "))
    expect(row).to_contain_text(collector)
    expect(row).to_contain_text(location)
    assert set(sample.tests.all()) == set(tests)
    assert list(sample.containers.order_by("pk").values(*containers[0])) == containers
    sample.refresh_from_db(fields=["field_notes"])
    assert sample.field_notes == field_notes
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
