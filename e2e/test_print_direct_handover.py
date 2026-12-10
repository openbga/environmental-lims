"""Print a saved direct transfer from its original registered browser."""

from datetime import timedelta
from hashlib import sha256

import pytest
from conftest import Lab
from django.urls import reverse
from django.utils import timezone
from helpers import HANDOVER_PRINT as PRINT
from helpers import HANDOVER_PRINT_HOOK, LAB_TZ, field, pick, print_handover_pdf
from playwright.sync_api import Page, expect
from test_direct_intake_handover import ACTION, CONDITION, DEVICE, SEALS
from test_dispatch_photos import photo_file
from test_field_collection import wait_for_browser_value
from test_field_dispatch import _register_browser
from test_field_dispatch import accepted_shipment as accepted_shipment
from test_field_handover_access import _wait_for_handover_purge
from test_offline_direct_handover import SAVE, SAVED, SEND
from test_prepared_direct_handover import (
    bottle_codes,
    open_connected_handover,
    open_prepared_handover,
    prepare_handover,
)
from test_prepared_field_samples import launch_field_offline, open_field_connected

from accounts.models import User
from commercial import field_devices
from commercial.field_collection_access import SCOPE_HEADER, STATE_HEADER
from commercial.models import FieldDevice
from core.models import AuditEvent
from receipt.models import CustodyEvent
from receipt.services import custody_name

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.only_browser("chromium")]

PAPER_TITLE = "Saved direct handover"
UNSAVED_CONDITION = "Synthetic condition only in the open form"

READ_SAVED_HANDOVER = """() => new Promise((resolve, reject) => {
    const open = indexedDB.open('vr-field-direct-handovers');
    open.onerror = () => reject(open.error);
    open.onsuccess = () => {
        const db = open.result;
        const tx = db.transaction('handovers');
        const rows = tx.objectStore('handovers').getAll();
        tx.onabort = () => { db.close(); reject(tx.error); };
        tx.oncomplete = async () => {
            db.close();
            if (rows.result.length !== 1) {
                reject(new Error('Expected exactly one saved direct handover'));
                return;
            }
            const [entry] = rows.result;
            if (entry.photoBlob) {
                const bytes = await entry.photoBlob.arrayBuffer();
                entry.photoBlob = Array.from(new Uint8Array(bytes));
            }
            resolve(entry);
        };
    };
})"""


