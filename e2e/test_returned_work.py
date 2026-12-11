"""A reviewer returns a result and an analyst reaches its correction from the dashboard."""

import re
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone
from helpers import field, local_input, pick, sign_out, submit_fresh_batch
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.django_db(transaction=True)


def test_returns_queue_uses_review_time_and_leads_to_correction(page: Page, sign_in_as):
    from accounts.models import User
    from analytical.services import return_result

    analyst = User.objects.get(username="demo_analyst")
    reviewer = User.objects.get(username="demo_reviewer")
    now = timezone.now()
    with patch.object(timezone, "now", return_value=now - timedelta(hours=5)):
        batch, recent_revision, earlier_sample = submit_fresh_batch(
            analyst, coc_reference="E2E-RETURN-RECENT"
        )
    with patch.object(timezone, "now", return_value=now - timedelta(hours=3)):
        _, older_revision, later_sample = submit_fresh_batch(
            analyst, coc_reference="E2E-RETURN-OLDER"
        )
    with patch.object(timezone, "now", return_value=now - timedelta(hours=2)):
        older_return = return_result(
            actor=reviewer, revision_id=older_revision.pk, reason="Check the dilution log."
        )

    reason = "Confirm the lead entry against the instrument worksheet."
    sign_in_as("reviewer")
    page.goto(reverse("analytical:review-batch", args=[batch.pk]))
    page.get_by_role("checkbox", name=re.compile(rf"Select {earlier_sample.lab_id} Lead")).check()
    pick(page.get_by_label(re.compile("^Action")), label="Return")
    page.get_by_role("textbox", name=re.compile("^Note or reason")).fill(reason)
    page.get_by_role("button", name=re.compile("^Apply decision")).click()
    expect(page.get_by_text("Returned 1 result to the analyst.")).to_be_visible()
    sign_out(page)

    sign_in_as("analyst")
    queue = page.get_by_role("link", name="Results returned for correction", exact=True)
    oldest = queue.locator("xpath=ancestor::li").locator("time").get_attribute("datetime")
    assert datetime.fromisoformat(oldest) == older_return.reviewed_at
    queue.click()
    expect(page.get_by_role("heading", level=1, name="Worklist", exact=True)).to_be_visible()
    expect(page.locator("th[aria-sort=ascending]")).to_have_text(re.compile("Returned at"))
    rows = page.locator('table[data-vr-grid="analytical.worklist"] tbody tr')
    expect(rows.get_by_role("rowheader")).to_have_text([later_sample.lab_id, earlier_sample.lab_id])
    current = rows.nth(1)
    show_reason = current.locator("summary", has_text="Return reason")
    review_note = current.get_by_text(reason, exact=True)
    expect(show_reason).to_be_visible()
    expect(review_note).to_be_hidden()
    show_reason.focus()
    expect(show_reason).to_be_focused()
    page.keyboard.press("Enter")
    expect(review_note).to_be_visible()
    page.keyboard.press("Space")
    expect(review_note).to_be_hidden()
    expect(current).to_contain_text(reviewer.username)
    result = current.get_by_role("link", name="Lead", exact=True)
    expect(result).to_have_attribute(
        "href", reverse("analytical:result-detail", args=[recent_revision.result_id])
    )
    result.click()
    revisions = page.get_by_role("region", name=re.compile("^Revisions"))
    expect(revisions.get_by_text(reason, exact=False)).to_be_visible()
    page.locator("#entry").get_by_role("button", name="Correct result", exact=True).click()
    correction = page.get_by_role("dialog", name="Correct result", exact=True)
    field(correction, "Result").fill("5.30")
    field(correction, "Reporting limit applied").fill("1.0")
    field(correction, "Analysis start").fill(local_input(timedelta(minutes=-20)))
    field(correction, "Reason for correction or reanalysis").fill("Corrected transcription.")
    correction.get_by_role("button", name="Correct result", exact=True).click()
    expect(page.get_by_text("Saved as a new revision. The earlier entry is kept.")).to_be_visible()
    expect(revisions.get_by_text(reason, exact=False)).to_be_visible()
    expect(revisions.get_by_role("heading", name="Revision 2", exact=True)).to_be_visible()

    page.goto(reverse("dashboard"))
    queue.click()
    expect(rows.get_by_role("rowheader")).to_have_text([later_sample.lab_id])

    page.goto(reverse("analytical:batch-worklist"))
    expect(page.locator("th[aria-sort=ascending]")).to_have_text(re.compile("Hold deadline"))
    assert page.console_errors == []


