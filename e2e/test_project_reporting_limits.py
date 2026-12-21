import os
import re
from pathlib import Path

import pytest
from django.urls import reverse
from helpers import pick, sign_out, submit_fresh_batch
from playwright.sync_api import expect

from accounts.models import User
from reporting.services import create_report

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize(("width", "theme"), [(1280, "light"), (390, "dark")])
def test_project_requirement_form_and_staff_flags(page, sign_in_as, width, theme):
    analyst = User.objects.get(username="demo_analyst")
    batch, revision, sample = submit_fresh_batch(analyst, coc_reference="E2E-PROJECT-LIMIT")
    project = sample.order.project
    manager = User.objects.get(username="demo_project_manager")
    report = create_report(
        actor=manager, project=project, title="Synthetic reporting limits", samples=[sample]
    )

    page.set_viewport_size({"width": width, "height": 900})
    page.emulate_media(color_scheme=theme)
    sign_in_as("project_manager")
    page.goto(reverse("receipt:client-detail", args=[project.client_id]))
    capture(page, f"client-{width}-{theme}")
    page.goto(reverse("receipt:project-list"))
    capture(page, f"projects-{width}-{theme}")
    page.get_by_role("link", name=project.name, exact=True).click()
    expect(page.get_by_role("heading", name=f"Reporting limits for {project.name}")).to_be_visible()

    add = page.get_by_role("link", name="Add requirement", exact=True)
    add.focus()
    page.keyboard.press("Enter")
    dialog = page.get_by_role("dialog", name="Add requirement")
    expect(dialog).to_be_visible()
    capture(page, f"add-requirement-{width}-{theme}")
    pick(dialog.get_by_label(re.compile("^Analyte")), label=revision.analyte_name)
    pick(dialog.get_by_label(re.compile("^Matrix")), label="Water")
    dialog.get_by_label(re.compile("^Unit")).fill(revision.unit)
    dialog.get_by_label(re.compile("^Required reporting limit")).fill("0.500")
    dialog.get_by_label(re.compile("^Source")).fill("Synthetic test specification")
    dialog.get_by_label(re.compile("^Reason")).fill("Record the client’s requirement")
    dialog.get_by_role("button", name="Add requirement", exact=True).click()
    expect(dialog).to_have_count(0)
    expect(page.get_by_role("cell", name="Synthetic test specification")).to_be_visible()
    expect(page.get_by_text("Requirement added", exact=True)).to_be_visible()
    capture(page, f"requirements-{width}-{theme}")
    for action in ("Edit", "End"):
        page.get_by_role("link", name=re.compile(rf"^{action} requirement for ")).click()
        action_dialog = page.get_by_role("dialog", name=f"{action} requirement")
        reason = action_dialog.get_by_label(re.compile("^Reason"))
        expect(reason).to_be_visible()
        # The form is visible while the dialog is still busy and cannot handle Escape.
        expect(reason).to_be_enabled()
        capture(page, f"{action.lower()}-requirement-{width}-{theme}")
        page.keyboard.press("Escape")
        expect(action_dialog).not_to_be_visible()
    page.get_by_role("button", name="Help", exact=True).click()
    expect(
        page.get_by_text("Check the current reporting limit requirements", exact=False)
    ).to_be_visible()

    sign_out(page, who=r"^(Account$|Demo )")
    sign_in_as("reviewer")
    for name, url in (
        ("result", reverse("analytical:result-detail", args=[revision.result_id])),
        ("review", reverse("analytical:review-batch", args=[batch.pk])),
        ("draft", reverse("reporting:report-detail", args=[report.pk])),
    ):
        page.goto(url)
        note = page.get_by_text("Above required reporting limit", exact=True)
        expect(note).to_be_visible()
        assert note.evaluate(
            "(label) => label.parentElement.scrollWidth <= label.parentElement.clientWidth + 1"
        )
        expect(page.get_by_text("Synthetic test specification", exact=True)).to_be_visible()
        capture(page, f"{name}-{width}-{theme}")
        assert page.evaluate("document.documentElement.scrollWidth") <= width

    page.get_by_role("link", name=project.name, exact=True).click()
    expect(page.get_by_role("link", name="Add requirement", exact=True)).to_have_count(0)
    assert page.console_errors == []


def capture(page, label):
    if directory := os.environ.get("PROJECT_LIMITS_SCREENSHOTS"):
        destination = Path(directory)
        destination.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=destination / f"{label}.png")
