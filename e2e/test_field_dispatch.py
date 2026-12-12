"""A registered sampler hands selected bottles to a carrier before physical receipt."""

import re
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from conftest import Lab
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone
from helpers import expect_chosen, field, pick, sign_in, sign_out
from PIL import Image
from playwright.sync_api import Page, Request, Route, expect
from test_commercial_intake import inspect_shipment

from accounts.models import User
from commercial import field_devices, field_dispatch, submissions
from commercial.field_collection_access import STATE_HEADER
from commercial.models import Submission
from receipt.models import CustodyEvent

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def accepted_shipment(demo):
    call_command("seed_commercial_demo", verbosity=0)
    shipment = Submission.objects.get(coc_reference="TC-COC-2026-0301")
    return submissions.accept_submission(
        actor=User.objects.get(username="demo_custodian"),
        submission_id=shipment.pk,
        snapshot_number=shipment.snapshots.get().number,
    )


def _register_browser(page, password, name):
    sign_in(page, "demo_client", password)
    page.goto(reverse("field:device"))
    field(page, "Device name").fill(name)
    page.get_by_role("button", name="Register this browser").click()
    expect(page.locator(".vr-page-meta .vr-status")).to_have_text("Active")


def _save_handover_offline(page, shipment, selected, details, handed_over):
    page.goto(reverse("client_commercial:submission-detail", args=[shipment.pk]))
    action = "Record carrier dispatch"
    path = reverse("field:carrier-dispatch", args=[shipment.pk, shipment.snapshots.get().number])
    link = page.get_by_role("link", name=action, exact=True)
    expect(link).to_have_attribute("href", path)
    link.click()
    dialog = page.get_by_role("dialog", name=action, exact=True)
    save = dialog.get_by_role("button", name="Save handover on this device", exact=True)
    expect(save).to_be_enabled()
    page.clock.set_fixed_time(handed_over)
    page.context.set_offline(True)
    page.wait_for_function("!navigator.onLine")
    offline_posts = []

    def observe_offline(request: Request):
        if request.method == "POST":
            offline_posts.append(request.url)

    page.on("request", observe_offline)
    pick(field(dialog, "Bottles handed over"), selected)
    for label, value in details.items():
        field(dialog, label).fill(value)
    save.click()
    expect(dialog.get_by_text("Handover saved on this device", exact=False)).to_be_visible()
    assert not offline_posts
    page.remove_listener("request", observe_offline)