def test_dashboard_pages_follow_the_roles_and_remember_the_last_choice(page: Page, sign_in_as):
    """An administrator lands on Laboratory, chooses Bench from the page links, and Bench opens
    next time; each page has its own help and a time of calculation."""
    sign_in_as("admin")
    expect(page.get_by_role("heading", level=1, name="Dashboard", exact=True)).to_be_visible()
    pages = page.get_by_role("navigation", name="Dashboard pages")
    expect(pages.get_by_role("link")).to_have_text(
        [
            "Bench",
            "Receipt",
            "Review",
            "Clients and projects",
            "Laboratory",
            "Laboratory performance",
        ]
    )
    expect(pages.get_by_role("link", name="Laboratory", exact=True)).to_have_attribute(
        "aria-current", "page"
    )
    expect(page.get_by_text(re.compile(r"Figures calculated "))).to_be_visible()

    pages.get_by_role("link", name="Bench", exact=True).click()
    expect(pages.get_by_role("link", name="Bench", exact=True)).to_have_attribute(
        "aria-current", "page"
    )
    expect(page).to_have_url(re.compile(r"/dashboard/bench/$"))
    expect(page.get_by_text("Tests not yet in a batch", exact=True)).to_be_visible()
    expect(page.get_by_role("heading", level=2, name="Nearest holding deadlines")).to_be_visible()

    page.goto(reverse("dashboard"))
    expect(pages.get_by_role("link", name="Bench", exact=True)).to_have_attribute(
        "aria-current", "page"
    )
    page.locator(".vr-topbar [data-vr-documentation-toggle]").click()
    help_panel = page.locator("#vr-documentation [data-vr-documentation-id]")
    expect(help_panel).to_have_attribute("data-vr-documentation-id", "core-dashboard-bench")
    page.get_by_role("navigation", name="Dashboard pages").get_by_role(
        "link", name="Receipt"
    ).click()
    expect(pages.get_by_role("link", name="Receipt")).to_have_attribute("aria-current", "page")
    expect(help_panel).to_have_attribute("data-vr-documentation-id", "core-dashboard-receipt")
    main = page.locator("#main")
    expect(main.get_by_text("Expected shipments", exact=True)).to_be_visible()
    expect(main.get_by_text("Samples past their retention date awaiting disposal")).to_be_visible()
    expect(main.get_by_role("heading", level=2, name="Recently received")).to_be_visible()

    pages.get_by_role("link", name="Review", exact=True).click()
    expect(help_panel).to_have_attribute("data-vr-documentation-id", "core-dashboard-review")
    expect(main.get_by_text("Batches awaiting technical review", exact=True)).to_be_visible()
    main.get_by_role("link", name="Lab overview: lots, nonconformances and training").click()
    expect(page.get_by_role("heading", level=1, name="Lab overview", exact=True)).to_be_visible()
    assert page.console_errors == []


def test_release_page_opens_for_the_account_that_releases_reports(page: Page, sign_in_as):
    """An approver lands on Release and each report figure opens the list it counts."""
    sign_in_as("approver")
    pages = page.get_by_role("navigation", name="Dashboard pages")
    expect(pages.get_by_role("link", name="Release", exact=True)).to_have_attribute(
        "aria-current", "page"
    )
    expect(page.get_by_text("Draft reports ready to release", exact=True)).to_be_visible()
    expect(page.get_by_text("Approved tests awaiting a report", exact=True)).to_be_visible()
    page.locator(".vr-topbar [data-vr-documentation-toggle]").click()
    expect(page.locator("#vr-documentation [data-vr-documentation-id]")).to_have_attribute(
        "data-vr-documentation-id", "core-dashboard-release"
    )
    ready = page.get_by_role("link", name="Draft reports ready to release", exact=True)
    if ready.count():  # the plain seed leaves nothing ready: the figure is then not a link
        ready.click()
        expect(page.get_by_role("heading", level=1, name="Reports", exact=True)).to_be_visible()
        assert "attention=ready" in page.url
    assert page.console_errors == []


