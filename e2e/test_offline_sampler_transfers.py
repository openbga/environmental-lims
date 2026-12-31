"""Independent observations survive two disconnected browsers and a lost reply."""

from datetime import timedelta

import pytest
from django.urls import reverse
from helpers import field, pdf_text, pick, save_download, sign_in, sign_out
from playwright.sync_api import expect
from test_commercial_intake import inspect_shipment
from test_field_dispatch import _register_browser
from test_field_dispatch import accepted_shipment as accepted_shipment
from test_field_handover_access import _wait_for_handover_purge
from test_prepared_field_samples import (
    launch_field_offline,
    open_field_connected,
    wait_for_field_launch,
)

from accounts.models import User
from commercial import field_devices
from commercial import sampler_transfers as transfers
from commercial.field_collection_access import collection_scope
from commercial.models import FieldDevice
from core.management.commands._demo_full import seed_second_sampler
from core.models import AuditEvent

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.only_browser("chromium")]


def check_device_form(page):
    form = page.locator("[data-field-transfer] form")
    expect(form).to_have_attribute("method", "dialog")
    expect(form.locator("input[type=hidden], button[type=submit]")).to_have_count(0)


def prepare(page, shipment):
    page.goto(reverse("client_commercial:submission-detail", args=[shipment.pk]))
    page.get_by_role("link", name="Prepare transfer", exact=True).click()
    wait_for_field_launch(page)
    page.get_by_role("button", name="Prepare transfer for offline use").click()
    expect(page.locator("#transfer-status")).to_contain_text("Transfer ready offline.")
    expect(page.get_by_role("button", name="Save transfer on device")).to_be_enabled()
    check_device_form(page)


def capture(page, side, other, codes, condition):
    offline = launch_field_offline(page)
    offline.locator("[data-field-offline-transfer]").click()
    form = offline.locator("[data-field-transfer]")
    save = form.get_by_role("button", name="Save transfer on device")
    expect(save).to_be_enabled()
    check_device_form(offline)
    save.click()
    expect(form).to_contain_text("Choose your part in this transfer.")
    pick(field(form, "Your part in the transfer"), side)
    pick(field(form, "Other sampler"), str(other.pk))
    pick(field(form, "Bottles transferred"), codes)
    field(form, "Bottle condition").fill(condition)
    field(form, "Observed seal numbers").fill("A-004")
    save.click()
    expect(form).to_contain_text("Transfer saved on this device.")
    expect(save).to_be_disabled()
    reopened = launch_field_offline(offline)
    saved = reopened.locator("[data-field-offline-transfers]")
    expect(saved).to_contain_text("Not sent to the laboratory")
    saved.get_by_role("button").click()
    pending = reopened.locator("[data-transfer-saved] li").filter(has_text=condition)
    pending.get_by_text("View saved transfer", exact=True).click()
    expect(pending).to_contain_text("Device UTC offset")
    for text in (condition, "A-004", *codes, other.username):
        expect(pending).to_contain_text(text)
    return reopened