# The browser route must see the first delivery so it can drop the committed response.
@pytest.mark.browser_context_args(service_workers="block")
def test_saved_carrier_handover_reopens_and_retries_without_duplicate_dispatch(
    page: Page, demo: Lab, accepted_shipment
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    first, second = snapshot.data["samples"][:2]
    selected = [sample["containers"][0]["bottle_codes"][0] for sample in (first, second)]
    remaining = first["containers"][1]["bottle_codes"][0]
    device = "Synthetic offline handover tablet"
    details = {
        "Carrier": "Synthetic offline parcel carrier",
        "Tracking number": "000-OFFLINE-34",
        "Bottle condition": "Caps intact and cooler closed",
        "Observed seal numbers": "00041-A\n00042-B",
    }
    handed_over = (timezone.now() - timedelta(minutes=2)).replace(microsecond=123000)
    _register_browser(page, demo.password, device)
    context = page.context
    # A previously installed offline shell opens version 2 explicitly. Its unsent
    # collections must remain readable while another tab starts using handovers.
    expect(page.get_by_text("No collections are saved on this device.", exact=True)).to_be_visible()
    older_tab = context.new_page()
    older_tab.goto(reverse("portal:home"))
    legacy_observation = """write => new Promise((resolve, reject) => {
        const open = indexedDB.open("vr-field-collections", 2);
        open.onerror = () => reject(open.error);
        open.onsuccess = () => {
            const db = open.result;
            const tx = db.transaction("drafts", write ? "readwrite" : "readonly");
            const drafts = tx.objectStore("drafts");
            const key = ["synthetic-previous-field-session", "17", "9"];
            if (write) drafts.put({
                scope: key[0], submission_id: key[1], sample_id: key[2],
                fields: {collection_location: "Synthetic bridge"}
            });
            const record = drafts.get(key);
            tx.oncomplete = () => {
                db.close();
                resolve(record.result?.fields.collection_location);
            };
            tx.onabort = () => { db.close(); reject(tx.error); };
        };
    })"""
    assert older_tab.evaluate(legacy_observation, True) == "Synthetic bridge"
    delivery_path = reverse("field:deliver-carrier-dispatch", args=[shipment.pk, snapshot.number])
    posts = []

    def observe_posts(request: Request):
        if request.method == "POST" and request.url.endswith(delivery_path):
            posts.append(request)

    context.on("request", observe_posts)
    _save_handover_offline(page, shipment, selected, details, handed_over)
    assert older_tab.evaluate(legacy_observation, False) == "Synthetic bridge"
    older_tab.close()
    assert not posts
    assert not field_dispatch.dispatch_events(shipment).exists()
    page.close()

    context.set_offline(False)
    reopened = context.new_page()
    reopened.goto(reverse("field:device"))
    panel = reopened.get_by_role("region", name="Saved carrier handovers", exact=True)
    panel.get_by_text("View saved handover", exact=True).click()
    for value in (shipment.number, *selected, details["Tracking number"]):
        expect(panel).to_contain_text(value)
    send = panel.get_by_role("button", name="Send handover", exact=True)
    expect(send).to_be_enabled()
    assert not posts
    confirmations = []

    def lose_confirmation(route: Route):
        try:
            response = route.fetch(max_redirects=0)
            confirmations.append((response.status, response.json()))
        finally:
            route.abort()

    reopened.route(f"**{delivery_path}", lose_confirmation, times=1)
    printing = context.new_page()
    # A second tab may receive the storage event after a completed print check.
    printing.add_init_script("""window.addEventListener('storage', (event) => {
        if (event.key === 'vr-field-handover-changed') event.stopImmediatePropagation();
    }, true);""")
    printing.goto(reverse("field:device"))
    print_panel = printing.get_by_role("region", name="Saved carrier handovers", exact=True)
    racing_print = print_panel.get_by_role("button", name="Print saved handover", exact=True)
    expect(racing_print).to_be_enabled()
    printing.evaluate("() => { window.print = () => { window.handoverPrinted = true; }; }")
    print_path = reverse("field:carrier-dispatch", args=[shipment.pk, snapshot.number])
    print_check = re.compile(rf"{re.escape(print_path)}\?delivery_id=")

    def deliver_during_print_check(route: Route):
        check = route.fetch(max_redirects=0)
        assert check.status == 204
        assert check.headers[STATE_HEADER.lower()] == "unconfirmed"
        send.evaluate("button => button.click()")
        expect(panel).to_contain_text("Delivery is unconfirmed.")
        expect(racing_print).to_have_attribute("aria-busy", "true")
        route.fulfill(response=check)

    printing.route(print_check, deliver_during_print_check, times=1)
    before_send = timezone.now()
    with printing.expect_response(print_check):
        racing_print.press("Enter")
    expect(racing_print).not_to_have_attribute("aria-busy", "true")
    assert not printing.evaluate("Boolean(window.handoverPrinted)")
    printing.close()
    after_first_send = timezone.now()
    assert len(posts) == 1
    first_post = posts[0]
    payload = first_post.post_data_json
    assert first_post.url.endswith(delivery_path)
    assert UUID(payload["delivery_id"]).version == 4
    assert confirmations == [(200, {"delivery_id": payload["delivery_id"]})]
    assert datetime.fromisoformat(payload["handed_over_at"]) == handed_over
    assert payload["offset_minutes"] == int(
        handed_over.astimezone(ZoneInfo("America/New_York")).utcoffset().total_seconds() // 60
    )
    assert payload["bottle_codes"] == selected
    assert [payload[key] for key in ("carrier", "tracking", "condition", "seal_numbers")] == list(
        details.values()
    )
    dispatch = field_dispatch.dispatch_events(shipment).get()
    assert dispatch.after["delivery_id"] == payload["delivery_id"]
    assert dispatch.after["handed_over_at"] == payload["handed_over_at"]
    assert dispatch.after["offset_minutes"] == payload["offset_minutes"]
    assert handed_over < before_send <= dispatch.occurred_at <= after_first_send

    reopened.evaluate("() => { window.print = () => { window.handoverPrinted = true; }; }")
    print_button = panel.get_by_role("button", name="Print saved handover", exact=True)
    expect(print_button).to_be_enabled()
    print_button.press("Enter")
    expect(panel).to_contain_text(re.compile(r"already (?:been )?recorded", re.IGNORECASE))
    assert not reopened.evaluate("Boolean(window.handoverPrinted)")
    assert len(posts) == 1
    assert field_dispatch.dispatch_events(shipment).get() == dispatch

    with reopened.expect_response(
        lambda response: response.request.method == "POST" and response.url.endswith(delivery_path)
    ) as retry:
        send.click()
    assert retry.value.status == 200
    assert retry.value.json() == confirmations[0][1]
    assert len(posts) == 2
    assert posts[1].post_data == first_post.post_data
    expect(panel).to_contain_text("Carrier dispatch recorded.")
    expect(send).to_have_count(0)
    assert field_dispatch.dispatch_events(shipment).get() == dispatch

    reopened.goto(reverse("client_commercial:submission-detail", args=[shipment.pk]))
    client = reopened.get_by_role("region", name="Carrier dispatches", exact=True)
    expected = (
        *selected,
        details["Carrier"],
        details["Tracking number"],
        details["Bottle condition"],
        "00041-A",
        "00042-B",
        device,
        "Handed over (device clock)",
        "Recorded by laboratory",
    )
    for value in expected:
        expect(client).to_contain_text(value)
    expect(client).not_to_contain_text(remaining)
    times = client.locator("time")
    expect(times).to_have_count(2)
    assert datetime.fromisoformat(times.nth(0).get_attribute("datetime")) == handed_over
    assert datetime.fromisoformat(times.nth(1).get_attribute("datetime")).replace(
        microsecond=0
    ) == dispatch.occurred_at.replace(microsecond=0)
    client_history = client.locator("dl").inner_text()

    sign_out(reopened, "^demo_client")
    sign_in(reopened, "demo_custodian", demo.password)
    reopened.goto(reverse("commercial:submission-detail", args=[shipment.pk]))
    staff = reopened.get_by_role("region", name="Carrier dispatches", exact=True)
    expect(staff.locator("dl")).to_have_text(client_history, use_inner_text=True)
    receipt = reopened.get_by_role("region", name="Receive samples")
    for sample in (first, second):
        expect(
            receipt.get_by_role("row").filter(has_text=sample["client_sample_id"])
        ).to_contain_text("Not received yet")
    shipment.refresh_from_db()
    assert shipment.status == Submission.Status.ACCEPTED
    assert not shipment.order.samples.exists()
    assert not CustodyEvent.objects.filter(sample__order=shipment.order).exists()


def test_conflicting_saved_handover_remains_on_the_device(page: Page, demo: Lab, accepted_shipment):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    code = snapshot.data["samples"][0]["containers"][0]["bottle_codes"][0]
    details = {
        "Carrier": "Synthetic saved carrier",
        "Tracking number": "000-SAVED",
        "Bottle condition": "Caps secure",
    }
    _register_browser(page, demo.password, "Synthetic handover tablet")
    _save_handover_offline(page, shipment, [code], details, timezone.now() - timedelta(minutes=2))

    actor = shipment.created_by
    other = field_devices.register_device(
        actor=actor, browser_id=uuid4(), name="Other field tablet"
    )
    existing = field_dispatch.record_dispatch(
        actor=actor,
        browser_id=other.browser_id,
        submission_id=shipment.pk,
        snapshot_number=snapshot.number,
        bottle_codes=[code],
        carrier="Synthetic connected carrier",
        tracking="000-RECORDED",
        condition="Cooler closed",
    )
    assert field_dispatch.dispatch_events(shipment).get() == existing

    page.context.set_offline(False)
    page.goto(reverse("field:device"))
    panel = page.get_by_role("region", name="Saved carrier handovers", exact=True)
    path = reverse("field:deliver-carrier-dispatch", args=[shipment.pk, snapshot.number])
    with page.expect_response(
        lambda response: response.request.method == "POST" and response.url.endswith(path)
    ) as refused:
        panel.get_by_role("button", name="Send handover", exact=True).click()
    assert refused.value.status == 409
    expect(panel).to_contain_text("unavailable for dispatch")
    expect(panel).to_contain_text("The saved handover is still on this device.")
    assert field_dispatch.dispatch_events(shipment).get() == existing

    page.reload()
    panel.get_by_text("View saved handover", exact=True).click()
    expect(panel).to_contain_text(details["Tracking number"])
    expect(panel.get_by_role("button", name="Send handover", exact=True)).to_be_enabled()
    assert not shipment.order.samples.exists()


def test_carrier_dispatch_of_selected_bottles_is_visible_to_client_and_custodian(
    page: Page, demo: Lab, accepted_shipment
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    first, second = snapshot.data["samples"][:2]
    selected = [sample["containers"][0]["bottle_codes"][0] for sample in (first, second)]
    remaining = first["containers"][1]["bottle_codes"][0]
    detail = reverse("client_commercial:submission-detail", args=[shipment.pk])
    action = "Record carrier dispatch"
    _register_browser(page, demo.password, "Synthetic dispatch tablet")
    expect(page.get_by_text("No collections are saved on this device.", exact=True)).to_be_visible()

    page.goto(detail)
    page.get_by_role("link", name=action, exact=True).click()
    dialog = page.get_by_role("dialog", name=action)
    pick(field(dialog, "Bottles handed over"), selected)
    details = {
        "Carrier": "Example parcel carrier",
        "Tracking number": "000491-SYN",
        "Bottle condition": "Intact inside the sealed cooler",
        "Observed seal numbers": "00032-A",
    }
    for label, value in details.items():
        field(dialog, label).fill(value)
    dialog.get_by_role("button", name=action, exact=True).click()
    expect(page.get_by_text("Carrier dispatch recorded.", exact=True)).to_be_visible()
    panel = page.get_by_role("region", name="Carrier dispatches")
    for value in (*selected, *details.values(), "Synthetic dispatch tablet"):
        expect(panel).to_contain_text(value)
    expect(panel).not_to_contain_text(remaining)

    page.get_by_role("link", name=action, exact=True).click()
    options = dialog.locator("select[name=bottle_codes] option")
    expect(options.filter(has_text=remaining)).to_have_count(1)
    for code in selected:
        expect(options.filter(has_text=code)).to_have_count(0)
    dialog.get_by_role("button", name="Close form", exact=True).click()
    sign_out(page, "^demo_client")
    sign_in(page, "demo_custodian", demo.password)
    page.goto(reverse("commercial:submission-detail", args=[shipment.pk]))
    for value in (*selected, *details.values(), "Synthetic dispatch tablet"):
        expect(panel).to_contain_text(value)
    expect(panel).not_to_contain_text(remaining)
    receive = page.get_by_role("region", name="Receive samples")
    for sample in (first, second):
        row = receive.get_by_role("row").filter(has_text=sample["client_sample_id"])
        expect(row).to_contain_text("Not received yet")
    assert not shipment.samples.filter(sample_id__isnull=False).exists()
    assert not page.console_errors


def test_expected_receipt_compares_dispatch_evidence_and_preserves_inspection(
    page: Page, demo: Lab, accepted_shipment
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    first, second = snapshot.data["samples"][:2]
    first_code = first["containers"][0]["bottle_codes"][0]
    remaining = first["containers"][1]["bottle_codes"][0]
    second_codes = [code for group in second["containers"] for code in group["bottle_codes"]]
    carrier = "Synthetic parcel carrier"
    tracking = "000-SYN456"
    condition = "Caps secure beneath cooler lid"
    seals = "000032\n00043-A"
    _register_browser(page, demo.password, "Synthetic evidence tablet")
    page.goto(reverse("client_commercial:submission-detail", args=[shipment.pk]))
    record = "Record carrier dispatch"
    page.get_by_role("link", name=record, exact=True).click()
    dispatch = page.get_by_role("dialog", name=record, exact=True)
    pick(field(dispatch, "Bottles handed over"), [first_code, *second_codes])
    field(dispatch, "Carrier").fill(carrier)
    field(dispatch, "Tracking number").fill(tracking)
    field(dispatch, "Bottle condition").fill(condition)
    field(dispatch, "Observed seal numbers").fill(seals)
    dispatch.get_by_role("button", name=record, exact=True).click()
    expect(page.get_by_text("Carrier dispatch recorded.", exact=True)).to_be_visible()

    action = "Add handover photo"
    page.get_by_role("link", name=action, exact=True).click()
    upload = page.get_by_role("dialog", name=action, exact=True)
    pick(field(upload, "Photo type"), "seal")
    photo = BytesIO()
    Image.new("RGB", (32, 24), "darkgreen").save(photo, format="PNG")
    original = photo.getvalue()
    field(upload, "Photo file").set_input_files(
        {"name": "synthetic-seal.png", "mimeType": "image/png", "buffer": original}
    )
    upload.get_by_role("button", name=action, exact=True).click()
    expect(page.get_by_text("Handover photo recorded.", exact=True)).to_be_visible()

    actor = shipment.created_by
    device = field_devices.register_device(actor=actor, browser_id=uuid4(), name="Receipt tablet")
    other_tracking = "000-OTHER-DISPATCH"
    field_dispatch.record_dispatch(
        actor=actor,
        browser_id=device.browser_id,
        submission_id=shipment.pk,
        snapshot_number=snapshot.number,
        bottle_codes=[remaining],
        carrier="Synthetic local carrier",
        tracking=other_tracking,
        condition="Separate cooler",
    )
    sign_out(page, "^demo_client")
    sign_in(page, "demo_custodian", demo.password)
    page.goto(reverse("commercial:submission-detail", args=[shipment.pk]))
    receive = page.get_by_role("region", name="Receive samples")
    receipt = page.get_by_role("dialog", name="Receive sample")
    evidence = receipt.get_by_role("region", name="Carrier dispatches for this sample")
    handover = field(receipt, "Relinquished by")
    receive.get_by_role("link", name=f"Receive {first['client_sample_id']}", exact=True).click()
    expect(handover).to_have_value("")
    for value in (carrier, tracking, first_code, other_tracking, remaining):
        expect(evidence).to_contain_text(value)
    for code in second_codes:
        expect(evidence).not_to_contain_text(code)
    receipt.get_by_role("button", name="Close form", exact=True).click()

    receive.get_by_role("link", name=f"Receive {second['client_sample_id']}", exact=True).click()
    expect(handover).to_have_value(carrier)
    for value in (tracking, *second_codes, condition, seals):
        expect(evidence.get_by_text(value, exact=True)).to_be_visible()
    expect(evidence.get_by_text(seals, exact=True)).to_have_js_property("textContent", seals)
    for value in (first_code, remaining, other_tracking):
        expect(evidence).not_to_contain_text(value)
    override = "Synthetic delivery driver"
    handover.fill(override)
    receipt.get_by_role("button", name="Receive sample", exact=True).click()
    expect(receipt.get_by_text("Your entries were kept", exact=False)).to_be_visible()
    expect(handover).to_have_value(override)
    inspect_shipment(receipt, relinquished_by=override)

    download = evidence.get_by_role("link", name=re.compile(r"^Download custody seal\b"))
    with page.expect_download() as downloaded:
        download.click()
    assert Path(downloaded.value.path()).read_bytes() == original
    expect(receipt).to_be_visible()
    expect(handover).to_have_value(override)
    expect(field(receipt, "Cooler temperature")).to_have_value("3.900")
    expect_chosen(field(receipt, "Custody seal"), "Intact")

    receipt.get_by_role("button", name="Receive sample", exact=True).click()
    expect(receipt).to_be_hidden()
    lab_sample = shipment.samples.get(pk=second["id"]).sample
    expect(receive.get_by_role("link", name=f"Received as {lab_sample.lab_id}")).to_be_visible()
    assert lab_sample.custody_events.get(kind="receipt").relinquished_by == override
    assert not page.console_errors