def test_clients_and_projects_page_switches_scope_and_opens_the_orders(page: Page, sign_in_as):
    """A project manager lands on their own projects, switches to all and follows the orders with
    work outstanding; the lists open with the same scope the page counts."""
    sign_in_as("project_manager")
    pages = page.get_by_role("navigation", name="Dashboard pages")
    pages.get_by_role("link", name="Clients and projects", exact=True).click()
    scope = page.get_by_role("navigation", name="Projects shown")
    expect(scope.get_by_role("link", name="My projects")).to_have_attribute("aria-current", "page")
    expect(
        page.get_by_role("heading", level=2, name="On-time delivery", exact=True)
    ).to_be_visible()
    expect(page.get_by_role("link", name="Orders delivered in the last 30 days")).to_be_visible()
    expect(page.get_by_text("Orders with no delivery target", exact=True)).to_be_visible()
    page.locator(".vr-topbar [data-vr-documentation-toggle]").click()
    expect(page.locator("#vr-documentation [data-vr-documentation-id]")).to_have_attribute(
        "data-vr-documentation-id", "core-dashboard-projects"
    )
    scope.get_by_role("link", name="All projects").click()
    expect(scope.get_by_role("link", name="All projects")).to_have_attribute("aria-current", "page")
    expect(page).to_have_url(re.compile(r"scope=all$"))
    scope.get_by_role("link", name="My projects").click()
    page.get_by_role("link", name="All orders with work outstanding").click()
    expect(
        page.get_by_role("heading", level=1, name="Chains of custody", exact=True)
    ).to_be_visible()
    assert "work=outstanding" in page.url and "manager=me" in page.url
    assert page.console_errors == []


def test_portal_home_shows_the_clients_work_and_each_figure_opens_its_list(page: Page, sign_in_as):
    sign_in_as("client")
    expect(page.get_by_role("heading", level=1, name="Home", exact=True)).to_be_visible()
    main = page.locator("#main")
    for label in (
        "Submissions returned for changes",
        "Draft submissions not yet sent",
        "Samples in progress",
        "Samples on hold",
        "Samples rejected at receipt",
    ):
        # A figure with nothing to count is plain text; a table header may repeat the words.
        expect(main.get_by_text(label, exact=True).first).to_be_visible()
    expect(main.get_by_role("heading", level=2, name="Latest reports")).to_be_visible()
    expect(main.get_by_text(re.compile("Delivery dates are the dates agreed"))).to_be_visible()
    progress = main.get_by_role("link", name="Samples in progress", exact=True)
    if progress.count():  # the plain seed may have nothing in progress: the figure is then muted
        progress.click()
        expect(page.get_by_role("heading", level=1, name="Samples", exact=True)).to_be_visible()
        assert "status=open" in page.url
    assert page.console_errors == []


def test_laboratory_performance_opens_from_the_laboratory_page_and_follows_a_month(
    page: Page, sign_in_as
):
    """An administrator opens Laboratory, follows the Laboratory performance link, sees the month's
    figures with the charts drawn and their table, picks another month and reaches a list."""
    sign_in_as("admin")
    pages = page.get_by_role("navigation", name="Dashboard pages")
    expect(
        page.locator("#main").get_by_role("heading", level=3, name=re.compile("^Work in house"))
    ).to_be_visible()
    pages.get_by_role("link", name="Laboratory performance").click()
    expect(page).to_have_url(re.compile(r"/dashboard/performance/$"))
    expect(page.get_by_role("heading", level=1, name="Laboratory performance")).to_be_visible()
    main = page.locator("#main")
    expect(main.get_by_role("heading", level=2, name=re.compile(r"at a glance"))).to_be_visible()
    # Chart.js draws both charts (a canvas with a size), and the table of the same numbers is there.
    for canvas_id in ("performance-shares", "performance-days"):
        box = page.locator(f"#{canvas_id}").bounding_box()
        assert box and box["width"] > 200 and box["height"] > 100
    expect(main.get_by_role("table", name="Trend table")).to_be_visible()
    # Choose the month in progress: it is offered and labelled as incomplete.
    pick(page.get_by_role("combobox", name="Month"), index=0)  # the month in progress
    page.get_by_role("button", name="Show month").click()
    expect(main.get_by_role("heading", level=2, name=re.compile(r"at a glance"))).to_be_visible()
    # A bad month in the address shows the error state, not figures.
    page.goto(reverse("laboratory-performance") + "?month=2026-13")
    expect(page.get_by_text("That month cannot be shown")).to_be_visible()
