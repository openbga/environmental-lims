"""Per-user settings follow the user across workstations, including menu favorites."""

import re

import pytest
from conftest import DESKTOP
from helpers import column_headers, make_list_dataset, make_user, pick, sign_in, sign_out
from playwright.sync_api import Page, expect

from core.models import Lab

pytestmark = pytest.mark.django_db(transaction=True)

PASSWORD = "e2e-preferences-Password-1"


def settled(page: Page):
    """The setting's POST has reached the server (static/js/preferences.js)."""
    page.wait_for_load_state("networkidle")


def test_grid_columns_and_page_size_are_saved_per_user(page: Page, demo):
    assert make_list_dataset(60)["total"] > 50  # more than one page at 25 and at 50 rows
    make_user("pref_first", PASSWORD, "custodian")
    make_user("pref_second", PASSWORD, "custodian")

    sign_in(page, "pref_first", PASSWORD)
    page.goto("/samples/")
    defaults = column_headers(page)
    page.get_by_role("button", name="Columns", exact=True).click()
    dialog = page.get_by_role("dialog", name="Columns")
    dialog.get_by_role("checkbox", name="Client / project", exact=True).uncheck()
    page.keyboard.press("Escape")
    settled(page)
    pick(page.get_by_role("combobox", name="Rows per page"), label="50")
    page.get_by_role("button", name="Show", exact=True).click()
    expect(page.get_by_text(re.compile(r"Showing 1–50"))).to_be_visible()

    page.goto("/samples/")  # no parameters: the saved page size and columns apply
    expect(page.get_by_text(re.compile(r"Showing 1–50"))).to_be_visible()
    assert "Client / project" not in column_headers(page)
    assert page.evaluate("Object.keys(localStorage).filter(k => k.startsWith('vr-grid'))") == []
    sign_out(page)

    # The next person at the same workstation gets the defaults, not the previous layout.
    sign_in(page, "pref_second", PASSWORD)
    page.goto("/samples/")
    expect(page.get_by_text(re.compile(r"Showing 1–25"))).to_be_visible()
    assert column_headers(page) == defaults
    sign_out(page)

    sign_in(page, "pref_first", PASSWORD)  # and the first user's settings are still there
    page.goto("/samples/")
    expect(page.get_by_text(re.compile(r"Showing 1–50"))).to_be_visible()
    assert "Client / project" not in column_headers(page)


def test_favorites_follow_the_account_across_staff_pages(page: Page, demo):
    make_user("menu_first", PASSWORD, "project_manager")
    make_user("menu_second", PASSWORD, "project_manager")
    page.set_viewport_size({"width": 1600, "height": DESKTOP["height"]})
    sign_in(page, "menu_first", PASSWORD)
    page.goto("/clients/")
    trigger = page.get_by_role("button", name="Menu", exact=True)
    trigger.press("Enter")
    menu = page.get_by_role("dialog", name="Menu")
    expect(menu.get_by_role("searchbox", name="Find a destination")).to_be_focused()
    expect(menu.get_by_role("link", name="Edit role defaults")).to_have_count(0)
    star = menu.get_by_role("button", name="Favorite Projects", exact=True)
    star.press("Enter")
    expect(menu.get_by_text("Favorites saved.")).to_be_visible()
    page.keyboard.press("Escape")
    expect(trigger).to_be_focused()
    bar = page.get_by_role("navigation", name="Shortcuts")
    expect(bar.get_by_role("link")).to_have_text(["Dashboard", "Samples", "Clients", "Projects"])
    sign_out(page)

    sign_in(page, "menu_second", PASSWORD)
    page.goto("/samples/")
    trigger.click()
    expect(menu.get_by_role("button", name="Favorites 3")).to_be_visible()
    expect(star).to_have_attribute("aria-pressed", "false")
    page.keyboard.press("Escape")
    expect(trigger).to_be_focused()
    sign_out(page)

    sign_in(page, "menu_first", PASSWORD)
    page.goto("/samples/")
    bar.get_by_role("link", name="Projects", exact=True).press("Enter")
    expect(page.get_by_role("heading", level=1, name="Projects")).to_be_visible()
    expect(bar.get_by_role("link", name="Projects")).to_have_attribute("aria-current", "page")
    trigger.click()
    menu.get_by_role("button", name="Favorites 4").click()
    expect(star).to_have_attribute("aria-pressed", "true")
    # The administrator changes the role defaults after the staff member opened Menu.
    Lab.objects.filter(pk=1).update(menu_defaults={"project_manager": ["clients", "samples"]})
    menu.get_by_role("button", name="Reset favorites").click()
    expect(menu.get_by_text("Role defaults restored.")).to_be_visible()
    expect(menu.get_by_role("button", name="Favorites 2")).to_be_visible()
    menu.get_by_role("button", name="All sections").click()
    star.click()
    expect(menu.get_by_text("Favorites saved.")).to_be_visible()
    page.reload()
    expect(bar.get_by_role("link")).to_have_text(["Clients", "Samples", "Projects"])