@pytest.mark.parametrize("origin", ["connected", "prepared-offline"])
def test_saved_direct_handover_prints_from_capture_and_connected_recovery(
    page: Page, demo: Lab, accepted_shipment, settings, tmp_path, origin
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    sample, sibling = snapshot.data["samples"][:2]
    codes = bottle_codes(sample)
    handover_path = reverse(
        "field:direct-handover", args=[shipment.pk, snapshot.number, sample["id"]]
    )
    events = AuditEvent.objects.filter(object_id=str(shipment.pk))
    context = page.context
    context.add_init_script(HANDOVER_PRINT_HOOK)
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 1
    page.clock.install()
    _register_browser(page, demo.password, DEVICE)
    form = open_connected_handover(page, shipment, snapshot, sample)
    offline = origin == "prepared-offline"
    if offline:
        prepare_handover(form)
        page = launch_field_offline(page)
        form = open_prepared_handover(page, shipment, snapshot, sample)

    handover_posts = []
    print_checks = []

    def observe_request(request):
        if request.method == "POST" and "/handover/" in request.url:
            handover_posts.append(request.url)
        if request.method == "HEAD" and "?delivery_id=" in request.url:
            print_checks.append(request.url)

    context.on("request", observe_request)
    print_button = form.get_by_role("button", name=PRINT, exact=True)
    save = form.get_by_role("button", name=SAVE, exact=True)
    expect(save).to_be_enabled()
    expect(print_button).to_be_hidden()
    save.press("Enter")
    expect(form.get_by_text("Review the highlighted fields", exact=False)).to_be_visible()
    expect(print_button).to_be_hidden()
    field(form, "Bottle condition").fill(CONDITION)
    field(form, "Observed seal numbers").fill(SEALS)
    image = photo_file("synthetic-direct-seal.png", "PNG", "darkgreen")
    photo_status = "None saved"
    if offline:
        pick(field(form, "Photo type"), "seal")
        field(form, "Photo file").set_input_files(image)
        photo_status = "Custody seal · Saved on this device"
    # The prepared form rejects a clock moving behind its last checkpoint.
    captured = (timezone.now() + timedelta(seconds=2)).replace(microsecond=123000)
    page.clock.set_fixed_time(captured)
    save.press("Enter")
    expect(print_button).to_be_enabled()
    original = page.evaluate(READ_SAVED_HANDOVER)
    saved_time = captured.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    local_time = captured.astimezone(LAB_TZ)
    offset = local_time.strftime("%z")
    expected_observations = {
        "condition": CONDITION,
        "seal_numbers": SEALS,
        "bottle_codes": codes,
        "handed_over_at": saved_time,
        "offset_minutes": local_time.utcoffset() // timedelta(minutes=1),
    }
    if offline:
        expected_observations["photo"] = {
            "kind": "seal",
            "sha256": sha256(image["buffer"]).hexdigest(),
        }
        assert original["photoBlob"] == list(image["buffer"])
    assert original["observations"] == expected_observations
    assert original["clientSampleId"] == sample["client_sample_id"]
    target = f"{handover_path}?delivery_id={original['delivery_id']}"

    def check_response(response):
        return response.request.method == "HEAD" and response.url.endswith(target)

    def assert_access(response, status, state):
        assert response.status == status
        assert response.headers[STATE_HEADER.lower()] == state
        assert response.request.headers[SCOPE_HEADER.lower()] == original["scope"]

    def print_copy(page, button, filename, paper_size):
        def check_sheet(sheet):
            expect(sheet.locator("time")).to_have_attribute("datetime", saved_time)
            expect(sheet.locator("[data-handover-photo]")).to_have_text(photo_status)
            assert sheet.get_by_text(SEALS, exact=True).inner_text() == SEALS

        printed = print_handover_pdf(
            page,
            button,
            tmp_path / filename,
            title=PAPER_TITLE,
            paper_size=paper_size,
            check_sheet=check_sheet,
        )
        compact = "".join(printed.split())
        for value in (
            PAPER_TITLE,
            "Local copy. Delivery to the laboratory is unconfirmed.",
            "Physical receipt requires separate confirmation by the receiving custodian.",
            shipment.number,
            snapshot.data["coc_reference"],
            sample["client_sample_id"],
            f"Accepted version {snapshot.number}",
            custody_name(shipment.created_by),
            DEVICE,
            "Device handover time (UTC)",
            saved_time,
            f"UTC{offset[:3]}:{offset[3:]}",
            *codes,
            CONDITION,
            "Handover photo",
            photo_status,
        ):
            assert "".join(value.split()) in compact
        assert SEALS in printed
        for value in (
            sibling["client_sample_id"],
            *bottle_codes(sibling),
            UNSAVED_CONDITION,
            "Carrier",
            "Tracking number",
            image["name"],
            "Sign out",
            ACTION,
            SAVE,
            PRINT,
            SEND,
            "Record handover",
            "Discard saved handover",
            original["delivery_id"],
        ):
            assert "".join(value.split()) not in compact
        assert page.evaluate(READ_SAVED_HANDOVER) == original
        assert not handover_posts
        assert not events.filter(
            action__in=("submission.direct_handover", "submission.sample_received")
        ).exists()
        assert not shipment.order.samples.exists()
        assert not CustodyEvent.objects.filter(sample__order=shipment.order).exists()

    # The paper uses the committed local observations even if the form changes.
    condition = field(form, "Bottle condition")
    condition.evaluate("(control, value) => control.value = value", UNSAVED_CONDITION)
    page.clock.set_fixed_time(captured + timedelta(hours=1))
    if offline:
        print_copy(page, print_button, "prepared-offline.pdf", "A4")
        page = launch_field_offline(page)
        form = open_prepared_handover(page, shipment, snapshot, sample)
        print_button = form.get_by_role("button", name=PRINT, exact=True)
        expect(print_button).to_be_enabled()
        print_copy(page, print_button, "reopened-offline.pdf", "Letter")
        assert not print_checks

        page.evaluate("delete document.body.dataset.printInvoked")
        page.clock.fast_forward(timedelta(days=1, minutes=1) // timedelta(milliseconds=1))
        expect(page.get_by_text("Offline access has expired.", exact=False)).to_be_visible()
        expect(print_button).to_have_count(0)
        expect(page.locator("body")).not_to_have_attribute("data-print-invoked", "yes")
        expect(page.locator("[data-field-print-sheet]")).to_have_count(0)
    else:
        with page.expect_response(check_response) as checked:
            print_copy(page, print_button, "connected-form.pdf", "Letter")
        assert_access(checked.value, 204, "unconfirmed")
        expect(condition).to_have_value(UNSAVED_CONDITION)

    device = open_field_connected(page)
    saved = device.get_by_role("region", name=SAVED, exact=True)
    saved.get_by_text("View saved handover", exact=True).click()
    recovery_print = saved.get_by_role("button", name=PRINT, exact=True)
    with device.expect_response(check_response) as checked:
        print_copy(device, recovery_print, "field-device.pdf", "Letter")
    assert_access(checked.value, 204, "unconfirmed")
    expect(saved.get_by_role("button", name=SEND, exact=True)).to_be_enabled()

    if not offline:
        registration = FieldDevice.objects.get(owner=shipment.created_by)
        field_devices.revoke_device(
            actor=User.objects.get(username="demo_custodian"),
            pk=registration.pk,
            reason="Retired synthetic print tablet.",
        )
        device.evaluate("delete document.body.dataset.printInvoked")
        with device.expect_response(check_response) as revoked:
            recovery_print.press("Enter")
        assert_access(revoked.value, 403, "registration-revoked")
        expect(saved).to_contain_text("This browser registration was revoked.")
        expect(recovery_print).to_have_count(0)
        expect(saved).not_to_contain_text(sample["client_sample_id"])
        expect(device.locator("body")).not_to_have_attribute("data-print-invoked", "yes")
        _wait_for_handover_purge(device, original["scope"], database="vr-field-direct-handovers")


@pytest.mark.browser_context_args(service_workers="block")
@pytest.mark.parametrize("refusal", ["inaccessible-sample", "recorded-delivery"])
def test_capture_remembers_a_connected_print_refusal_when_offline(
    page: Page, demo: Lab, accepted_shipment, refusal
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    sample = snapshot.data["samples"][0]
    path = reverse("field:direct-handover", args=[shipment.pk, snapshot.number, sample["id"]])
    page.add_init_script(HANDOVER_PRINT_HOOK)
    _register_browser(page, demo.password, DEVICE)
    form = open_connected_handover(page, shipment, snapshot, sample)
    save = form.get_by_role("button", name=SAVE, exact=True)
    expect(save).to_be_enabled()
    context = page.context
    context.set_offline(True)
    page.wait_for_function("!navigator.onLine")
    field(form, "Bottle condition").fill(CONDITION)
    save.click()
    print_button = form.get_by_role("button", name=PRINT, exact=True)
    expect(print_button).to_be_enabled()
    original = page.evaluate(READ_SAVED_HANDOVER)
    target = f"{path}?delivery_id={original['delivery_id']}"

    def delivery_check(response):
        return response.request.method == "HEAD" and response.url.endswith(target)

    if refusal == "inaccessible-sample":

        def plain_check(request):
            return request.method == "HEAD" and request.url.endswith(path)

        def inaccessible(route):
            if plain_check(route.request):
                route.fulfill(status=404)
            else:
                route.continue_()

        page.route(f"**{path}", inaccessible)
        with page.expect_response(lambda response: plain_check(response.request)) as verified:
            context.set_offline(False)
        assert verified.value.status == 404
        assert verified.value.request.headers[SCOPE_HEADER.lower()] == original["scope"]
        message = "This sample is unavailable for direct handover."
        flag = "printAccessUnavailable"
    else:
        context.set_offline(False)
        device = context.new_page()
        device.goto(reverse("field:device"))
        saved = device.get_by_role("region", name=SAVED, exact=True)
        send = saved.get_by_role("button", name=SEND, exact=True)
        delivery_path = reverse(
            "field:deliver-direct-handover", args=[shipment.pk, snapshot.number, sample["id"]]
        )

        def lose_committed_reply(route):
            try:
                response = route.fetch(max_redirects=0)
            finally:
                route.abort()
            assert response.status == 200
            assert response.json() == {"delivery_id": original["delivery_id"]}

        device.route(f"**{delivery_path}", lose_committed_reply, times=1)
        send.click()
        expect(saved).to_contain_text("Delivery is unconfirmed.")
        with device.expect_response(delivery_check) as verified:
            saved.get_by_role("button", name=PRINT, exact=True).click()
        assert verified.value.status == 204
        assert verified.value.headers[STATE_HEADER.lower()] == "recorded"
        message = "The laboratory already recorded this delivery identifier."
        flag = "deliveryRecorded"
        expect(saved).to_contain_text(message)
        expect(send).to_be_enabled()
        expect(device.locator("body")).not_to_have_attribute("data-print-invoked", "yes")

    wait_for_browser_value(
        page,
        f"async () => Number(Boolean((await ({READ_SAVED_HANDOVER})()).{flag}))",
        1,
        "connected print refusal remembered",
    )
    context.set_offline(True)
    page.wait_for_function("!navigator.onLine")
    expect(print_button).to_be_disabled()
    expect(form).to_contain_text(message)
    expect(page.locator("body")).not_to_have_attribute("data-print-invoked", "yes")
    expect(page.locator("[data-field-print-sheet]")).to_have_count(0)
    retained = page.evaluate(READ_SAVED_HANDOVER)
    assert retained[flag]
    for field_name, original_value in original.items():
        assert retained[field_name] == original_value
    if refusal == "recorded-delivery":
        assert retained[flag] is True
        event = AuditEvent.objects.get(
            object_id=str(shipment.pk), action="submission.direct_handover"
        )
        assert event.after["delivery_id"] == original["delivery_id"]
    else:
        # A fresh access check can clear a former refusal for the still-unsent entry.
        page.unroute(f"**{path}", inaccessible)
        with page.expect_response(lambda response: plain_check(response.request)) as restored:
            context.set_offline(False)
        assert restored.value.status == 204
        with page.expect_response(delivery_check) as available:
            print_button.press("Enter")
        assert available.value.status == 204
        assert available.value.headers[STATE_HEADER.lower()] == "unconfirmed"
        expect(page.locator("body")).to_have_attribute("data-print-invoked", "yes")
        page.evaluate("window.dispatchEvent(new Event('afterprint'))")
        assert page.evaluate(READ_SAVED_HANDOVER) == original

        page.evaluate("delete document.body.dataset.printInvoked")
        context.set_offline(True)
        page.wait_for_function("!navigator.onLine")
        expect(print_button).to_be_enabled()
        print_button.press("Enter")
        expect(page.locator("body")).to_have_attribute("data-print-invoked", "yes")
        page.evaluate("window.dispatchEvent(new Event('afterprint'))")
        assert page.evaluate(READ_SAVED_HANDOVER) == original
