"""Sign-in, role landing and server-side denial, exercised through the real browser."""

import re
from pathlib import Path

import pytest
from conftest import DESKTOP, NARROW, Lab
from helpers import sign_in, sign_out
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.django_db(transaction=True)


def test_staff_roles_land_on_workspace_and_denied_actions_are_refused(
    page: Page, sign_in_as, demo: Lab
):
    # Anonymous access to a staff page goes to sign-in and returns after authentication.
    page.goto("/samples/")
    expect(page).to_have_url(re.compile(r"/accounts/login/\?next=/samples/$"))

    # A wrong password is rejected inline and keeps the typed login.
    sign_in(page, "demo_custodian", "not-the-password", visit=False)
    expect(page.get_by_role("alert")).to_contain_text("not correct")
    expect(page.get_by_label(re.compile("^(Username or email|Login)"))).to_have_value(
        "demo_custodian"
    )

    # The custodian signs in, lands on the workspace and may start receipt.
    sign_in(page, "demo_custodian", demo.password, visit=False)
    expect(page).to_have_url(re.compile(r"/samples/$"))  # returns to the originally requested page
    expect(page.get_by_role("heading", level=1, name="Samples")).to_be_visible()
    page.goto("/")
    expect(page.get_by_role("heading", level=1, name="Dashboard")).to_be_visible()
    expect(page.get_by_role("link", name="Receive samples")).to_be_visible()
    assert page.console_errors == []
    sign_out(page)

    # The analyst has no receipt button, and the server refuses the URL regardless.
    sign_in(page, "demo_analyst", demo.password)
    expect(page.get_by_role("heading", level=1, name="Dashboard")).to_be_visible()
    expect(page.get_by_role("link", name="Receive samples")).to_have_count(0)
    response = page.goto("/samples/new/")
    assert response.status == 403
    expect(page.get_by_role("heading", level=1)).to_have_text("You do not have access to this page")
    page.go_back()
    sign_out(page)


def test_client_lands_in_portal_and_cannot_use_staff_routes(page: Page, sign_in_as):
    sign_in_as("client")
    expect(page).to_have_url(re.compile(r"/portal/$"))
    expect(page.get_by_role("heading", level=1, name="Home")).to_be_visible()
    main = page.get_by_role("main")
    expect(main.get_by_role("listitem").filter(has_text="Example Utilities")).to_be_visible()
    expect(page.get_by_role("link", name="Samples", exact=True).first).to_be_visible()
    # Staff navigation is absent, and staff URLs are refused by the server.
    expect(page.get_by_role("link", name="Chains of custody")).to_have_count(0)
    for path in ("/samples/", "/samples/new/", "/analytical/review/", "/reports/"):
        assert page.goto(path).status == 403, path
    assert page.goto("/").url.endswith("/portal/")


@pytest.mark.parametrize("viewport", [DESKTOP, NARROW], ids=["desktop", "mobile"])
@pytest.mark.parametrize(
    ("role", "destination", "absent"),
    [
        (
            "custodian",
            "Samples",
            ["Clients", "Batches & QC", "Technical review", "Reports", "Catalog"],
        ),
        (
            "analyst",
            "Batches & QC",
            ["Samples", "Quotes", "Technical review", "Reports", "Catalog"],
        ),
        ("reviewer", "Technical review", ["Clients", "Quotes", "Worklist", "Reports", "Catalog"]),
        ("approver", "Reports", ["Samples", "Batches & QC", "Technical review", "Catalog"]),
        ("project_manager", "Quotes", ["Batches & QC", "Technical review", "Catalog"]),
    ],
)
def test_role_menu_on_desktop_and_mobile(
    page: Page, sign_in_as, request, viewport, role, destination, absent
):
    page.set_viewport_size(viewport)
    sign_in_as(role)
    nav = page.get_by_role("navigation", name="Primary")
    page.get_by_role("button", name="Menu", exact=True).click()
    expect(nav).to_be_visible()
    for label in absent:
        expect(nav.get_by_role("link", name=label, exact=True)).to_have_count(0)
    if role == "approver":
        expect(nav.locator(".vr-nav-heading")).to_have_text(["Workspace", "Release", "Laboratory"])
    link = nav.get_by_role("link", name=destination, exact=True)
    expect(link).to_be_visible()
    # Keyboard activation opens the destination in the standard workspace.
    link.focus()
    expect(link).to_be_focused()
    if output := request.config.getoption("--screenshots-dir"):
        directory = Path(output)
        directory.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=directory / f"menu-{role}-{viewport['width']}.png")
    link.press("Enter")
    expect(page.get_by_role("heading", level=1, name=destination, exact=True)).to_be_visible()
    trigger = page.get_by_role("button", name="Menu", exact=True)
    trigger.click()
    expect(nav.get_by_role("link", name=destination, exact=True)).to_have_attribute(
        "aria-current", "page"
    )
    expect(page.get_by_role("searchbox", name="Find a destination")).to_be_focused()
    page.keyboard.press("Escape")
    expect(nav).to_be_hidden()
    expect(trigger).to_be_focused()
    page.locator(".vr-topbar [data-vr-documentation-toggle]").click()
    panel = page.locator("#vr-documentation")
    expect(panel).to_be_visible()
    # The reference sits under the page's tasks, collapsed; its filter opens the matching section.
    panel.get_by_role("searchbox", name="Find a field or action").fill("Every internal role")
    expect(panel.locator("summary", has_text="Staff menu destinations")).to_be_visible()
    expect(panel.get_by_role("term").filter(has_text="Every internal role").first).to_be_visible()
    assert page.console_errors == []


