"""Client field browser registration and persistent storage."""

import json

import pytest
from conftest import Lab
from helpers import field, sign_in, sign_out
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.django_db(transaction=True)

STORAGE_GRANTED = "Persistent storage is on for this site."
STORAGE_UNPROTECTED = "This browser may remove saved collections when storage space runs low."
STORAGE_UNSUPPORTED = "This browser does not support persistent storage requests."


def _open_field_device(page):
    page.get_by_role("navigation", name="Portal").get_by_role("link", name="Submissions").click()
    page.get_by_role("link", name="Field device", exact=True).click()


def _stub_storage_persistence(page, *, persisted, request_result=None):
    config = json.dumps({"persisted": persisted, "requestResult": request_result})
    page.add_init_script(
        f"""(() => {{
            const {{ persisted, requestResult }} = {config};
            const mock = window.storagePersistence = {{
                calls: [],
                check: async () => {{
                    if (persisted === 'error') throw new Error('Storage status check failed');
                    return persisted;
                }},
            }};
            Object.defineProperties(navigator.storage, {{
                persisted: {{ value: persisted === null ? undefined : async () => {{
                    mock.calls.push('persisted');
                    return mock.check();
                }} }},
                persist: {{ value: requestResult === null ? undefined : async () => {{
                    mock.calls.push('persist');
                    if (requestResult === 'error') throw new Error('Storage request failed');
                    return requestResult;
                }} }},
            }});
        }})();"""
    )


def _register_field_browser(page, demo):
    sign_in(page, "demo_client", demo.password)
    _open_field_device(page)
    field(page, "Device name").fill("Field storage test tablet")
    page.get_by_role("button", name="Register this browser").click()
    expect(page.locator(".vr-page-meta .vr-status")).to_have_text("Active")


def _open_planned_samples(page):
    page.get_by_role("link", name="Planned samples", exact=True).click()
    expect(page.get_by_role("heading", level=1, name="Planned samples")).to_be_visible()
    assert not page.console_errors


def test_client_registration_and_intake_revocation(page: Page, demo: Lab):
    name = "North crew tablet"
    reason = "Tablet retired from field work."
    status = page.locator(".vr-page-meta .vr-status")
    sign_in(page, "demo_client", demo.password)
    _open_field_device(page)
    expect(status).to_have_text("Not registered")
    expect(page.locator("[data-field-storage]")).to_have_count(0)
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
    expect(page.locator("[data-field-storage]")).to_have_count(0)
    expect(page.get_by_text("Contact the laboratory for help with this device.")).to_be_visible()
    expect(page.get_by_role("button", name="Register this browser")).to_have_count(0)
    expect(page.get_by_text(reason, exact=True)).to_have_count(0)
    assert not page.console_errors


@pytest.mark.parametrize(
    ("persisted", "request_result", "message"),
    [
        pytest.param(False, True, STORAGE_GRANTED, id="granted"),
        pytest.param(False, False, "The browser did not grant persistent storage.", id="declined"),
        pytest.param(False, "error", "The browser could not complete the request.", id="failed"),
        pytest.param(None, True, STORAGE_GRANTED, id="status-unavailable"),
        pytest.param("error", True, STORAGE_GRANTED, id="status-check-failed"),
    ],
)
def test_field_browser_requests_persistent_storage_on_user_action(
    page: Page, demo: Lab, persisted, request_result, message
):
    _stub_storage_persistence(page, persisted=persisted, request_result=request_result)
    _register_field_browser(page, demo)
    section = page.locator("[data-field-storage]")
    status = section.get_by_role("status")
    request = section.get_by_role("button", name="Request persistent storage", exact=True)

    expect(status).to_be_visible()
    if persisted is False:
        expect(status).to_contain_text(STORAGE_UNPROTECTED)
    else:
        expect(status).to_contain_text("The browser could not check its storage status.")
    assert page.evaluate("window.storagePersistence.calls") == (
        [] if persisted is None else ["persisted"]
    )
    expect(request).to_be_enabled()

    request.press("Enter")
    expect(status).to_contain_text(message)
    assert page.evaluate("window.storagePersistence.calls.filter(call => call === 'persist')") == [
        "persist"
    ]
    if request_result is True:
        expect(request).to_be_hidden()
        expect(status).to_be_focused()
    else:
        expect(request).to_be_enabled()

    if request_result is False:
        # Simulate a restored page and keep the browser's status check pending.
        page.evaluate(
            """() => {
                window.storagePersistence.check = () => new Promise(resolve => {
                    window.finishStorageStatusCheck = () => resolve(false);
                });
                window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
            }"""
        )
        expect(request).to_be_visible()
        expect(request).to_be_disabled()
        expect(request).to_be_focused()
        page.evaluate("window.finishStorageStatusCheck()")
        expect(status).to_contain_text(STORAGE_UNPROTECTED)
        expect(request).to_be_focused()
        expect(request).to_be_enabled()
        assert page.evaluate("window.storagePersistence.calls") == [
            "persisted",
            "persist",
            "persisted",
        ]
    _open_planned_samples(page)


@pytest.mark.parametrize(
    ("persisted", "message", "calls"),
    [
        pytest.param(True, STORAGE_GRANTED, ["persisted"], id="granted"),
        pytest.param(False, STORAGE_UNPROTECTED, ["persisted"], id="status-only"),
        pytest.param(None, STORAGE_UNSUPPORTED, [], id="unsupported"),
    ],
)
def test_field_storage_status_without_request_api(page: Page, demo: Lab, persisted, message, calls):
    _stub_storage_persistence(page, persisted=persisted)
    _register_field_browser(page, demo)
    section = page.locator("[data-field-storage]")
    status = section.get_by_role("status")

    expect(status).to_be_visible()
    expect(status).to_contain_text(message)
    if persisted is False:
        expect(section).to_contain_text(STORAGE_UNSUPPORTED)
    expect(section.get_by_role("button", name="Request persistent storage")).to_be_hidden()
    assert page.evaluate("window.storagePersistence.calls") == calls
    expect(page.get_by_role("region", name="Saved collections")).to_be_visible()
    _open_planned_samples(page)
