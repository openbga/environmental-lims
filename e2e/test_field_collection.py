"""A client records an actual collection on the original portal draft from a field browser."""

import re
from datetime import timedelta

import pytest
from conftest import Lab
from django.core.management import call_command
from django.urls import reverse
from helpers import field, local_input, sign_in
from playwright.sync_api import Page, expect

from commercial.models import Submission

pytestmark = pytest.mark.django_db(transaction=True)


def test_record_collection_on_the_existing_portal_draft(page: Page, demo: Lab):
    call_command("seed_commercial_demo", verbosity=0)
    submission = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    sample = submission.samples.get(client_sample_id="TC-OF001-PLAN")
    planned_url = reverse("field:planned-samples")
    collect_url = reverse("field:collect-sample", args=[submission.pk, sample.pk])
    sample_url = reverse("client_commercial:sample-edit", args=[submission.pk, sample.pk])

    sign_in(page, "demo_client", demo.password)
    page.get_by_role("navigation", name="Portal").get_by_role("link", name="Submissions").click()
    page.get_by_role("link", name="Field device", exact=True).click()
    field(page, "Device name").fill("Creek crew tablet")
    page.get_by_role("button", name="Register this browser").click()
    expect(page.locator(".vr-page-meta .vr-status")).to_have_text("Active")
    page.get_by_role("link", name="Planned samples", exact=True).click()
    expect(page).to_have_url(re.compile(f"{re.escape(planned_url)}$"))
    row = page.get_by_role("row").filter(has_text=sample.client_sample_id)
    expect(row).to_contain_text(submission.coc_reference)
    submission_link = row.get_by_role("link", name=submission.number, exact=True)
    submission_url = submission_link.get_attribute("href")
    sample_link = row.get_by_role("link", name=sample.client_sample_id, exact=True)
    expect(sample_link).to_have_attribute("href", collect_url)
    sample_link.click()

    dialog = page.get_by_role("dialog", name="Record collection")
    expect(dialog).to_be_visible()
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
    assert not page.console_errors