def test_dashboard_menu_search_and_favorites(page: Page, sign_in_as):
    sign_in_as("admin")
    page.wait_for_load_state()  # The keyboard shortcut is installed by a deferred script.
    page.keyboard.press("Control+k")
    expect(page.locator("#vr-lookup-q")).to_be_focused()
    trigger = page.get_by_role("button", name="Menu", exact=True)
    trigger.click()
    menu = page.get_by_role("dialog", name="Menu")
    search = menu.get_by_role("searchbox", name="Find a destination")
    expect(search).to_be_focused()
    menu.get_by_role("button", name=re.compile("^Setup ")).click()
    samples = menu.get_by_role("link", name="Samples", exact=True)
    expect(samples).to_be_hidden()
    search.fill("unknown destination")
    expect(menu.get_by_text("No destinations found.", exact=False)).to_be_visible()
    search.fill("SAMPLES")
    expect(samples).to_be_visible()
    star = menu.get_by_role("button", name="Favorite Samples", exact=True)
    expect(star).to_have_attribute("aria-pressed", "true")
    star.press("Enter")
    expect(menu.get_by_text("Favorites saved.")).to_be_visible()
    page.keyboard.press("Escape")
    expect(trigger).to_be_focused()
    page.get_by_role("link", name="Clients", exact=True).click()
    expect(page.get_by_role("heading", level=1, name="Clients", exact=True)).to_be_visible()
    page.set_viewport_size(NARROW)
    trigger.click()
    menu.get_by_role("button", name="Favorites 2").click()
    links = menu.get_by_role("navigation", name="Primary").get_by_role("link")
    expect(links).to_have_text(["Dashboard", "Clients"])
    for label in ("Clients", "Dashboard"):
        menu.get_by_role("button", name=f"Favorite {label}", exact=True).press("Enter")
        expect(menu.get_by_role("button", name=re.compile("^Favorites "))).to_be_focused()
    expect(menu.get_by_text("No favorites yet.", exact=False)).to_be_visible()
    menu.get_by_role("button", name="Reset favorites").click()
    expect(menu.get_by_text("Role defaults restored.")).to_be_visible()
    expect(star).to_have_attribute("aria-pressed", "true")
    expect(menu.get_by_role("button", name="Reset favorites")).to_be_disabled()
    assert page.console_errors == []


@pytest.mark.parametrize(
    ("role", "paths"),
    [
        ("admin", ["/dashboard/laboratory/", "/clients/", "/samples/"]),
        ("client", ["/portal/", "/portal/samples/"]),
    ],
)
def test_pages_use_the_available_width_with_and_without_help(page: Page, sign_in_as, role, paths):
    sign_in_as(role)
    for path in paths:
        page.set_viewport_size(NARROW)
        page.goto(path)
        expect(page.locator(".vr-shell > main > .card").first).to_be_visible()
        # Resizing a short page can remove a scrollbar as the header unwraps.
        # The new width should settle without triggering a resize loop.
        page.set_viewport_size({"width": 2240, "height": 1100})
        for show_help in (False, True):
            if show_help:
                page.locator(".vr-topbar [data-vr-documentation-toggle]").click()
                expect(page.locator("#vr-documentation")).to_be_visible()
            # Check the real panel, not just the outer container. A fixed-width dashboard
            # would leave hundreds of unused pixels on either side of a wide monitor.
            panel = page.locator(".vr-shell > main > .card").first
            expect(panel).to_be_visible()
            assert panel.evaluate(
                """panel => {
                    const content = panel.getBoundingClientRect();
                    const shell = panel.closest('.vr-shell').getBoundingClientRect();
                    return content.width >= shell.width - 80 && content.right <= shell.right
                        && document.documentElement.scrollWidth <= innerWidth;
                }"""
            ), (path, show_help)
        page.get_by_role("button", name="Close documentation").click()
        expect(page.locator("#vr-documentation")).to_be_hidden()
    assert page.console_errors == []
