"""A client registers a browser before intake revokes that registration."""

import pytest
from conftest import Lab
from helpers import field, sign_in, sign_out
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.django_db(transaction=True)


def _open_field_device(page):
    page.get_by_role("navigation", name="Portal").get_by_role("link", name="Submissions").click()
    page.get_by_role("link", name="Field device", exact=True).click()


def test_client_registration_and_intake_revocation(page: Page, demo: Lab):
    name = "North crew tablet"
    reason = "Tablet retired from field work."
    status = page.locator(".vr-page-meta .vr-status")
    sign_in(page, "demo_client", demo.password)
    _open_field_device(page)
    expect(status).to_have_text("Not registered")
    page.get_by_role("button", name="Register this browser").click()
    expect(field(page, "Device name")).to_have_attribute("aria-invalid", "true")
    field(page, "Device name").fill(name)
    page.get_by_role("button", name="Register this browser").click()
    expect(status).to_have_text("Active")
    expect(page.get_by_text(name, exact=True)).to_be_visible()
    sign_out(page, "^demo_client")

    sign_in(page, "demo_custodian", demo.password)
    page.get_by_role("link", name="Client submissions", exact=True).click()
    page.get_by_role("link", name="Field devices", exact=True).click()
    page.get_by_role("link", name=name, exact=True).click()
    expect(status).to_have_text("Active")
    page.get_by_role("link", name="Revoke device").click()
    dialog = page.get_by_role("dialog", name="Revoke device")
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name="Revoke device").click()
    expect(field(dialog, "Reason")).to_have_attribute("aria-invalid", "true")
    field(dialog, "Reason").fill(reason)
    dialog.get_by_role("button", name="Revoke device").click()
    expect(status).to_have_text("Revoked")
    expect(page.get_by_text(reason, exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Revoke device")).to_be_disabled()
    sign_out(page)

    # Signing out left the field browser cookie intact. The original client sees the revocation.
    sign_in(page, "demo_client", demo.password)
    _open_field_device(page)
    expect(status).to_have_text("Revoked")
    expect(page.get_by_text("Contact the laboratory for help with this device.")).to_be_visible()
    expect(page.get_by_role("button", name="Register this browser")).to_have_count(0)
    expect(page.get_by_text(reason, exact=True)).to_have_count(0)
    assert not page.console_errors