@pytest.mark.browser_context_args(java_script_enabled=False)
def test_no_script_menu_exposes_only_the_complete_list_of_links(page: Page, sign_in_as):
    Lab.objects.filter(pk=1).update(
        menu_defaults={
            "analyst": ["dashboard", "worklist", "batches", "training", "prep", "charts"]
        }
    )
    sign_in_as("analyst")
    expect(page.get_by_role("navigation", name="Shortcuts")).to_have_count(0)
    nav = page.get_by_role("navigation", name="Primary")
    expect(nav.get_by_role("button", name="Favorite Training")).to_have_count(0)
    nav.get_by_role("link", name="Training", exact=True).press("Enter")
    expect(page.get_by_role("heading", level=1, name="Training", exact=True)).to_be_visible()


def test_role_defaults_are_ordered_and_overflow_stays_reachable(page: Page, sign_in_as):
    sign_in_as("admin")
    page.get_by_role("button", name="Menu", exact=True).click()
    page.get_by_role("link", name="Edit role defaults").click()
    editor = page.get_by_role("dialog", name="Edit role defaults")
    analyst = editor.get_by_role("combobox", name="Analyst")
    expect(analyst).to_be_visible()
    pick(analyst, label=["Training", "Preparation batches", "Subcontracted tests"])
    editor.get_by_role("button", name="Save defaults").click()
    expect(page.get_by_text("Role defaults saved.")).to_be_visible()
    sign_out(page)
    sign_in_as("analyst")
    bar = page.get_by_role("navigation", name="Shortcuts")
    page.set_viewport_size({"width": 2150, "height": DESKTOP["height"]})
    labels = [
        "Dashboard",
        "Worklist",
        "Batches & QC",
        "Training",
        "Preparation batches",
        "Subcontracted tests",
    ]
    expect(bar.get_by_role("link")).to_have_text(labels)
    page.set_viewport_size({"width": 1120, "height": DESKTOP["height"]})
    more = bar.get_by_role("button", name="More favorites")
    more.press("Enter")
    expect(bar.get_by_role("link")).to_have_text(labels)
    bar.get_by_role("link", name="Subcontracted tests").click()
    expect(page.get_by_role("heading", level=1, name="Subcontracted tests")).to_be_visible()
    assert page.console_errors == []


def test_failed_favorite_save_leaves_the_previous_selection(page: Page, sign_in_as):
    sign_in_as("project_manager")
    page.route("**/preferences/", lambda route: route.fulfill(status=400))
    page.get_by_role("button", name="Menu", exact=True).click()
    star = page.get_by_role("button", name="Favorite Projects", exact=True)
    star.click()
    expect(page.get_by_text("Could not save favorites. Try again.")).to_be_visible()
    expect(star).to_have_attribute("aria-pressed", "false")
    expect(page.get_by_role("button", name="Reset favorites")).to_be_disabled()
