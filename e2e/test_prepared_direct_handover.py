"""Prepare individual direct handovers and reopen them in the disconnected field app."""

from datetime import datetime, timedelta
from urllib.parse import urlsplit
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from conftest import Lab
from django.urls import reverse
from django.utils import timezone
from helpers import field, sign_in, sign_out
from playwright.sync_api import Page, Route, expect
from test_commercial_intake import inspect_shipment
from test_direct_intake_handover import ACTION, CONDITION, CONFIRM, DEVICE, SEALS
from test_field_dispatch import _register_browser
from test_field_dispatch import accepted_shipment as accepted_shipment
from test_offline_direct_handover import SAVE, SAVED, SEND
from test_prepared_field_samples import (
    launch_field_offline,
    open_field_connected,
    wait_for_field_launch,
)

from commercial import direct_handover, field_devices
from commercial.field_collection_access import SCOPE_HEADER
from core.models import AuditEvent

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.only_browser("chromium")]

PREPARE = "Prepare handover for offline use"
READY = "Handover ready to reopen from Field work on this device."


def open_connected_handover(page, shipment, snapshot, sample):
    page.goto(reverse("client_commercial:submission-detail", args=[shipment.pk]))
    trigger = page.get_by_role(
        "link", name=f"{ACTION} for {sample['client_sample_id']}", exact=True
    )
    expect(trigger).to_have_attribute(
        "href", reverse("field:direct-handover", args=[shipment.pk, snapshot.number, sample["id"]])
    )
    trigger.click()
    return page.get_by_role("dialog", name=ACTION, exact=True)


def prepare_handover(surface):
    surface.get_by_role("button", name=PREPARE, exact=True).click()
    expect(surface.get_by_text(READY, exact=True)).to_be_visible()
    wait_for_field_launch(surface.page)


def prepared_handover(page, shipment, snapshot, sample):
    identity = f"{sample['client_sample_id']} · {shipment.number}"
    return page.get_by_role(
        "button",
        name=f"Open {identity} · Accepted version {snapshot.number}",
        exact=True,
    )


def open_prepared_handover(page, shipment, snapshot, sample):
    expect(
        page.get_by_role("heading", name="Prepared direct handovers", exact=True)
    ).to_be_visible()
    prepared_handover(page, shipment, snapshot, sample).click()
    main = page.get_by_role("main")
    expect(main.get_by_role("heading", name=ACTION, exact=True)).to_be_visible()
    expect(main.get_by_role("button", name="Record handover", exact=True)).to_have_count(0)
    expect(main.get_by_role("button", name=PREPARE, exact=True)).to_have_count(0)
    return main


def bottle_codes(sample):
    return [code for group in sample["containers"] for code in group["bottle_codes"]]


