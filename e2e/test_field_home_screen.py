"""Verify the field web app's browser metadata and online launch journey."""

import json
from urllib.parse import parse_qs, urlsplit

import pytest
from conftest import Lab
from django.core.management import call_command
from django.urls import reverse
from helpers import field, sign_in
from playwright.sync_api import Page, expect

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.only_browser("chromium")]


def test_launch_field_work_from_the_manifest(page: Page, demo: Lab, live_server):
    call_command("seed_commercial_demo", verbosity=0)
    field_path = "/field/"
    start_url = live_server.url + field_path
    manifest_link = page.locator("link[rel=manifest]")

    page.goto(start_url)
    signed_out_url = urlsplit(page.url)
    assert signed_out_url.path == reverse("account_login")
    assert parse_qs(signed_out_url.query)["next"] == [field_path]
    expect(manifest_link).to_have_count(0)
    sign_in(page, "demo_client", demo.password, visit=False)
    expect(page).to_have_url(start_url)
    expect(page.get_by_role("heading", level=1, name="Field device")).to_be_visible()
    expect(page.locator(".vr-page-meta .vr-status")).to_have_text("Not registered")

    expect(manifest_link).to_have_count(1)
    cdp = page.context.new_cdp_session(page)
    result = cdp.send("Page.getAppManifest")
    assert result["url"] == manifest_link.evaluate("(link) => link.href")
    assert result["errors"] == []
    manifest = result["manifest"]
    assert manifest["name"] == "OpenBGA Environmental LIMS Field Work"
    assert json.loads(result["data"])["short_name"] == "Field work"
    assert manifest["display"] == "kStandalone"
    assert manifest["id"] == manifest["scope"] == manifest["startUrl"] == start_url

    # Chromium checks manifest eligibility here. The test opens its launch URL in a tab.
    assert cdp.send("Page.getInstallabilityErrors")["installabilityErrors"] == []
    cdp.detach()
    sizes = set()
    for icon in manifest["icons"]:
        decoded_size = page.evaluate(
            """async src => {
                const image = new Image();
                image.src = src;
                await image.decode();
                return `${image.naturalWidth}x${image.naturalHeight}`;
            }""",
            icon["url"],
        )
        assert decoded_size in icon["sizes"].split()
        sizes.add(decoded_size)
    assert {"192x192", "512x512"} <= sizes

    field(page, "Device name").fill("Home screen test tablet")
    page.get_by_role("button", name="Register this browser").click()
    expect(page.locator(".vr-page-meta .vr-status")).to_have_text("Active")
    page.get_by_role("navigation", name="Portal").get_by_role("link", name="Submissions").click()
    expect(page).to_have_url(live_server.url + reverse("client_commercial:submission-list"))
    expect(manifest_link).to_have_count(0)

    launch = page.context.new_page()
    launch.goto(manifest["startUrl"])
    expect(launch.locator(".vr-page-meta .vr-status")).to_have_text("Active")
    launch.get_by_role("link", name="Planned samples", exact=True).click()
    expect(launch.get_by_role("heading", level=1, name="Planned samples")).to_be_visible()
    expect(launch.get_by_role("link", name="TC-OF001-PLAN", exact=True)).to_be_visible()
    expect(launch.locator("link[rel=manifest]")).to_have_count(1)
    assert not page.console_errors