def test_offline_pair_receiver_first_retry_and_custody_copies(
    page, new_context, demo, accepted_shipment, tmp_path
):
    receiver = seed_second_sampler(demo.password)
    sender = User.objects.get(username="demo_client")
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    codes = [
        code for row in snapshot.data["samples"][0]["containers"] for code in row["bottle_codes"]
    ]
    assert len(codes) == 2
    events = AuditEvent.objects.filter(action__in=transfers.OFFLINE_ACTIONS)
    page.set_viewport_size({"width": 390, "height": 844})
    _register_browser(page, demo.password, "Field phone")
    prepare(page, shipment)
    second = new_context().new_page()
    sign_in(second, receiver.username, demo.password)
    second.goto(reverse("field:device"))
    field(second, "Device name").fill("North tablet")
    second.get_by_role("button", name="Register this browser").click()
    expect(second.locator(".vr-page-meta .vr-status")).to_have_text("Active")
    prepare(second, shipment)
    first = capture(page, "sender", receiver, codes, "Caps closed")
    other = capture(second, "receiver", sender, codes[::-1], "Sealed and cool")
    assert not events.exists()

    browser = open_field_connected(other)
    panel = browser.locator("[data-transfer-recovery]")
    expect(panel).to_contain_text(shipment.number)
    panel.get_by_text("View saved transfer").click()
    expect(panel).to_contain_text("Sealed and cool")
    expect(panel).to_contain_text("Received")
    delivery = reverse("field:deliver-transfer", args=[shipment.pk, snapshot.number])
    replies = []

    def lose_reply(route):
        try:
            response = route.fetch(max_redirects=0)
            replies.append((response.status, response.json()))
        finally:
            route.abort()

    browser.route(f"**{delivery}", lose_reply, times=1)
    send = panel.get_by_role("button", name="Send transfer", exact=True)
    send.click()
    expect(panel).to_contain_text("Delivery is unconfirmed.")
    initial = events.get()
    assert replies == [(200, {"delivery_id": initial.after["delivery_id"]})]
    send.click()
    expect(panel).to_contain_text("Your entry was recorded.")
    assert events.get() == initial
    detail = reverse("client_commercial:submission-detail", args=[shipment.pk])
    browser.goto(detail)
    history = browser.get_by_role("region", name="Transfers between samplers")
    expect(history).to_contain_text("Unpaired · Awaiting sender")
    expect(history).to_contain_text("Sealed and cool")
    expect(history).not_to_contain_text("Caps closed")
    link = browser.get_by_role("link", name="Download field custody record")
    copy = tmp_path / "unpaired.pdf"
    save_download(browser, link.click, copy)
    assert "Unpaired" in pdf_text(copy)

    first = open_field_connected(first)
    saved = first.locator("[data-transfer-recovery]")
    expect(saved).to_contain_text(shipment.number)
    sign_out(first, "^demo_client")
    sign_in(first, sender.username, demo.password)
    first.goto(reverse("field:device"))
    saved.get_by_role("button", name="Send transfer", exact=True).click()
    expect(saved).to_contain_text("Your entry was recorded.")
    browser.reload()
    expect(history).to_contain_text("Confirmed")
    expect(history).to_contain_text("Caps closed")
    expect(history).to_contain_text("Sealed and cool")
    expect(history.get_by_text("Device time", exact=True)).to_have_count(2)
    expect(history.get_by_text("Recorded by laboratory", exact=True)).to_have_count(2)
    copy = tmp_path / "paired.pdf"
    save_download(browser, link.click, copy)
    text = pdf_text(copy)
    assert "Confirmed" in text and "Caps closed" in text and "Sealed and cool" in text
    assert events.count() == 2 and not shipment.order.samples.exists()


def test_intake_refuses_late_entry_then_revocation_clears_only_local_copy(
    page, new_context, demo, accepted_shipment, settings
):
    sender = User.objects.get(username="demo_client")
    receiver = seed_second_sampler(demo.password)
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    sample = snapshot.data["samples"][0]
    codes = [code for row in sample["containers"] for code in row["bottle_codes"]]
    _register_browser(page, demo.password, "Creek phone")
    prepare(page, shipment)
    browser = new_context().new_page()
    sign_in(browser, receiver.username, demo.password)
    browser.goto(reverse("field:device"))
    field(browser, "Device name").fill("Site tablet")
    browser.get_by_role("button", name="Register this browser").click()
    expect(browser.locator(".vr-page-meta .vr-status")).to_have_text("Active")
    device = FieldDevice.objects.get(owner=receiver)
    prepare(browser, shipment)
    waiting = capture(browser, "receiver", sender, codes, "Not yet delivered")
    first = open_field_connected(capture(page, "sender", receiver, codes, "Seal intact"))
    first.locator("[data-transfer-recovery]").get_by_role(
        "button", name="Send transfer", exact=True
    ).click()
    expect(first.locator("[data-transfer-recovery]")).to_contain_text("Your entry was recorded.")
    staff = new_context().new_page()
    sign_in(staff, "demo_custodian", demo.password)
    staff.goto(reverse("commercial:submission-detail", args=[shipment.pk]))
    staff.get_by_role("link", name=f"Receive {sample['client_sample_id']}", exact=True).click()
    receipt = staff.get_by_role("dialog", name="Receive sample", exact=True)
    expect(receipt).to_contain_text("Unpaired · Awaiting receiver")
    expect(receipt).not_to_contain_text("Last confirmed receiving sampler")
    inspect_shipment(receipt)
    receipt.get_by_role("button", name="Receive sample", exact=True).click()
    expect(receipt).to_be_hidden()
    assert shipment.samples.get(pk=sample["id"]).sample_id
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 0
    client = open_field_connected(waiting)
    panel = client.locator("[data-transfer-recovery]")
    send = panel.get_by_role("button", name="Send transfer", exact=True)
    send.click()
    expect(panel).to_contain_text("A bottle is unavailable.")
    expect(panel).to_contain_text("The saved transfer is still on this device.")
    client.reload()
    expect(panel).to_contain_text("A bottle is unavailable.")
    panel.get_by_text("View saved transfer").click()
    expect(panel).to_contain_text("Not yet delivered")
    field_devices.revoke_device(
        actor=User.objects.get(username="demo_custodian"), pk=device.pk, reason="Lost"
    )
    send.click()
    expect(panel).to_contain_text("This browser registration was revoked.")
    expect(panel).not_to_contain_text("Not yet delivered")
    _wait_for_handover_purge(
        client, collection_scope(device), database="vr-field-sampler-transfers"
    )
    [record] = transfers.transfers(shipment, snapshot.pk)
    assert record.pending and record.offer.actor_id == sender.pk and not record.receipt


