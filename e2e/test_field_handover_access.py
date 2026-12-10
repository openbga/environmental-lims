"""Keep saved carrier handovers exclusive to their original browser registration."""

import json
import re

import pytest
from conftest import Lab
from django.urls import reverse
from django.utils import timezone
from helpers import field, make_user, pick, sign_in, sign_out
from playwright.sync_api import Page, expect
from test_field_collection import wait_for_browser_value
from test_field_dispatch import _register_browser, _save_handover_offline
from test_field_dispatch import accepted_shipment as accepted_shipment

from accounts.models import User
from commercial import field_devices, field_dispatch
from commercial.field_collection_access import STATE_HEADER, collection_scope
from commercial.models import FieldDevice
from receipt.models import Client

pytestmark = pytest.mark.django_db(transaction=True)


def _open_dispatch(page, shipment):
    page.goto(reverse("client_commercial:submission-detail", args=[shipment.pk]))
    action = "Record carrier dispatch"
    page.get_by_role("link", name=action, exact=True).click()
    dialog = page.get_by_role("dialog", name=action, exact=True)
    save = dialog.get_by_role("button", name="Save handover on this device", exact=True)
    return dialog, save


def _details(tracking):
    return {
        "Carrier": "Synthetic handover carrier",
        "Tracking number": tracking,
        "Bottle condition": "Caps intact",
    }


def _wait_for_handover_purge(page, scope, *, database="vr-field-carrier-handovers"):
    read_scope = """({database, scope}) => new Promise((resolve, reject) => {
        const opening = indexedDB.open(database);
        opening.onerror = () => reject(opening.error);
        opening.onsuccess = () => {
            const db = opening.result;
            const tx = db.transaction(["handovers", "revoked"]);
            const tombstone = tx.objectStore("revoked").get(scope);
            const pending = tx.objectStore("handovers").index("scope").count(scope);
            tx.oncomplete = () => {
                db.close();
                resolve(Number(tombstone.result?.scope === scope && pending.result === 0));
            };
            tx.onabort = () => {
                db.close();
                reject(tx.error);
            };
        };
    })"""
    config = json.dumps({"database": database, "scope": scope})
    wait_for_browser_value(
        page, f"() => ({read_scope})({config})", 1, "revoked handover scope purged"
    )


def test_two_tabs_cannot_save_overlapping_carrier_handovers(
    page: Page, demo: Lab, accepted_shipment
):
    shipment = accepted_shipment
    code = shipment.snapshots.get().data["samples"][0]["containers"][0]["bottle_codes"][0]
    _register_browser(page, demo.password, "Two-tab handover browser")
    context = page.context
    tabs = (page, context.new_page())
    tracking_numbers = ("000-FIRST-TAB", "000-SECOND-TAB")
    dialogs = []
    saves = []
    for tab, tracking in zip(tabs, tracking_numbers, strict=True):
        dialog, save = _open_dispatch(tab, shipment)
        expect(save).to_be_enabled()
        pick(field(dialog, "Bottles handed over"), [code])
        for label, value in _details(tracking).items():
            field(dialog, label).fill(value)
        dialogs.append(dialog)
        saves.append(save)

    context.set_offline(True)
    for tab in tabs:
        tab.wait_for_function("!navigator.onLine")
    for save in saves:
        save.click()

    saved_message = "Handover saved on this device."
    refused_message = "One or more bottles are in a handover already saved on this device."
    outcomes = []
    for dialog in dialogs:
        status = dialog.get_by_text(
            re.compile(rf"^({re.escape(saved_message)}|{re.escape(refused_message)})")
        )
        expect(status).to_be_visible()
        outcomes.append(status.inner_text().startswith(saved_message))
    assert outcomes.count(True) == 1
    winning_tracking = tracking_numbers[outcomes.index(True)]
    refused_tracking = tracking_numbers[outcomes.index(False)]
    assert not field_dispatch.dispatch_events(shipment).exists()

    for tab in tabs:
        tab.close()
    context.set_offline(False)
    reopened = context.new_page()
    reopened.goto(reverse("field:device"))
    panel = reopened.get_by_role("region", name="Saved carrier handovers", exact=True)
    expect(panel.get_by_role("button", name="Send handover", exact=True)).to_have_count(1)
    panel.get_by_text("View saved handover", exact=True).click()
    expect(panel.get_by_text(code, exact=True)).to_be_visible()
    expect(panel.get_by_text(winning_tracking, exact=True)).to_be_visible()
    expect(panel.get_by_text(refused_tracking, exact=True)).to_have_count(0)