def test_reopen_two_prepared_samples_without_overwriting_and_deliver_one_for_intake(
    page: Page, new_context, demo: Lab, accepted_shipment, settings
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    first, second = snapshot.data["samples"][:2]
    first_codes, second_codes = bottle_codes(first), bottle_codes(second)
    events = AuditEvent.objects.filter(object_id=str(shipment.pk))
    handovers = events.filter(action="submission.direct_handover")
    receipts = events.filter(action="submission.sample_received")
    context = page.context

    _register_browser(page, demo.password, DEVICE)
    dialog = open_connected_handover(page, shipment, snapshot, first)
    expect(dialog.get_by_role("button", name=PREPARE, exact=True)).to_be_enabled()
    wait_for_field_launch(page)
    assert context.pages == [page]
    launch = launch_field_offline(page)
    expect(
        launch.get_by_text("No field work is prepared on this device.", exact=True)
    ).to_be_visible()

    device = open_field_connected(launch)
    dialog = open_connected_handover(device, shipment, snapshot, first)
    transient = "Unsaved bottle condition from the connected tab"
    field(dialog, "Bottle condition").fill(transient)
    prepare_handover(dialog)
    expect(field(dialog, "Bottle condition")).to_have_value(transient)
    dialog.get_by_role("button", name="Close form", exact=True).click()
    device.get_by_role("dialog", name="Discard unsaved changes?").get_by_role(
        "button", name="Discard changes", exact=True
    ).click()
    expect(dialog).to_be_hidden()
    prepare_handover(open_connected_handover(device, shipment, snapshot, second))
    post_paths = []

    def observe_posts(request):
        if request.method == "POST":
            post_paths.append(urlsplit(request.url).path)

    context.on("request", observe_posts)
    assert context.pages == [device]
    launch = launch_field_offline(device)
    first_button = prepared_handover(launch, shipment, snapshot, first)
    expect(first_button).to_be_visible()
    expect(prepared_handover(launch, shipment, snapshot, second)).to_be_visible()
    form = open_prepared_handover(launch, shipment, snapshot, first)
    for label in ("Bottle condition", "Observed seal numbers"):
        expect(field(form, label)).to_have_value("")
    for value in (
        first["client_sample_id"],
        shipment.number,
        snapshot.data["coc_reference"],
        f"Accepted version {snapshot.number}",
        DEVICE,
        *first_codes,
    ):
        expect(form).to_contain_text(value)
    for value in (second["client_sample_id"], *second_codes):
        expect(form).not_to_contain_text(value)
    field(form, "Bottle condition").fill(CONDITION)
    field(form, "Observed seal numbers").fill(SEALS)
    before_capture = timezone.now() - timedelta(milliseconds=1)
    form.get_by_role("button", name=SAVE, exact=True).click()
    expect(form.get_by_text("Handover saved on this device.", exact=False)).to_be_visible()
    after_capture = timezone.now()

    back = launch.get_by_role("button", name="Back to prepared work", exact=True)
    back.click()
    expect(first_button).to_be_focused()
    form = open_prepared_handover(launch, shipment, snapshot, first)
    expect(form).to_contain_text("This sample has a handover saved on this device.")
    expect(form.get_by_role("button", name=SAVE, exact=True)).to_be_disabled()
    back.click()
    form = open_prepared_handover(launch, shipment, snapshot, second)
    for code in second_codes:
        expect(form).to_contain_text(code)
    for code in first_codes:
        expect(form).not_to_contain_text(code)
    expect(field(form, "Bottle condition")).to_have_value("")
    expect(form.get_by_role("button", name=SAVE, exact=True)).to_be_enabled()
    assert not post_paths
    assert not handovers.exists() and not receipts.exists() and not shipment.order.samples.exists()

    device = open_field_connected(launch)
    saved = device.get_by_role("region", name=SAVED, exact=True)
    saved.get_by_text("View saved handover", exact=True).click()
    for value in (first["client_sample_id"], *first_codes, CONDITION, SEALS):
        expect(saved).to_contain_text(value)
    expect(saved).not_to_contain_text(second["client_sample_id"])
    delivery_path = reverse(
        "field:deliver-direct-handover", args=[shipment.pk, snapshot.number, first["id"]]
    )
    with device.expect_response(
        lambda response: response.request.method == "POST" and response.url.endswith(delivery_path)
    ) as sent:
        saved.get_by_role("button", name=SEND, exact=True).click()
    assert sent.value.status == 200
    delivery_id = sent.value.json()["delivery_id"]
    assert UUID(delivery_id).version == 4
    expect(saved).to_contain_text("Direct handover recorded.")
    expect(saved.get_by_role("button", name=SEND, exact=True)).to_have_count(0)
    handover_posts = [path for path in post_paths if "/handover/" in path]
    assert handover_posts == [delivery_path]

    handover = handovers.get()
    assert handover.actor_id == shipment.created_by_id
    assert handover.after["field_device_name"] == DEVICE
    assert handover.after["submission_sample"] == first["id"]
    assert handover.after["bottle_codes"] == first_codes
    assert handover.after["condition"] == CONDITION
    assert handover.after["seal_numbers"] == SEALS
    assert handover.after["delivery_id"] == delivery_id
    captured = datetime.fromisoformat(handover.after["handed_over_at"])
    assert before_capture <= captured <= after_capture
    assert handover.occurred_at > after_capture
    assert not receipts.exists() and not shipment.order.samples.exists()

    launch = launch_field_offline(device)
    expect(prepared_handover(launch, shipment, snapshot, second)).to_be_visible()
    expect(prepared_handover(launch, shipment, snapshot, first)).to_have_count(0)

    staff = new_context().new_page()
    sign_in(staff, "demo_custodian", demo.password)
    staff.goto(reverse("commercial:submission-detail", args=[shipment.pk]))
    staff.get_by_role("link", name=f"Receive {first['client_sample_id']}", exact=True).click()
    receipt = staff.get_by_role("dialog", name="Receive sample", exact=True)
    evidence = receipt.get_by_role("region", name="Direct handover from the sampler")
    for value in (*first_codes, CONDITION, SEALS):
        expect(evidence).to_contain_text(value)
    inspect_shipment(receipt, relinquished_by=handover.after["sampler_name"])
    received = handover.occurred_at.astimezone(ZoneInfo(settings.TIME_ZONE))
    field(receipt, "Received at").fill(received.strftime("%Y-%m-%d %H:%M"))
    for index, code in enumerate(first_codes, 1):
        container = receipt.get_by_role("group", name=f"Container {index}", exact=True)
        field(container, "Planned bottle code").fill(code)
    receipt.get_by_role("checkbox", name=CONFIRM, exact=True).check()
    receipt.get_by_role("button", name="Receive sample", exact=True).click()
    expect(receipt).to_be_hidden()
    physical_receipt = receipts.get()
    assert physical_receipt.actor.username == "demo_custodian"
    assert physical_receipt.after["direct_handover"]["handover_id"] == str(handover.pk)
    assert shipment.order.samples.count() == 1


@pytest.mark.parametrize("interruption", ["edit", "cancel", "discard", "keep"])
def test_record_handover_requires_retry_after_interruption(
    page: Page, demo: Lab, accepted_shipment, interruption
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    sample = snapshot.data["samples"][0]
    handovers = direct_handover.history(shipment).filter(action="submission.direct_handover")
    _register_browser(page, demo.password, DEVICE)
    if interruption in {"edit", "cancel"}:
        # Exercise the full page without the automatic dialog enhancement.
        page.route("**/htmx.min.js", lambda route: route.abort())
        page.goto(
            reverse("field:direct-handover", args=[shipment.pk, snapshot.number, sample["id"]])
        )
        surface = page.get_by_role("main")
    else:
        surface = open_connected_handover(page, shipment, snapshot, sample)
    field(surface, "Bottle condition").fill(CONDITION)
    # Hold the notification that the browser finished retiring the blank offline copy.
    page.evaluate("""() => {
        const get = IDBObjectStore.prototype.get;
        IDBObjectStore.prototype.get = function(key) {
            if (this.name === "prepared" && String(key[2]).startsWith("direct:")) {
                IDBObjectStore.prototype.get = get;
                const finish = this.transaction.oncomplete;
                this.transaction.oncomplete = () => { window.finishRetirement = finish; };
            }
            return get.call(this, key);
        };
    }""")
    record = surface.get_by_role("button", name="Record handover", exact=True)
    record.click()
    page.wait_for_function("() => Boolean(window.finishRetirement)")
    if interruption == "edit":
        field(surface, "Observed seal numbers").fill(SEALS)
    elif interruption == "cancel":
        with page.expect_event("dialog") as warning:
            page.once("dialog", lambda dialog: dialog.dismiss())
            surface.get_by_role("link", name="Cancel", exact=True).click()
        assert warning.value.type == "beforeunload"
    else:
        surface.get_by_role("button", name="Close form").click()
        prompt = page.get_by_role("dialog", name="Discard unsaved changes?")
        keep = prompt.get_by_role("button", name="Keep editing")
        expect(keep).to_be_focused()
        if interruption == "keep":
            keep.click()
            expect(prompt).to_be_hidden()
    page.evaluate("window.finishRetirement()")
    expect(surface.locator("[data-direct-handover-status]")).to_contain_text(
        "Review the bottle condition and seals"
    )
    assert not handovers.exists()
    if interruption == "discard":
        prompt.get_by_role("button", name="Discard changes").click()
        expect(surface).to_be_hidden()
        assert not handovers.exists()
        return
    expect(field(surface, "Bottle condition")).to_have_value(CONDITION)
    record.click()
    expect(
        page.get_by_text("Handover recorded. Laboratory confirmation is pending.")
    ).to_be_visible()
    handover = handovers.get()
    assert handover.after["condition"] == CONDITION
    assert handover.after["seal_numbers"].splitlines() == (
        SEALS.splitlines() if interruption == "edit" else []
    )


def test_native_online_recording_retires_the_prepared_handover_after_redirect(
    page: Page, demo: Lab, accepted_shipment
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    first, second = snapshot.data["samples"][:2]
    path = reverse("field:direct-handover", args=[shipment.pk, snapshot.number, first["id"]])
    sibling_path = reverse(
        "field:direct-handover", args=[shipment.pk, snapshot.number, second["id"]]
    )
    handovers = direct_handover.history(shipment).filter(action="submission.direct_handover")
    _register_browser(page, demo.password, DEVICE)
    # Keep the field scripts active while exercising the native fallback without HTMX.
    page.context.route("**/htmx.min.js", lambda route: route.abort())
    page.goto(path)
    expect(page.get_by_role("heading", name=ACTION, level=1, exact=True)).to_be_visible()
    expect(page.get_by_role("dialog", name=ACTION, exact=True)).to_have_count(0)
    prepare_handover(page.get_by_role("main"))
    page.goto(sibling_path)
    prepare_handover(page.get_by_role("main"))
    launch = launch_field_offline(page)
    expect(prepared_handover(launch, shipment, snapshot, first)).to_be_visible()
    expect(prepared_handover(launch, shipment, snapshot, second)).to_be_visible()
    page = open_field_connected(launch)
    page.goto(path)
    main = page.get_by_role("main")

    def native_post(response):
        request = response.request
        return (
            request.method == "POST"
            and request.is_navigation_request()
            and urlsplit(request.url).path == path
        )

    record = main.get_by_role("button", name="Record handover", exact=True)
    field(main, "Observed seal numbers").fill(SEALS)
    prompts = []

    def stay(dialog):
        prompts.append(dialog.type)
        dialog.dismiss()

    page.on("dialog", stay)
    main.get_by_role("link", name="Cancel", exact=True).click()
    assert prompts == ["beforeunload"]
    expect(field(main, "Observed seal numbers")).to_have_value(SEALS)
    with page.expect_response(native_post) as invalid:
        record.click()
    assert invalid.value.status == 200
    expect(main.get_by_text("This field is required.", exact=True)).to_be_visible()
    expect(field(main, "Observed seal numbers")).to_have_value(SEALS)
    assert not handovers.exists()
    main.get_by_role("link", name="Cancel", exact=True).click()
    assert prompts == ["beforeunload", "beforeunload"]

    prepare_handover(main)
    expect(field(main, "Observed seal numbers")).to_have_value(SEALS)
    field(main, "Bottle condition").fill(CONDITION)
    with page.expect_response(native_post) as recorded:
        record.click()
    assert prompts == ["beforeunload", "beforeunload"]
    assert recorded.value.status in (302, 303)
    expect(
        page.get_by_text("Handover recorded. Laboratory confirmation is pending.")
    ).to_be_visible()
    assert urlsplit(page.url).path == reverse(
        "client_commercial:submission-detail", args=[shipment.pk]
    )

    launch = launch_field_offline(page)
    expect(prepared_handover(launch, shipment, snapshot, second)).to_be_visible()
    expect(prepared_handover(launch, shipment, snapshot, first)).to_have_count(0)
    handover = handovers.get()
    assert handover.after["submission_sample"] == first["id"]
    assert handover.after["condition"] == CONDITION
    assert handover.after["seal_numbers"].splitlines() == SEALS.splitlines()


def test_delayed_preparation_does_not_restore_a_handover_recorded_in_another_tab(
    page: Page, demo: Lab, accepted_shipment
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    first, second = snapshot.data["samples"][:2]
    _register_browser(page, demo.password, DEVICE)
    prepare_handover(open_connected_handover(page, shipment, snapshot, second))
    dialog = open_connected_handover(page, shipment, snapshot, first)
    recording_tab = page.context.new_page()
    recording = open_connected_handover(recording_tab, shipment, snapshot, first)
    field(recording, "Bottle condition").fill(CONDITION)
    path = reverse("field:direct-handover", args=[shipment.pk, snapshot.number, first["id"]])

    def preparation(request):
        return request.method == "GET" and SCOPE_HEADER.lower() in request.headers

    def hold_eligible_response(route: Route):
        if not preparation(route.request):
            route.continue_()
            return
        eligible = route.fetch(max_redirects=0)
        assert eligible.status == 200
        recording.get_by_role("button", name="Record handover", exact=True).click()
        expect(
            recording_tab.get_by_text("Handover recorded. Laboratory confirmation is pending.")
        ).to_be_visible()
        route.fulfill(response=eligible)

    page.route(f"**{path}", hold_eligible_response)
    with page.expect_response(
        lambda response: response.url.endswith(path) and preparation(response.request)
    ) as delayed:
        dialog.get_by_role("button", name=PREPARE, exact=True).click()
    assert delayed.value.status == 200
    status = dialog.get_by_role("group", name=PREPARE, exact=True).get_by_role("status")
    expect(status).not_to_have_text("Preparing handover…")
    expect(status).not_to_have_text(READY)
    recording_tab.close()

    launch = launch_field_offline(page)
    expect(prepared_handover(launch, shipment, snapshot, second)).to_be_visible()
    expect(prepared_handover(launch, shipment, snapshot, first)).to_have_count(0)
    handover = direct_handover.history(shipment).get(action="submission.direct_handover")
    assert handover.after["submission_sample"] == first["id"]


@pytest.mark.parametrize("access", ["signed-out", "expired"])
def test_reopened_prepared_handover_requires_its_current_offline_access(
    page: Page, demo: Lab, accepted_shipment, settings, access
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    sample = snapshot.data["samples"][0]
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 1
    if access == "expired":
        page.clock.install()
    _register_browser(page, demo.password, DEVICE)
    prepare_handover(open_connected_handover(page, shipment, snapshot, sample))
    launch = launch_field_offline(page)
    expect(prepared_handover(launch, shipment, snapshot, sample)).to_be_visible()
    if access == "signed-out":
        device = open_field_connected(launch)
        sign_out(device, "^demo_client")
        launch = launch_field_offline(device)
        message = "Sign in again"
    else:
        launch.clock.fast_forward(timedelta(days=1, minutes=1) // timedelta(milliseconds=1))
        launch = launch_field_offline(launch)
        message = "Offline access has expired."
    expect(launch.get_by_text(message, exact=False)).to_be_visible()
    expect(prepared_handover(launch, shipment, snapshot, sample)).to_have_count(0)
    expect(launch.get_by_role("button", name=SAVE, exact=True)).to_have_count(0)
    expect(launch.get_by_role("main")).not_to_contain_text(sample["client_sample_id"])


def test_reconnect_after_handover_on_another_browser_retires_only_the_stale_plan(
    page: Page, demo: Lab, accepted_shipment
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    first, second = snapshot.data["samples"][:2]
    _register_browser(page, demo.password, DEVICE)
    for sample in (first, second):
        prepare_handover(open_connected_handover(page, shipment, snapshot, sample))
    launch = launch_field_offline(page)
    form = open_prepared_handover(launch, shipment, snapshot, first)
    condition = field(form, "Bottle condition")
    condition.fill(CONDITION)

    other_browser = field_devices.register_device(
        actor=shipment.created_by,
        browser_id=uuid4(),
        name="Second synthetic direct handover tablet",
    )
    existing = direct_handover.record_handover(
        actor=shipment.created_by,
        browser_id=other_browser.browser_id,
        submission_id=shipment.pk,
        snapshot_number=snapshot.number,
        sample_id=first["id"],
        condition="Already recorded from the other tablet",
    )
    path = reverse("field:direct-handover", args=[shipment.pk, snapshot.number, first["id"]])
    with launch.expect_response(
        lambda response: response.request.method == "HEAD" and response.url.endswith(path)
    ) as stale:
        launch.context.set_offline(False)
    assert stale.value.status == 409
    expect(form).to_contain_text("This prepared direct handover is no longer available.")
    expect(condition).to_have_value(CONDITION)
    expect(condition).not_to_be_editable()
    expect(form.get_by_role("button", name=SAVE, exact=True)).to_have_count(0)

    launch = launch_field_offline(launch)
    expect(prepared_handover(launch, shipment, snapshot, second)).to_be_visible()
    expect(prepared_handover(launch, shipment, snapshot, first)).to_have_count(0)
    history = direct_handover.history(shipment)
    assert history.get(action="submission.direct_handover") == existing