def test_offline_transfer_list_shows_sent_without_reply_and_unsent(page, demo, accepted_shipment):
    receiver = seed_second_sampler(demo.password)
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    sample = snapshot.data["samples"][0]
    first, second = [code for row in sample["containers"] for code in row["bottle_codes"]]
    _register_browser(page, demo.password, "Field phone")
    prepare(page, shipment)
    saved = capture(page, "sender", receiver, [first], "First bottle")
    client = open_field_connected(saved)
    delivery = reverse("field:deliver-transfer", args=[shipment.pk, snapshot.number])
    client.route(f"**{delivery}", lambda route: route.abort(), times=1)
    panel = client.locator("[data-transfer-recovery]")
    panel.get_by_role("button", name="Send transfer", exact=True).click()
    expect(panel).to_contain_text("Delivery is unconfirmed.")
    both = capture(client, "sender", receiver, [second], "Second bottle")
    reopened = launch_field_offline(both)
    summary = reopened.locator("[data-field-offline-transfers]")
    expect(summary).to_contain_text("Not sent to the laboratory (1)")
    expect(summary).to_contain_text("Delivery unconfirmed (1)")
    expect(summary.get_by_role("button")).to_have_count(1)
    assert not AuditEvent.objects.filter(action__in=transfers.OFFLINE_ACTIONS).exists()


