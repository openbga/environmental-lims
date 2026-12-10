"""Recover a direct handover from the registered browser and receive it at intake."""

from datetime import datetime
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from conftest import Lab
from django.urls import reverse
from django.utils import timezone
from helpers import HANDOVER_PRINT, HANDOVER_PRINT_HOOK, field, make_user, sign_in, sign_out
from playwright.sync_api import Page, Route, expect
from test_commercial_intake import inspect_shipment
from test_direct_intake_handover import ACTION, CONDITION, CONFIRM, DEVICE, SEALS
from test_field_dispatch import _register_browser
from test_field_dispatch import accepted_shipment as accepted_shipment
from test_field_handover_access import _wait_for_handover_purge

from accounts.models import User
from commercial import field_devices
from commercial.field_collection_access import STATE_HEADER, collection_scope
from commercial.models import FieldDevice
from core.models import AuditEvent

# Use Playwright's request interception to lose the reply after the server commits.
pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.only_browser("chromium"),
    pytest.mark.browser_context_args(service_workers="block"),
]

SAVE = "Save handover on this device"
SEND = "Send handover"
SAVED = "Saved direct handovers"
PENDING = "Pending laboratory confirmation"


def expect_time(panel, label, timestamp):
    stamp = panel.get_by_text(label, exact=True).locator("xpath=following-sibling::dd/time")
    expect(stamp).to_be_visible()
    assert datetime.fromisoformat(stamp.get_attribute("datetime")) == timestamp


