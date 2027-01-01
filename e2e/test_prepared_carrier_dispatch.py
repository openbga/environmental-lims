"""Reopen explicitly prepared carrier work after closing the connected tab."""

from datetime import datetime, timedelta
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pytest
from conftest import Lab
from django.urls import reverse
from django.utils import timezone
from helpers import field, pick, sign_out
from playwright.sync_api import Page, expect
from test_dispatch_photos import photo_file
from test_field_dispatch import _register_browser
from test_field_dispatch import accepted_shipment as accepted_shipment
from test_prepared_field_samples import (
    launch_field_offline,
    open_field_connected,
    wait_for_field_launch,
)

from commercial import field_devices, field_dispatch
from commercial.models import DispatchPhoto

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.only_browser("chromium")]

ACTION = "Record carrier dispatch"
PREPARE = "Prepare dispatch for offline use"
READY = "Dispatch ready offline. Reopen it from Field work on this browser."
SAVE = "Save handover on this device"
SEND = "Send handover"
DEVICE = "Synthetic prepared dispatch tablet"
DETAILS = {
    "Carrier": "Synthetic prepared parcel carrier",
    "Tracking number": "000-PREPARED-HANDOVER",
    "Bottle condition": "Caps intact in the closed cooler",
    "Observed seal numbers": "00051-A\n00052-B",
}


def open_connected_dispatch(page, shipment):
    page.goto(reverse("client_commercial:submission-detail", args=[shipment.pk]))
    page.get_by_role("link", name=ACTION, exact=True).click()
    return page.get_by_role("dialog", name=ACTION, exact=True)


def prepare_dispatch(page, dialog):
    dialog.get_by_role("button", name=PREPARE, exact=True).click()
    expect(dialog.get_by_text(READY, exact=True)).to_be_visible()
    wait_for_field_launch(page)


def prepared_dispatch(page, shipment):
    number = shipment.snapshots.get().number
    return page.get_by_role(
        "button", name=f"Open {shipment.number} · Accepted version {number}", exact=True
    )


def open_prepared_dispatch(page, shipment):
    expect(
        page.get_by_role("heading", name="Prepared carrier dispatches", exact=True)
    ).to_be_visible()
    prepared_dispatch(page, shipment).click()
    form = page.get_by_role("main")
    expect(form.get_by_role("button", name=SAVE, exact=True)).to_be_enabled()
    expect(form.get_by_role("button", name=ACTION, exact=True)).to_have_count(0)
    return form


def fill_handover(form, codes):
    pick(field(form, "Bottles handed over"), codes)
    for label, value in DETAILS.items():
        field(form, label).fill(value)


def saved_handovers(page):
    return page.get_by_role("region", name="Saved carrier handovers", exact=True)


def record_from_another_browser(shipment, snapshot, *codes):
    actor = shipment.created_by
    device = field_devices.register_device(
        actor=actor, browser_id=uuid4(), name="Other synthetic dispatch tablet"
    )
    return field_dispatch.record_dispatch(
        actor=actor,
        browser_id=device.browser_id,
        submission_id=shipment.pk,
        snapshot_number=snapshot.number,
        bottle_codes=codes,
        carrier="Synthetic connected carrier",
        tracking="000-ALREADY-RECORDED",
        condition="Cooler closed",
    )


@pytest.mark.parametrize("surface", ["dialog", "reopened", "page"])
def test_dispatch_warns_for_a_bottle_selection_but_not_a_search(
    page, demo, accepted_shipment, surface
):
    _register_browser(page, demo.password, DEVICE)
    if surface == "page":
        page.route("**/htmx.min.js", lambda route: route.abort())
        number = accepted_shipment.snapshots.get().number
        page.goto(reverse("field:carrier-dispatch", args=[accepted_shipment.pk, number]))
        form = page.locator("main[data-vr-form-page]")
    else:
        form = open_connected_dispatch(page, accepted_shipment)
        if surface == "reopened":
            prepare_dispatch(page, form)
            page = launch_field_offline(page)
            form = open_prepared_dispatch(page, accepted_shipment)

    search = form.get_by_role("combobox", name="Bottles handed over")
    search.fill("unused search")
    search.press("Escape")
    expect(form.locator("select[name=bottle_codes] option:checked")).to_have_count(0)
    leave = "window.dispatchEvent(new Event('beforeunload', {cancelable: true}))"
    assert page.evaluate(leave)

    pick(field(form, "Bottles handed over"), index=0)
    expect(form.locator("select[name=bottle_codes] option:checked")).to_have_count(1)
    assert not page.evaluate(leave)

    if surface == "page":
        save = form.get_by_role("button", name=SAVE, exact=True)
        save.click()
        expect(form.get_by_text("Review the highlighted fields", exact=False)).to_be_visible()
        assert not page.evaluate(leave)
        for label, value in DETAILS.items():
            field(form, label).fill(value)
        save.click()
        expect(form.get_by_text("Handover saved on this device", exact=False)).to_be_visible()
        assert page.evaluate(leave)