def test_expiry_closes_the_blank_form_but_keeps_saved_observations(
    page, demo, accepted_shipment, settings
):
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 1
    page.clock.install()
    receiver = seed_second_sampler(demo.password)
    shipment = accepted_shipment
    sample = shipment.snapshots.get().data["samples"][0]
    codes = [code for row in sample["containers"] for code in row["bottle_codes"]]
    _register_browser(page, demo.password, "Field tablet")
    prepare(page, shipment)
    offline = capture(page, "sender", receiver, codes, "Saved before expiry")
    form = offline.locator("[data-field-transfer] form")
    condition = field(form, "Bottle condition")
    condition.fill("Unsaved observation")
    offline.clock.fast_forward(timedelta(days=1, minutes=1) // timedelta(milliseconds=1))
    expect(offline.locator("[data-field-offline-status]")).to_contain_text(
        "Offline access has expired."
    )
    copy = offline.locator("[data-field-transcription]")
    expect(copy).to_contain_text("Copy any unsaved details")
    expect(field(copy, "Bottle condition")).to_have_value("Unsaved observation")
    expect(copy.locator("[data-transfer-save]")).to_be_hidden()
    expired = launch_field_offline(offline.context.new_page())
    expect(expired.locator("[data-field-offline-transfers]")).to_be_hidden()
    expect(expired.get_by_role("main")).not_to_contain_text("Saved before expiry")
    client = open_field_connected(expired)
    sign_out(client, "^demo_client")
    sign_in(client, "demo_client", demo.password)
    client.goto(reverse("field:device"))
    panel = client.locator("[data-transfer-recovery]")
    panel.get_by_text("View saved transfer").click()
    expect(panel).to_contain_text("Saved before expiry")
    panel.get_by_role("button", name="Send transfer", exact=True).click()
    expect(panel).to_contain_text("Your entry was recorded.")
    event = AuditEvent.objects.get(action=transfers.OFFLINE_OFFER)
    assert event.after["condition"] == "Saved before expiry"


@pytest.mark.parametrize("offline", [False, True], ids=["inline", "reopened"])
def test_bottle_search_alone_leaves_transfer_blank(
    page, demo, accepted_shipment, settings, offline
):
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 1
    page.clock.install()
    seed_second_sampler(demo.password)
    _register_browser(page, demo.password, "Field tablet")
    prepare(page, accepted_shipment)
    if offline:
        page = launch_field_offline(page)
        page.locator("[data-field-offline-transfer]").click()
    form = page.locator("[data-field-transfer] form")
    expect(form.get_by_role("button", name="Save transfer on device")).to_be_enabled()
    search = form.get_by_role("combobox", name="Bottles transferred")
    search.fill("unused search")
    search.press("Escape")
    expect(form.locator("select[name=bottle_codes] option:checked")).to_have_count(0)
    can_leave = page.evaluate("window.dispatchEvent(new Event('beforeunload', {cancelable: true}))")

    page.clock.fast_forward(timedelta(days=1, minutes=1) // timedelta(milliseconds=1))
    expect(page.locator("[data-field-transfer]")).to_have_count(0)
    expect(page.locator("[data-field-transcription]")).to_have_count(0)
    assert can_leave


def test_inline_transfer_warns_before_leaving_until_saved(page, demo, accepted_shipment):
    receiver = seed_second_sampler(demo.password)
    sample = accepted_shipment.snapshots.get().data["samples"][0]
    codes = [code for row in sample["containers"] for code in row["bottle_codes"]]
    _register_browser(page, demo.password, "Field tablet")
    prepare(page, accepted_shipment)
    form = page.locator("[data-field-transfer] form")
    pick(field(form, "Bottles transferred"), codes)
    assert not page.evaluate("window.dispatchEvent(new Event('beforeunload', {cancelable: true}))")
    condition = field(form, "Bottle condition")
    condition.fill("Caps dry, ice intact")
    save = form.get_by_role("button", name="Save transfer on device")
    save.click()
    expect(form).to_contain_text("Choose your part in this transfer.")

    prompts = []

    def stay(dialog):
        prompts.append(dialog.type)
        dialog.dismiss()

    page.on("dialog", stay)
    leave = page.locator("[data-open-transfer]")
    leave.click()
    assert prompts == ["beforeunload"]
    expect(condition).to_have_value("Caps dry, ice intact")

    pick(field(form, "Your part in the transfer"), "sender")
    pick(field(form, "Other sampler"), str(receiver.pk))
    save.click()
    expect(page.locator("[data-transfer-status]")).to_contain_text("Transfer saved on this device.")
    leave.click()
    expect(page.locator("[data-transfer-recovery]")).to_contain_text(accepted_shipment.number)
    assert prompts == ["beforeunload"]


def test_inline_preparation_preserves_only_unsaved_input_until_sign_out(
    page, demo, accepted_shipment, settings
):
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 1
    page.clock.install()
    seed_second_sampler(demo.password)
    _register_browser(page, demo.password, "Field tablet")
    prepare(page, accepted_shipment)
    form = page.locator("[data-field-transfer] form")
    field(form, "Bottle condition").fill("Caps dry, ice intact")
    page.clock.fast_forward(timedelta(days=1, minutes=1) // timedelta(milliseconds=1))
    copy = page.locator("[data-field-transcription]")
    expect(copy).to_contain_text("Copy any unsaved details")
    expect(page.locator("[data-transfer-saved]")).to_have_count(0)
    expect(page.locator("[data-transfer-save]")).to_be_hidden()
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    condition = field(copy, "Bottle condition")
    expect(condition).to_have_value("Caps dry, ice intact")
    expect(condition).not_to_be_editable()
    other_tab = page.context.new_page()
    other_tab.goto(reverse("field:device"))
    sign_out(other_tab, "^demo_client")
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(copy).to_have_count(0)
    expect(page.locator("[data-field-transfer]")).to_have_count(0)
    assert not AuditEvent.objects.filter(action__in=transfers.OFFLINE_ACTIONS).exists()