def test_saved_direct_handover_recovers_after_sign_in_and_a_lost_reply_then_intake_receives(
    page: Page, new_context, demo: Lab, accepted_shipment, settings
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    declared, unrelated = snapshot.data["samples"][:2]
    sample_id = declared["client_sample_id"]
    codes = [code for group in declared["containers"] for code in group["bottle_codes"]]
    other_code = unrelated["containers"][0]["bottle_codes"][0]
    client_path = reverse("client_commercial:submission-detail", args=[shipment.pk])
    staff_path = reverse("commercial:submission-detail", args=[shipment.pk])
    device_path = reverse("field:device")
    handover_args = [shipment.pk, snapshot.number, declared["id"]]
    handover_path = reverse("field:direct-handover", args=handover_args)
    delivery_path = reverse("field:deliver-direct-handover", args=handover_args)
    events = AuditEvent.objects.filter(object_id=str(shipment.pk))
    handovers = events.filter(action="submission.direct_handover")
    receipts = events.filter(action="submission.sample_received")
    context = page.context
    context.add_init_script(HANDOVER_PRINT_HOOK)

    _register_browser(page, demo.password, DEVICE)
    original = FieldDevice.objects.get(owner=shipment.created_by)
    page.goto(client_path)
    panel = page.get_by_role("region", name="Direct handovers", exact=True)
    trigger = panel.get_by_role("link", name=f"{ACTION} for {sample_id}", exact=True)
    expect(trigger).to_have_attribute("href", handover_path)
    trigger.click()
    dialog = page.get_by_role("dialog", name=ACTION, exact=True)
    save = dialog.get_by_role("button", name=SAVE, exact=True)
    record = dialog.get_by_role("button", name="Record handover", exact=True)
    expect(save).to_be_enabled()
    expect(record).to_be_enabled()
    for value in (sample_id, *codes):
        expect(dialog).to_contain_text(value)
    expect(dialog).not_to_contain_text(other_code)

    captured = timezone.now()
    captured = captured.replace(microsecond=captured.microsecond // 1000 * 1000)
    page.clock.set_fixed_time(captured)
    context.set_offline(True)
    page.wait_for_function("!navigator.onLine")
    offline_posts = []

    def observe_offline(request):
        if request.method == "POST":
            offline_posts.append(request.url)

    page.on("request", observe_offline)
    field(dialog, "Bottle condition").fill(CONDITION)
    field(dialog, "Observed seal numbers").fill(SEALS)
    save.press("Enter")
    expect(dialog.get_by_text("Handover saved on this device.", exact=False)).to_be_visible()
    assert not offline_posts
    assert not handovers.exists() and not receipts.exists() and not shipment.order.samples.exists()
    expect(record).to_be_disabled()
    context.set_offline(False)
    page.wait_for_function("navigator.onLine")
    expect(record).to_be_disabled()
    page.close()

    reopened = context.new_page()
    reopened.goto(device_path)
    saved = reopened.get_by_role("region", name=SAVED, exact=True)
    send = saved.get_by_role("button", name=SEND, exact=True)
    expect(send).to_be_enabled()

    # A different signed-in sampler on this browser cannot open the saved entry,
    # even when both accounts belong to the same client.
    sign_out(reopened, "^demo_client")
    other = make_user("other_direct_sampler", demo.password, client=shipment.created_by.client)
    sign_in(reopened, other.username, demo.password)
    reopened.goto(device_path)
    field(reopened, "Device name").fill("Other direct handover registration")
    reopened.get_by_role("button", name="Register this browser", exact=True).click()
    expect(reopened.locator(".vr-page-meta .vr-status")).to_have_text("Active")
    assert FieldDevice.objects.get(owner=other).browser_id == original.browser_id
    expect(
        saved.get_by_text("No direct handovers are saved on this device.", exact=True)
    ).to_be_visible()
    expect(send).to_have_count(0)
    expect(saved.get_by_role("button", name=HANDOVER_PRINT, exact=True)).to_have_count(0)
    expect(saved).not_to_contain_text(sample_id)

    # An old capture can be recovered by its owner even when offline capture is
    # disabled for the new sign-in.
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 0
    sign_out(reopened, "^E2E other_direct_sampler")
    sign_in(reopened, shipment.created_by.username, demo.password)
    reopened.goto(device_path)
    expect(send).to_be_enabled()
    saved.get_by_text("View saved handover", exact=True).click()
    for value in (shipment.number, sample_id, *codes, CONDITION, SEALS, DEVICE):
        expect(saved).to_contain_text(value)
    expect_time(saved, "Device handover time (UTC)", captured)
    assert not handovers.exists()

    attempted = []

    def lose_reply(route: Route):
        try:
            response = route.fetch(max_redirects=0)
            attempted.append((route.request.post_data, response.status, response.json()))
        finally:
            route.abort()

    reopened.route(f"**{delivery_path}", lose_reply, times=1)
    send.press("Enter")
    expect(saved).to_contain_text("Delivery is unconfirmed.")
    expect(send).to_be_enabled()
    expect(saved).to_contain_text(sample_id)
    [(original_payload, status, confirmation)] = attempted
    assert status == 200 and UUID(confirmation["delivery_id"]).version == 4
    handover = handovers.get()
    recorded = handover.occurred_at
    assert captured < recorded
    assert not receipts.exists() and not shipment.order.samples.exists()

    print_url = f"{handover_path}?delivery_id={confirmation['delivery_id']}"
    with reopened.expect_response(
        lambda response: response.request.method == "HEAD" and response.url.endswith(print_url)
    ) as check:
        saved.get_by_role("button", name=HANDOVER_PRINT, exact=True).press("Enter")
    assert check.value.status == 204
    assert check.value.headers[STATE_HEADER.lower()] == "recorded"
    expect(saved).to_contain_text("The laboratory already recorded this delivery identifier.")
    expect(reopened.locator("body")).not_to_have_attribute("data-print-invoked", "yes")
    expect(reopened.locator("[data-field-print-sheet]")).to_have_count(0)
    expect(send).to_be_enabled()
    assert handovers.get() == handover

    reopened.reload()
    expect(send).to_be_enabled()
    with reopened.expect_response(
        lambda response: response.request.method == "POST" and response.url.endswith(delivery_path)
    ) as retry:
        send.press("Enter")
    assert retry.value.status == 200
    assert retry.value.json() == confirmation
    assert retry.value.request.post_data == original_payload
    expect(saved).to_contain_text("Direct handover recorded.")
    expect(send).to_have_count(0)
    repeated = handovers.get()
    assert repeated.pk == handover.pk and repeated.occurred_at == recorded

    reopened.goto(client_path)
    expect(
        reopened.get_by_role("link", name=f"{ACTION} for {sample_id}", exact=True)
    ).to_have_count(0)
    client_history = reopened.get_by_role("region", name="Direct handovers", exact=True)
    assert not receipts.exists() and not shipment.order.samples.exists()

    staff = new_context().new_page()
    sign_in(staff, "demo_custodian", demo.password)
    staff.goto(staff_path)
    staff_history = staff.get_by_role("region", name="Direct handovers", exact=True)
    for history in (client_history, staff_history):
        for value in (PENDING, *codes, CONDITION, SEALS):
            expect(history).to_contain_text(value)
        expect_time(history, "Handed over (device clock)", captured)
        expect_time(history, "Recorded by laboratory", recorded)

    staff.get_by_role("link", name=f"Receive {sample_id}", exact=True).press("Enter")
    receipt = staff.get_by_role("dialog", name="Receive sample", exact=True)
    evidence = receipt.get_by_role("region", name="Direct handover from the sampler")
    expect_time(evidence, "Handed over (device clock)", captured)
    expect_time(evidence, "Recorded by laboratory", recorded)
    inspect_shipment(receipt, relinquished_by=handover.after["sampler_name"])
    received = recorded.astimezone(ZoneInfo(settings.TIME_ZONE)).replace(second=0, microsecond=0)
    field(receipt, "Received at").fill(received.strftime("%Y-%m-%d %H:%M"))
    for index, code in enumerate(codes, 1):
        container = receipt.get_by_role("group", name=f"Container {index}", exact=True)
        field(container, "Planned bottle code").fill(code)
    receipt.get_by_role("checkbox", name=CONFIRM, exact=True).check()
    receipt.get_by_role("button", name="Receive sample", exact=True).press("Enter")
    expect(receipt).to_be_hidden()
    lab_sample = shipment.order.samples.get()
    expect(
        staff.get_by_role("link", name=f"Received as {lab_sample.lab_id}", exact=True)
    ).to_be_visible()
    physical_receipt = receipts.get()
    assert physical_receipt.actor_id != handover.actor_id
    assert physical_receipt.occurred_at > recorded
    assert physical_receipt.after["direct_handover"]["handover_id"] == str(handover.pk)
    reopened.reload()
    for history in (client_history, staff_history):
        expect(history).to_contain_text("Confirmed by laboratory")
        expect_time(history, "Received at", received)


def test_direct_handover_dialog_purges_an_observation_after_device_revocation(
    page: Page, demo: Lab, accepted_shipment
):
    shipment = accepted_shipment
    client_path = reverse("client_commercial:submission-detail", args=[shipment.pk])
    sample_id = shipment.snapshots.get().data["samples"][0]["client_sample_id"]
    _register_browser(page, demo.password, DEVICE)
    original = FieldDevice.objects.get(owner=shipment.created_by)
    page.goto(client_path)
    trigger = page.get_by_role("link", name=f"{ACTION} for {sample_id}", exact=True)
    trigger.click()
    dialog = page.get_by_role("dialog", name=ACTION, exact=True)
    save = dialog.get_by_role("button", name=SAVE, exact=True)
    expect(save).to_be_enabled()
    page.context.set_offline(True)
    page.wait_for_function("!navigator.onLine")
    field(dialog, "Bottle condition").fill(CONDITION)
    save.press("Enter")
    expect(dialog.get_by_text("Handover saved on this device.", exact=False)).to_be_visible()
    dialog.get_by_role("button", name="Close form", exact=True).click()
    expect(dialog).to_be_hidden()

    field_devices.revoke_device(
        actor=User.objects.get(username="demo_custodian"),
        pk=original.pk,
        reason="Retired direct handover tablet.",
    )
    page.context.set_offline(False)
    # Open the direct dialog before visiting Field device, which would also purge the copy.
    trigger.click()
    expect(dialog).to_contain_text("Active field device required")
    expect(save).to_have_count(0)
    _wait_for_handover_purge(page, collection_scope(original), database="vr-field-direct-handovers")
    assert not AuditEvent.objects.filter(
        object_id=str(shipment.pk), action="submission.direct_handover"
    ).exists()


@pytest.mark.parametrize("action", ["send", "discard"])
def test_open_direct_handover_refreshes_after_another_tab_removes_its_local_copy(
    page: Page, demo: Lab, accepted_shipment, action, settings
):
    shipment = accepted_shipment
    shipment_url = reverse("client_commercial:submission-detail", args=[shipment.pk])
    sample = shipment.snapshots.get().data["samples"][0]["client_sample_id"]
    _register_browser(page, demo.password, DEVICE)
    page.goto(shipment_url)
    page.get_by_role("link", name=f"{ACTION} for {sample}", exact=True).click()
    dialog = page.get_by_role("dialog", name=ACTION, exact=True)
    save = dialog.get_by_role("button", name=SAVE, exact=True)
    record = dialog.get_by_role("button", name="Record handover", exact=True)
    expect(save).to_be_enabled()

    context = page.context
    context.set_offline(True)
    page.wait_for_function("!navigator.onLine")
    field(dialog, "Bottle condition").fill(CONDITION)
    save.press("Enter")
    copied = "Handover saved on this device. Open Field device while connected to send it."
    expect(dialog.get_by_text(copied, exact=True)).to_be_visible()

    context.set_offline(False)
    if action == "discard":
        settings.FIELD_OFFLINE_CAPTURE_DAYS = 0
        reopened = context.new_page()
        reopened.goto(shipment_url)
        reopened.get_by_role("link", name=f"{ACTION} for {sample}", exact=True).click()
        reopened_dialog = reopened.get_by_role("dialog", name=ACTION, exact=True)
        reopened_record = reopened_dialog.get_by_role("button", name="Record handover", exact=True)
        expect(reopened_dialog).to_contain_text("This sample has a handover saved on this device.")
        expect(reopened_dialog.get_by_role("link", name="Field device", exact=True)).to_be_visible()
        expect(reopened_record).to_be_disabled()
        expect(reopened_dialog.get_by_role("button", name=SAVE, exact=True)).to_be_disabled()

    device_tab = context.new_page()
    device_tab.goto(reverse("field:device"))
    saved = device_tab.get_by_role("region", name=SAVED, exact=True)
    send = saved.get_by_role("button", name=SEND, exact=True)
    expect(send).to_be_enabled()
    expect(dialog.get_by_text(copied, exact=True)).to_be_visible()
    if action == "send":
        send.click()
        expect(saved).to_contain_text("Direct handover recorded.")
    else:
        saved.get_by_role("button", name="Discard saved handover", exact=True).click()
        saved.get_by_role("button", name="Discard", exact=True).click()
        expect(saved).to_contain_text("Saved handover discarded from this device.")

    expect(dialog).to_contain_text("This handover is no longer saved on this device.")
    expect(dialog).to_contain_text("Reopen the submission and review its current status")
    expect(dialog.get_by_text(copied, exact=True)).to_have_count(0)
    expect(save).to_be_disabled()
    expect(record).to_be_disabled()
    assert AuditEvent.objects.filter(
        object_id=str(shipment.pk), action="submission.direct_handover"
    ).count() == (1 if action == "send" else 0)

    if action == "discard":
        expect(reopened_dialog).to_contain_text("This handover is no longer saved on this device.")
        reopened_dialog.get_by_role("button", name="Close form", exact=True).click()
        reopened.get_by_role("link", name=f"{ACTION} for {sample}", exact=True).click()
        expect(reopened_dialog).to_contain_text("Offline capture is unavailable for this sign-in.")
        expect(reopened_dialog.get_by_role("button", name=SAVE, exact=True)).to_be_disabled()
        expect(reopened_record).to_be_enabled()
