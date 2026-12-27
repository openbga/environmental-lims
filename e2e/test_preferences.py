"""Per-user settings follow the user, not the workstation: grid columns, page size, menu pins."""

import re

import pytest
from conftest import DESKTOP
from helpers import column_headers, make_list_dataset, make_user, pick, sign_in, sign_out
from playwright.sync_api import Page, expect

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


def test_pins_follow_the_account_across_staff_pages(page: Page, demo):
    make_user("menu_first", PASSWORD, "admin")
    make_user("menu_second", PASSWORD, "admin")
    page.set_viewport_size({"width": 1280, "height": DESKTOP["height"]})
    sign_in(page, "menu_first", PASSWORD)
    page.goto("/clients/")
    trigger = page.get_by_role("button", name="Menu", exact=True)
    trigger.press("Enter")
    menu = page.get_by_role("dialog", name="Menu")
    expect(menu.get_by_role("searchbox", name="Find a destination")).to_be_focused()
    pin = menu.get_by_role("button", name="Pin Projects to Quick access")
    pin.press("Enter")
    expect(menu.get_by_text("Quick access saved.")).to_be_visible()
    page.keyboard.press("Escape")
    expect(trigger).to_be_focused()
    sign_out(page)

    sign_in(page, "menu_second", PASSWORD)
    page.goto("/samples/")
    trigger.click()
    expect(menu.get_by_role("button", name="Quick access 0")).to_be_visible()
    expect(pin).to_have_attribute("aria-pressed", "false")
    page.keyboard.press("Escape")
    expect(trigger).to_be_focused()
    sign_out(page)

    sign_in(page, "menu_first", PASSWORD)
    page.goto("/samples/")
    trigger.click()
    menu.get_by_role("button", name="Quick access 1").click()
    expect(menu.get_by_role("link")).to_have_text(["Projects"])
    menu.get_by_role("link", name="Projects", exact=True).press("Enter")
    expect(page.get_by_role("heading", level=1, name="Projects")).to_be_visible()