def test_saved_handover_recovery_survives_reauthentication_with_capture_disabled(
    page: Page, demo: Lab, accepted_shipment, settings
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    codes = [sample["containers"][0]["bottle_codes"][0] for sample in snapshot.data["samples"][:2]]
    tracking_numbers = ("000-ORIGINAL-HANDOVER", "000-REVOKED-HANDOVER")
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 7
    _register_browser(page, demo.password, "Handover recovery browser")
    original = FieldDevice.objects.get(owner=shipment.created_by)
    for code, tracking in zip(codes, tracking_numbers, strict=True):
        _save_handover_offline(page, shipment, [code], _details(tracking), timezone.now())
        page.context.set_offline(False)

    settings.FIELD_OFFLINE_CAPTURE_DAYS = 0
    second_client = Client.objects.create(name="Synthetic alternate handover client")
    second_account = make_user("handover_other", demo.password, client=second_client)
    device_page = reverse("field:device")
    page.goto(device_page)
    sign_out(page, "^demo_client")
    sign_in(page, second_account.username, demo.password)
    page.goto(device_page)
    field(page, "Device name").fill("Alternate handover registration")
    page.get_by_role("button", name="Register this browser").click()
    expect(page.locator(".vr-page-meta .vr-status")).to_have_text("Active")
    assert FieldDevice.objects.get(owner=second_account).browser_id == original.browser_id
    panel = page.get_by_role("region", name="Saved carrier handovers", exact=True)
    expect(panel).to_contain_text("No carrier handovers are saved on this device.")
    expect(panel.get_by_role("button", name="Send handover", exact=True)).to_have_count(0)
    for tracking in tracking_numbers:
        expect(panel).not_to_contain_text(tracking)

    sign_out(page, "^E2E handover_other")
    sign_in(page, shipment.created_by.username, demo.password)
    dialog, save = _open_dispatch(page, shipment)
    expect(save).to_be_visible()
    expect(save).to_be_disabled()
    expect(dialog).to_contain_text("Offline capture is unavailable for this sign-in.")
    page.goto(device_page)
    expect(panel.get_by_role("button", name="Send handover", exact=True)).to_have_count(2)
    for tracking in tracking_numbers:
        row = panel.get_by_role("listitem").filter(has_text=tracking)
        row.get_by_text("View saved handover", exact=True).click()
        expect(row.get_by_text(tracking, exact=True)).to_be_visible()

    delivery_url = reverse("field:deliver-carrier-dispatch", args=[shipment.pk, snapshot.number])
    first_entry = panel.get_by_role("listitem").filter(has_text=tracking_numbers[0])
    with page.expect_response(lambda response: response.url.endswith(delivery_url)) as sent:
        first_entry.get_by_role("button", name="Send handover", exact=True).click()
    assert sent.value.status == 200
    expect(panel).to_contain_text("Carrier dispatch recorded.")
    expect(first_entry).to_have_count(0)
    confirmed = field_dispatch.dispatch_events(shipment).get()
    assert confirmed.after["tracking"] == tracking_numbers[0]

    revoker = User.objects.get(username="demo_custodian")
    field_devices.revoke_device(actor=revoker, pk=original.pk, reason="Retired test tablet.")
    second_entry = panel.get_by_role("listitem").filter(has_text=tracking_numbers[1])
    with page.expect_response(lambda response: response.url.endswith(delivery_url)) as denied:
        second_entry.get_by_role("button", name="Send handover", exact=True).click()
    assert denied.value.status == 403
    assert denied.value.headers[STATE_HEADER.lower()] == "registration-revoked"
    expect(panel).to_contain_text("This browser registration was revoked.")
    expect(panel.get_by_role("button", name="Send handover", exact=True)).to_have_count(0)
    expect(panel).not_to_contain_text(tracking_numbers[1])
    _wait_for_handover_purge(page, collection_scope(original))
    page.reload()
    expect(page.get_by_text("Registration revoked", exact=True)).to_be_visible()
    expect(panel).to_have_count(0)
    assert field_dispatch.dispatch_events(shipment).get() == confirmed