def test_explicitly_prepared_dispatch_reopens_in_a_new_tab_and_delivers_original_photo(
    page: Page, demo: Lab, accepted_shipment
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    first, second = snapshot.data["samples"][:2]
    selected = [sample["containers"][0]["bottle_codes"][0] for sample in (first, second)]
    unavailable = first["containers"][1]["bottle_codes"][0]
    existing = record_from_another_browser(shipment, snapshot, unavailable)
    photo = photo_file("synthetic-prepared-seal.png", "PNG", "darkgreen")
    photo_detail = {"kind": "seal", "sha256": sha256(photo["buffer"]).hexdigest()}
    _register_browser(page, demo.password, DEVICE)
    dialog = open_connected_dispatch(page, shipment)
    expect(dialog.get_by_role("button", name=PREPARE, exact=True)).to_be_enabled()
    wait_for_field_launch(page)
    context = page.context
    assert context.pages == [page]
    launch = launch_field_offline(page)
    expect(
        launch.get_by_text("No field work is prepared on this device.", exact=True)
    ).to_be_visible()
    expect(prepared_dispatch(launch, shipment)).to_have_count(0)

    device = open_field_connected(launch)
    dialog = open_connected_dispatch(device, shipment)
    transient = "Unsaved tracking from the connected dialog"
    tracking = field(dialog, "Tracking number")
    tracking.fill(transient)
    prepare_dispatch(device, dialog)
    expect(tracking).to_have_value(transient)
    post_paths = []

    def observe_post(request):
        if request.method == "POST":
            post_paths.append(urlsplit(request.url).path)

    context.on("request", observe_post)
    assert context.pages == [device]
    launch = launch_field_offline(device)
    form = open_prepared_dispatch(launch, shipment)
    expect(field(form, "Tracking number")).to_have_value("")
    expect(
        form.get_by_text(f"Accepted version {snapshot.number}", exact=False).first
    ).to_be_visible()
    options = form.locator("select[name=bottle_codes] option")
    for code in selected:
        expect(options.filter(has_text=code)).to_have_count(1)
    expect(options.filter(has_text=unavailable)).to_have_count(0)
    fill_handover(form, selected)
    pick(field(form, "Photo type"), "seal")
    field(form, "Photo file").set_input_files(photo)
    before_save = timezone.now() - timedelta(milliseconds=1)
    form.get_by_role("button", name=SAVE, exact=True).click()
    expect(form.get_by_text("Handover and photo saved on this device", exact=False)).to_be_visible()
    after_save = timezone.now()
    assert not post_paths
    assert field_dispatch.dispatch_events(shipment).get() == existing

    device = open_field_connected(launch)
    panel = saved_handovers(device)
    panel.get_by_text("View saved handover", exact=True).click()
    for value in (shipment.number, *selected, DETAILS["Tracking number"], "Custody seal"):
        expect(panel).to_contain_text(value)
    delivery_path = reverse("field:deliver-carrier-dispatch", args=[shipment.pk, snapshot.number])
    dispatch_path = reverse("field:carrier-dispatch", args=[shipment.pk, snapshot.number])
    assert dispatch_path not in post_paths and delivery_path not in post_paths
    with device.expect_response(
        lambda response: response.request.method == "POST" and response.url.endswith(delivery_path)
    ) as sent:
        panel.get_by_role("button", name=SEND, exact=True).click()
    assert sent.value.status == 200
    confirmation = sent.value.json()
    assert UUID(confirmation["delivery_id"]).version == 4
    assert confirmation["photo"] == photo_detail
    expect(panel).to_contain_text("Carrier dispatch and photo recorded.")
    expect(panel.get_by_role("button", name=SEND, exact=True)).to_have_count(0)

    events = field_dispatch.dispatch_events(shipment)
    assert events.count() == 2
    dispatch = events.exclude(pk=existing.pk).get()
    assert dispatch.actor_id == shipment.created_by_id
    assert dispatch.after["field_device_name"] == DEVICE
    assert dispatch.after["snapshot"] == snapshot.number
    assert dispatch.after["bottle_codes"] == selected
    assert dispatch.after["tracking"] == DETAILS["Tracking number"]
    assert dispatch.after["delivery_id"] == confirmation["delivery_id"]
    assert before_save <= datetime.fromisoformat(dispatch.after["handed_over_at"]) <= after_save
    assert dispatch.occurred_at > after_save
    attached = DispatchPhoto.objects.get(dispatch=dispatch)
    assert attached.kind == photo_detail["kind"] and attached.sha256 == photo_detail["sha256"]
    assert bytes(attached.content) == photo["buffer"]
    dispatch_posts = [path for path in post_paths if path in {dispatch_path, delivery_path}]
    assert dispatch_posts == [delivery_path]
    assert not shipment.order.samples.exists()


@pytest.mark.parametrize("access", ["signed-out", "expired"])
def test_prepared_dispatch_stays_private_without_current_offline_access(
    page: Page, demo: Lab, accepted_shipment, settings, access
):
    shipment = accepted_shipment
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 1
    if access == "expired":
        page.clock.install()
    _register_browser(page, demo.password, DEVICE)
    prepare_dispatch(page, open_connected_dispatch(page, shipment))
    launch = launch_field_offline(page)
    expect(prepared_dispatch(launch, shipment)).to_be_visible()
    if access == "signed-out":
        device = open_field_connected(launch)
        sign_out(device, "^demo_client")
        launch = launch_field_offline(device)
        message = "Sign in again"
    else:
        form = open_prepared_dispatch(launch, shipment)
        form.get_by_role("combobox", name="Bottles handed over").fill("unused search")
        launch.clock.fast_forward(timedelta(days=1, minutes=1) // timedelta(milliseconds=1))
        expect(launch.locator("[data-field-handover]")).to_have_count(0)
        expect(launch.locator("[data-field-transcription]")).to_have_count(0)
        launch = launch_field_offline(launch)
        message = "Offline access has expired."
    expect(launch.get_by_text(message, exact=False)).to_be_visible()
    expect(prepared_dispatch(launch, shipment)).to_have_count(0)
    expect(launch.get_by_role("button", name=SAVE, exact=True)).to_have_count(0)
    assert not field_dispatch.dispatch_events(shipment).exists()


def test_bottle_dispatched_after_preparation_leaves_reopened_handover_saved(
    page: Page, demo: Lab, accepted_shipment
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    code = snapshot.data["samples"][0]["containers"][0]["bottle_codes"][0]
    _register_browser(page, demo.password, DEVICE)
    prepare_dispatch(page, open_connected_dispatch(page, shipment))
    existing = record_from_another_browser(shipment, snapshot, code)
    launch = launch_field_offline(page)
    form = open_prepared_dispatch(launch, shipment)
    fill_handover(form, [code])
    form.get_by_role("button", name=SAVE, exact=True).click()
    expect(form.get_by_text("Handover saved on this device", exact=False)).to_be_visible()

    device = open_field_connected(launch)
    panel = saved_handovers(device)
    path = reverse("field:deliver-carrier-dispatch", args=[shipment.pk, snapshot.number])
    with device.expect_response(
        lambda response: response.request.method == "POST" and response.url.endswith(path)
    ) as refused:
        panel.get_by_role("button", name=SEND, exact=True).click()
    assert refused.value.status == 409
    expect(panel).to_contain_text("unavailable for dispatch")
    expect(panel).to_contain_text("The saved handover is still on this device.")
    assert field_dispatch.dispatch_events(shipment).get() == existing

    device.reload()
    panel.get_by_text("View saved handover", exact=True).click()
    expect(panel).to_contain_text(DETAILS["Tracking number"])
    expect(panel).to_contain_text(code)
    expect(panel.get_by_role("button", name=SEND, exact=True)).to_be_enabled()


def test_reconnect_with_no_eligible_bottles_keeps_unsaved_details_read_only(
    page: Page, demo: Lab, accepted_shipment
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    codes = [code for code, _ in field_dispatch.dispatch_choices(shipment, snapshot)]
    _register_browser(page, demo.password, DEVICE)
    prepare_dispatch(page, open_connected_dispatch(page, shipment))
    launch = launch_field_offline(page)
    form = open_prepared_dispatch(launch, shipment)
    tracking = field(form, "Tracking number")
    tracking.fill(DETAILS["Tracking number"])
    existing = record_from_another_browser(shipment, snapshot, *codes)
    path = reverse("field:carrier-dispatch", args=[shipment.pk, snapshot.number])
    with launch.expect_response(
        lambda response: response.request.method == "HEAD" and response.url.endswith(path)
    ) as stale:
        launch.context.set_offline(False)
    assert stale.value.status == 409
    expect(form.get_by_text("This prepared dispatch changed.", exact=False)).to_be_visible()
    expect(form.get_by_text("Copy any unsaved details", exact=False)).to_be_visible()
    expect(tracking).to_have_value(DETAILS["Tracking number"])
    expect(tracking).not_to_be_editable()
    expect(form.get_by_role("button", name=SAVE, exact=True)).to_have_count(0)

    launch = launch_field_offline(launch)
    expect(
        launch.get_by_text("No field work is prepared on this device.", exact=True)
    ).to_be_visible()
    expect(prepared_dispatch(launch, shipment)).to_have_count(0)
    assert field_dispatch.dispatch_events(shipment).get() == existing
