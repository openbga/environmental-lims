"""Prepared forms follow the selected laboratory throughout a single sign-in."""

import pytest
from django.core.management import call_command
from django.db import connection
from django.urls import reverse
from helpers import HANDOVER_PRINT, field, pick, sign_in, sign_out
from playwright.sync_api import expect
from test_field_bottle_camera import CAMERA_BROWSER, camera_button
from test_field_collection import (
    open_planned_samples,
    save_collection_on_device,
    wait_for_local_collection_count,
)
from test_field_collection_recovery import (
    _open_saved_ready_collection,
    _saved_rows,
    open_collection,
    open_legacy_validation,
)
from test_field_dispatch import _register_browser
from test_field_dispatch import accepted_shipment as accepted_shipment
from test_field_new_collection import (
    PROJECT,
    SAMPLE_ID,
    fill_grab,
    intercept_saved_read,
    prepare_project,
    save,
    saved_button,
    stored_collections,
    water_test,
)
from test_field_new_collection_send import SEND_URL, save_offline, saved_panel, send_button
from test_field_position import GEOLOCATION
from test_field_shipment_submission import declaration_summary, shipment_entry
from test_offline_direct_handover import SAVE as DIRECT_SAVE
from test_offline_sampler_transfers import capture as capture_transfer
from test_offline_sampler_transfers import prepare
from test_prepared_carrier_dispatch import (
    ACTION,
    SAVE,
    fill_handover,
    open_connected_dispatch,
    open_prepared_dispatch,
    prepare_dispatch,
    saved_handovers,
)
from test_prepared_direct_handover import (
    PREPARE,
    open_connected_handover,
    open_prepared_handover,
    prepare_handover,
)
from test_prepared_field_samples import (
    disconnect,
    launch_field_offline,
    offline_sample,
    open_field_connected,
    open_reopened_sample,
    open_shipment,
    prepare_samples,
    reopened_bottle_lookup,
    sample_row,
    save_reopened_observation,
    select_sample,
)
from test_prepared_field_samples import planned_samples as planned_samples
from test_print_carrier_handover import stored_handover
from test_print_direct_handover import READ_SAVED_HANDOVER

from commercial import submissions
from commercial.field_collection_access import GRANT_COOKIE, LOGIN_COOKIE
from commercial.models import Submission
from core.lab_access import add_lab
from core.management.commands._demo_full import seed_second_sampler
from core.models import Lab
from core.workspaces import lab_scope
from reporting.tests.test_multi_lab import owner as owner
from reporting.tests.test_multi_lab import web_role as web_role


def switch_lab(page, lab):
    page.get_by_role("button", name="Switch laboratory, current laboratory").click()
    page.get_by_role("button", name=lab.name, exact=True).click()
    page.goto(reverse("field:device"))
    expect(
        page.get_by_role("button", name=f"Switch laboratory, current laboratory {lab.name}")
    ).to_be_visible()


def return_from_empty_lab(page, main, shipment):
    field(page, "Device name").fill("West tablet")
    page.get_by_role("button", name="Register this browser").click()
    expect(page.locator(".vr-page-meta .vr-status")).to_have_text("Active")
    away = launch_field_offline(page)
    expect(
        away.get_by_text("No field work is prepared on this device.", exact=True)
    ).to_be_visible()
    expect(away.get_by_role("main")).not_to_contain_text(shipment.number)

    device = open_field_connected(away)
    switch_lab(device, main)
    return launch_field_offline(device)


@pytest.mark.django_db(transaction=True)
def test_return_to_prepared_handovers_after_switching_labs(
    page, demo, accepted_shipment, owner, web_role, monkeypatch
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    sample = snapshot.data["samples"][0]
    seed_second_sampler(demo.password)
    main = Lab.objects.get(pk=1)
    west = add_lab(actor=owner, lab=Lab(name="West laboratory"))
    # The live server opens separate connections. Apply the same row policies there.
    monkeypatch.setitem(connection.settings_dict["OPTIONS"], "assume_role", web_role)
    _register_browser(page, demo.password, "Main tablet")
    prepare(page, shipment)
    prepare_handover(open_connected_handover(page, shipment, snapshot, sample))

    page.goto(reverse("field:device"))
    switch_lab(page, west)
    back = return_from_empty_lab(page, main, shipment)
    transfer = back.locator("[data-field-offline-transfer]")
    expect(transfer).to_be_visible()
    transfer.click()
    expect(back.get_by_role("button", name="Save transfer on device")).to_be_enabled()
    open_prepared_handover(launch_field_offline(back), shipment, snapshot, sample)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("whole_shipment", [False, True])
def test_switch_in_another_tab_keeps_offline_plans(
    page, demo, planned_samples, owner, web_role, monkeypatch, whole_shipment
):
    sample = planned_samples[0]
    shipment = sample.submission
    main = Lab.objects.get(pk=1)
    west = add_lab(actor=owner, lab=Lab(name="West laboratory"))
    monkeypatch.setitem(connection.settings_dict["OPTIONS"], "assume_role", web_role)

    if whole_shipment:
        open_shipment(page, demo, shipment).click()
        expect(
            page.get_by_role("status").filter(has_text="Shipment declaration ready offline.")
        ).to_be_visible()
        expect(page.locator("[data-field-preparation-status]")).to_contain_text(
            "3 of 3 eligible samples ready offline."
        )
    else:
        open_planned_samples(page, demo)
        prepare_samples(page, sample)

    device = page.context.new_page()
    device.goto(reverse("field:device"))
    if whole_shipment:
        page.locator("[data-field-shipment-declaration] summary").focus()
    switch_lab(device, west)
    guidance = "switch back in the other tab and open Field device while connected"
    expect(page.locator("#field-samples-closed")).to_contain_text("switch back")
    name = "Uncollected samples" if whole_shipment else "Planned samples"
    expect(page.get_by_role("table", name=name)).to_have_count(0)
    expect(page.locator("[data-field-recovery-status]")).to_contain_text(guidance)
    if whole_shipment:
        expect(page.locator("[data-field-shipment-declaration]")).to_have_count(0)
        expect(page.locator("#field-samples-closed")).to_be_focused()
    expect(page.locator("[data-field-plan-ready]:visible")).to_have_count(0)
    page.close()

    back = return_from_empty_lab(device, main, shipment)
    if whole_shipment:
        expect(shipment_entry(back, shipment)).to_be_visible()
    open_reopened_sample(back, sample)


@pytest.fixture
def collection_labs(owner, web_role, monkeypatch):
    main = Lab.objects.get(pk=1)
    test = water_test()
    west = add_lab(actor=owner, lab=Lab(name="West laboratory"))
    monkeypatch.setitem(connection.settings_dict["OPTIONS"], "assume_role", web_role)
    return main, west, test


@pytest.fixture
def saved_new_collection(page, demo, collection_labs):
    main, west, test = collection_labs
    device = open_field_connected(save_offline(page, demo, test))
    return device, main, west


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("route", ["field:device", "field:new-collections"])
def test_switch_in_another_tab_closes_saved_new_collections(saved_new_collection, route):
    device, main, west = saved_new_collection
    saved = stored_collections(device)
    review = device.context.new_page()
    review.goto(reverse(route))
    panel = saved_panel(review)
    panel.get_by_role("button", name="Discard saved collection").click()
    expect(panel.get_by_role("button", name="Discard", exact=True)).to_be_visible()

    switch_lab(device, west)
    expect(panel).not_to_contain_text(SAMPLE_ID)
    expect(panel.get_by_role("button")).to_have_count(0)
    expect(panel.get_by_role("status")).to_contain_text("switch back")
    assert stored_collections(device) == saved

    switch_lab(device, main)
    send_button(saved_panel(device)).click()
    expect(device.locator("[data-field-new-sent-list]")).to_contain_text(SAMPLE_ID)
    assert stored_collections(device) == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("action", ["details", "open", "context menu"])
def test_saved_new_collection_actions_recheck_lab_before_use(saved_new_collection, action):
    device, main, west = saved_new_collection
    review = device.context.new_page()
    route = "field:new-collections" if action == "details" else "field:device"
    review.goto(reverse(route))
    panel = saved_panel(review)
    if action == "details":
        control = panel.get_by_text("View saved details", exact=True)
    else:
        send_button(panel).click()
        control = panel.get_by_role("link", name="Open SUB-")
    control.focus()
    saved = stored_collections(review)
    delay_identity_change(review)
    switch_lab(device, west)
    if action == "context menu":
        assert not link_menu_allowed(control)
    else:
        control.press("Enter")
    expect(panel.get_by_role("status")).to_contain_text("switch back")
    expect(panel.get_by_role("status")).to_be_focused()
    expect(panel).not_to_contain_text(SAMPLE_ID)
    expect(panel.get_by_role("link")).to_have_count(0)
    assert stored_collections(device) == saved
    if action == "details":
        switch_lab(device, main)
        expect(send_button(saved_panel(device))).to_be_enabled()


@pytest.mark.django_db(transaction=True)
def test_late_confirmation_clears_the_copy_without_reopening_the_old_lab(saved_new_collection):
    device, _, west = saved_new_collection
    panel = saved_panel(device)
    other = device.context.new_page()
    other.goto(reverse("field:device"))

    def switch_before_reply(route):
        response = route.fetch()
        assert response.ok
        switch_lab(other, west)
        expect(panel.get_by_role("status")).to_contain_text("switch back")
        route.fulfill(response=response)

    device.route("**" + SEND_URL, switch_before_reply)
    device.evaluate("""() => {
        document.addEventListener("vr:field-drafts-changed", () => {
            document.body.dataset.changed = "yes";
        });
    }""")
    send_button(panel).click()
    expect(device.locator("body")).to_have_attribute("data-changed", "yes")
    assert stored_collections(device) == []
    expect(panel).not_to_contain_text(SAMPLE_ID)
    expect(panel.get_by_role("link")).to_have_count(0)


@pytest.mark.django_db(transaction=True)
def test_missing_field_marker_requires_sign_in_to_recover_new_collections(
    saved_new_collection, demo
):
    device, _, _ = saved_new_collection
    saved = stored_collections(device)
    device.context.clear_cookies(name=LOGIN_COOKIE)
    device.reload()
    expect(device.get_by_role("button", name="Check device clock")).to_be_disabled()
    panel = device.get_by_role("region", name="Saved new collections")
    expect(panel.get_by_role("status")).to_contain_text("sign in again")
    expect(panel).not_to_contain_text(SAMPLE_ID)
    assert stored_collections(device) == saved
    sign_out(device, "^demo_client")
    sign_in(device, "demo_client", demo.password)
    device.goto(reverse("field:device"))
    expect(send_button(saved_panel(device))).to_be_enabled()


def link_menu_allowed(link):
    # The browser can offer Open link in new tab without firing a click.
    return link.evaluate("""link => link.dispatchEvent(
        new MouseEvent("contextmenu", {bubbles: true, cancelable: true})
    )""")


def delay_identity_change(page):
    # Simulate the interval before a polling browser reports the cookie change.
    page.evaluate("""() => {
        document.addEventListener("vr:field-identity-changed", event => {
            event.stopImmediatePropagation();
        }, true);
    }""")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("entry", ["online", "saved", "legacy"])
def test_late_collection_confirmation_stays_in_original_lab(
    page, demo, planned_samples, collection_labs, entry
):
    main, west, _ = collection_labs
    sample = planned_samples[0]
    if entry == "legacy":
        dialog = open_legacy_validation(page, demo, sample)
        field(dialog, "Collection location").fill("Synthetic corrected location")
    else:
        open_planned_samples(page, demo)
        dialog = open_collection(page, sample)
        field(dialog, "Collected at").fill("2025-01-15T08:45")
        if entry == "saved":
            save_collection_on_device(dialog)
    device = page.context.new_page()
    device.goto(reverse("field:device"))
    delay_identity_change(page)

    def switch_before_confirmation(route):
        response = route.fetch()
        assert response.status == 204
        assert response.headers["hx-redirect"] == reverse("field:planned-samples")
        switch_lab(device, west)
        route.fulfill(response=response)

    url = reverse("field:collect-sample", args=[sample.submission_id, sample.pk])
    page.route(f"**{url}", switch_before_confirmation, times=1)
    navigations = []
    page.on("framenavigated", lambda frame: navigations.append(frame.url))
    action = "Send saved collection" if entry == "saved" else "Record collection"
    dialog.get_by_role("button", name=action, exact=True).click()
    expect(dialog.locator("[data-field-collection-status]")).to_contain_text("switch back")
    expect(dialog.locator("[data-field-collection] form")).to_be_hidden()
    if entry == "saved":
        wait_for_local_collection_count(page, 0)
    dialog.get_by_role("button", name="Close form", exact=True).click()
    expect(dialog).to_be_hidden()
    assert not navigations
    device.reload()
    expect(device.locator(".vr-messages")).to_contain_text(f"{main.name} — Collection recorded.")
    with lab_scope(sample.submission.created_by, main.pk):
        sample.refresh_from_db()
        assert sample.collected_at is not None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("surface", ["page", "dialog", "review"])
def test_switch_keeps_saved_planned_collection(
    page, demo, planned_samples, collection_labs, surface
):
    main, west, _ = collection_labs
    sample = planned_samples[0]
    open_planned_samples(page, demo)
    if surface == "dialog":
        open_collection(page, sample)
    elif surface == "review":
        page.goto(reverse("field:review-shipment", args=[sample.submission_id]))
        # The dialog must work even when its own script arrives too late for form setup.
        page.route("**/field-collections.js", lambda route: route.abort())
        page.get_by_role("link", name=f"Record collection for {sample.client_sample_id}").click()
    else:
        page.goto(reverse("field:collect-sample", args=[sample.submission_id, sample.pk]))
    plan = page.get_by_role("dialog").get_by_role("region", name="Collection plan")
    expect(plan).to_be_visible()
    shipment = page.get_by_role("dialog").get_by_role("link", name=sample.submission.number)
    expect(shipment).to_be_visible()
    form = page.locator("[data-field-collection][data-scope]")
    field(form, "Collection location").fill("Original field location")
    save_collection_on_device(form)
    saved = _saved_rows(page)
    device = page.context.new_page()
    device.goto(reverse("field:device"))
    field(form, "Collection location").fill("Unsaved change")
    if surface == "page":
        delay_identity_change(page)
    switch_lab(device, west)
    if surface == "page":
        form.get_by_role("button", name="Save on this device").click()
    expect(form.locator("[data-field-collection-status]")).to_contain_text("switch back")
    expect(form.locator("form")).to_be_hidden()
    expect(form.locator("[data-field-print]")).to_be_hidden()
    expect(plan).to_be_hidden()
    expect(shipment).to_be_hidden()
    if surface == "review":
        page.get_by_role("button", name="Close form", exact=True).click()
        page.get_by_role("button", name="Discard changes", exact=True).click()
        expect(page.locator("#shipment-review-closed")).to_be_focused()
        submit = page.get_by_role("button", name="Submit to laboratory")
        expect(submit).to_have_attribute("aria-describedby", "shipment-review-closed")
        expect(page.locator("#shipment-submit-blocker")).to_have_count(0)
    assert _saved_rows(device) == saved
    switch_lab(device, main)
    device.get_by_role("region", name="Saved collections").get_by_role(
        "link", name=sample.client_sample_id, exact=True
    ).click()
    expect(field(device, "Collection location")).to_have_value("Original field location")
    expect(device.get_by_role("region", name="Collection plan")).to_be_visible()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("action", ["switch", "edit", "context menu"])
def test_switch_hides_collection_plan_without_requested_tests(
    page, demo, planned_samples, collection_labs, action
):
    _, west, _ = collection_labs
    open_planned_samples(page, demo)
    dialog = open_collection(page, planned_samples[-1])
    plan = dialog.get_by_role("region", name="Collection plan")
    edit = dialog.get_by_role("link", name="Edit sample")
    expect(plan).to_be_visible()
    expect(edit).to_be_visible()
    edit_url = edit.get_attribute("href")
    requests = []
    page.on("request", lambda request: requests.append(request.url))
    device = page.context.new_page()
    device.goto(reverse("field:device"))
    edit.focus()
    if action != "switch":
        delay_identity_change(page)
    switch_lab(device, west)
    if action == "context menu":
        assert not link_menu_allowed(edit)
    elif action == "edit":
        edit.press("Enter")
    expect(plan).to_be_hidden()
    expect(edit).to_be_hidden()
    expect(dialog).to_contain_text("switch back")
    expect(dialog.locator("[data-field-collection-status]")).to_be_focused()
    assert not any(url.endswith(edit_url) for url in requests)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("delayed", [False, True])
def test_switch_hides_legacy_collection_after_validation(
    page, demo, planned_samples, collection_labs, delayed
):
    _, west, _ = collection_labs
    dialog = open_legacy_validation(page, demo, planned_samples[0])
    location = field(dialog, "Collection location")
    location.fill("Synthetic correction")
    device = page.context.new_page()
    device.goto(reverse("field:device"))
    if delayed:
        delay_identity_change(page)
    switch_lab(device, west)
    if delayed:
        dialog.locator("[data-field-data] summary").press("Enter")
    expect(dialog).to_contain_text("switch back")
    expect(location).to_be_hidden()
    expect(dialog.get_by_role("region", name="Collection plan")).to_be_hidden()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", ["same lab", "switch", "delayed notification"])
def test_lab_while_confirming_collection_navigation(
    page, demo, planned_samples, collection_labs, change
):
    _, west, _ = collection_labs
    sample = planned_samples[0]
    open_planned_samples(page, demo)
    device = page.context.new_page()
    device.goto(reverse("field:device"))
    dialog = open_collection(page, sample)
    field(dialog, "Collection location").fill("Unsaved location")
    dialog.get_by_role("link", name=sample.submission.number).click()
    discard = page.get_by_role("button", name="Discard changes", exact=True)
    expect(discard).to_be_visible()
    if change == "same lab":
        discard.click()
        expect(page).to_have_url(
            reverse("client_commercial:submission-detail", args=[sample.submission_id])
        )
        return
    if change == "delayed notification":
        delay_identity_change(page)
    switch_lab(device, west)
    discard.click()
    expect(discard).to_be_hidden()
    expect(dialog).to_contain_text("switch back")
    expect(dialog.get_by_role("region", name="Collection plan")).to_be_hidden()
    expect(page).to_have_url(reverse("field:planned-samples"))


def switch_during_status_check(page, device, west):
    delay_identity_change(page)

    def switch_before_reply(route):
        response = route.fetch()
        assert response.ok
        switch_lab(device, west)
        route.fulfill(response=response)

    page.route(f"**{reverse('field:collection-status')}", switch_before_reply, times=1)


@pytest.fixture
def prepared_review(page, demo, planned_samples, collection_labs):
    main, west, _ = collection_labs
    sample = planned_samples[0]
    shipment = sample.submission
    open_shipment(page, demo, shipment).click()
    expect(page.locator("[data-field-preparation-status]")).to_contain_text(
        "3 of 3 eligible samples ready offline."
    )
    offline = launch_field_offline(page)
    offline.context.set_offline(False)
    device = offline.context.new_page()
    device.goto(reverse("field:device"))
    return offline, device, main, west, sample


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("surface", "action"),
    [
        ("connected", "capture"),
        ("connected", "pending"),
        ("reopened", "capture"),
        ("reopened", "pending"),
        ("reopened", "expiry"),
    ],
)
def test_device_position_stays_in_the_original_lab(prepared_review, settings, surface, action):
    page, device, _, west, sample = prepared_review
    if surface == "reopened":
        open_reopened_sample(page, sample)
        status = page.locator("[data-field-offline-status]")
    else:
        page.goto(reverse("field:collect-sample", args=[sample.submission_id, sample.pk]))
        status = page.locator("[data-field-collection-status]")
    capture = page.get_by_role("button", name="Capture device position")
    expect(capture).to_be_enabled()
    page.evaluate("""() => {
        navigator.geolocation.getCurrentPosition = success => { window.returnPosition = success; };
    }""")
    delay_identity_change(page)
    pending = action != "capture"
    if pending:
        capture.press("Enter")
        expect(page.get_by_role("button", name="Cancel position request")).to_be_visible()
        reading = page.locator('input[name="device_position"]').element_handle()
    switch_lab(device, west)
    if action == "expiry":
        # The offline window ends before the callback, while the shell timer is still pending.
        page.evaluate(
            """days => {
                const expired = Date.now() + days * 86_400_000 + 1000;
                Date.now = () => expired;
            }""",
            settings.FIELD_OFFLINE_CAPTURE_DAYS,
        )
    if pending:
        page.evaluate(
            "coords => window.returnPosition({coords, timestamp: Date.now()})", GEOLOCATION
        )
        assert reading.input_value() == ""
    else:
        capture.press("Enter")
        assert not page.evaluate("!!window.returnPosition")
    expect(status).to_contain_text("switch back")
    expect(capture).to_be_hidden()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("surface", ["connected", "reopened"])
def test_field_readings_recheck_lab_before_expanding(prepared_review, surface):
    page, device, _, west, sample = prepared_review
    if surface == "reopened":
        open_reopened_sample(page, sample)
        status = page.locator("[data-field-offline-status]")
    else:
        page.goto(reverse("field:collect-sample", args=[sample.submission_id, sample.pk]))
        status = page.locator("[data-field-collection-status]")
    form = page.locator("[data-field-collection]")
    summary = form.locator("[data-field-data] summary")
    summary.click()
    ph = form.get_by_role("group", name="pH", exact=True)
    field(ph, "Value").fill("7.2500")
    field(ph, "Time measured").fill("2025-01-15T08:55")
    save_collection_on_device(form)
    saved = _saved_rows(page)
    summary.click()
    expect(ph).to_be_hidden()
    delay_identity_change(page)
    switch_lab(device, west)
    summary.press("Enter")
    expect(status).to_contain_text("switch back")
    expect(status).to_be_focused()
    expect(summary).to_be_hidden()
    assert _saved_rows(device) == saved


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "action",
    ["Save on this device", "Mark ready to send", "Queue for delivery", "Print saved collection"],
)
def test_reopened_collection_actions_recheck_lab_before_use(prepared_review, action):
    page, device, main, west, sample = prepared_review
    save_reopened_observation(page, sample, "Saved creek location")
    form = page.locator("[data-field-offline-form]")
    field(form, "Collection location").fill("Unsaved change")
    button = form.get_by_role("button", name=action, exact=True)
    expect(button).to_be_enabled()
    page.evaluate("() => { window.print = () => { window.printed = true; }; }")
    delay_identity_change(page)
    switch_lab(device, west)
    button.press("Enter")
    status = page.locator("[data-field-offline-status]")
    expect(status).to_contain_text("switch back")
    expect(status).to_be_focused()
    expect(form).to_be_empty()
    assert not page.evaluate("window.printed")

    switch_lab(device, main)
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    open_reopened_sample(page, sample)
    expect(field(form, "Collection location")).to_have_value("Saved creek location")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("action", ["bottle", "sample", "camera", "pending", "notification"])
def test_offline_list_stays_in_its_laboratory(prepared_review, action):
    offline, device, main, west, sample = prepared_review
    row = offline_sample(offline, sample)
    expect(row).to_be_visible()
    bottle = field(reopened_bottle_lookup(offline), "Planned bottle code")
    bottle.fill(f"PLN-{sample.submission_id}-{sample.pk}-01")
    if action != "notification":
        delay_identity_change(offline)
    if action == "pending":
        # Hold the saved entries while the prepared list refreshes.
        offline.evaluate("""() => {
            const read = IDBIndex.prototype.getAll;
            IDBIndex.prototype.getAll = function (...args) {
                const request = read.apply(this, args);
                if (this.objectStore.name === "collections") {
                    IDBIndex.prototype.getAll = read;
                    const tx = this.objectStore.transaction;
                    const finish = tx.oncomplete;
                    tx.oncomplete = () => { window.finishList = finish; };
                }
                return request;
            };
            window.dispatchEvent(new Event("focus"));
        }""")
        offline.wait_for_function("!!window.finishList")
    switch_lab(device, west)
    if action == "pending":
        offline.evaluate("window.finishList()")
    elif action == "sample":
        row.press("Enter")
    elif action == "camera":
        offline.get_by_role("button", name="Scan with camera").press("Enter")
    elif action == "bottle":
        bottle.press("Enter")

    status = offline.locator("[data-field-offline-status]")
    expect(row).to_have_count(0)
    expect(reopened_bottle_lookup(offline)).to_be_hidden()
    expect(status).to_contain_text("switch back")
    expect(status).to_be_focused()
    expect(offline.locator("[data-field-offline-form]")).to_be_empty()
    switch_lab(device, main)
    offline.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(bottle).to_be_visible()
    expect(bottle).to_have_value("")
    open_reopened_sample(offline, sample)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("action", ["focus", "back"])
def test_offline_tab_stays_with_its_lab_when_both_labs_are_registered(prepared_review, action):
    offline, device, main, west, sample = prepared_review
    status = offline.locator("[data-field-offline-status]")
    if action == "back":
        open_reopened_sample(offline, sample)
        delay_identity_change(offline)
    else:
        expect(offline_sample(offline, sample)).to_be_visible()

    switch_lab(device, west)
    field(device, "Device name").fill("West tablet")
    device.get_by_role("button", name="Register this browser").click()
    expect(device.locator(".vr-page-meta .vr-status")).to_have_text("Active")
    if action == "back":
        offline.get_by_role("button", name="Back to prepared samples").press("Enter")
    else:
        offline.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(status).to_contain_text("switch back")
    expect(offline.locator("[data-field-offline-form]")).to_be_empty()

    # A fresh launch belongs to West. It must not pick up Main's prepared
    # shipment when the original tab recovers.
    away = launch_field_offline(offline.context.new_page())
    away_status = away.locator("[data-field-offline-status]")
    expect(away_status).to_contain_text("No field work is prepared")
    offline.context.set_offline(False)
    switch_lab(device, main)
    offline.evaluate("window.dispatchEvent(new Event('focus'))")
    open_reopened_sample(offline, sample)
    away.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(away_status).to_contain_text("switch back")
    expect(offline_sample(away, sample)).to_have_count(0)


@pytest.mark.django_db(transaction=True)
def test_reopened_declaration_rechecks_lab_before_expanding(prepared_review):
    offline, device, main, west, sample = prepared_review
    shipment_entry(offline, sample.submission).click()
    summary = declaration_summary(offline)
    summary.press("Enter")  # The saved declaration opens expanded.
    expect(summary.locator("..")).to_have_js_property("open", False)
    delay_identity_change(offline)
    switch_lab(device, west)
    summary.press("Enter")
    status = offline.locator("[data-field-offline-status]")
    expect(status).to_contain_text("switch back")
    expect(status).to_be_focused()
    expect(offline.locator("[data-field-offline-form]")).to_be_empty()

    switch_lab(device, main)
    offline.evaluate("window.dispatchEvent(new Event('focus'))")
    shipment_entry(offline, sample.submission).click()
    expect(summary.locator("..")).to_contain_text(sample.client_sample_id)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("review", "action"),
    [("collection", "open"), ("shipment", "open"), ("shipment", "context menu")],
)
def test_lab_switch_stops_online_review_from_prepared_work(prepared_review, review, action):
    offline, device, main, west, sample = prepared_review
    shipment = sample.submission
    if review == "shipment":
        shipment_entry(offline, shipment).click()
    else:
        open_reopened_sample(offline, sample)
    link = offline.get_by_role("link", name=f"Review current {review} online")
    expect(link).to_be_visible()
    link.focus()
    if action == "context menu":
        assert link_menu_allowed(link)
    if review == "shipment" and action == "open":
        switch_during_status_check(offline, device, west)
    else:
        delay_identity_change(offline)
        switch_lab(device, west)
    if action == "context menu":
        assert not link_menu_allowed(link)
    else:
        link.press("Enter")
    status = offline.locator("[data-field-offline-status]")
    expect(status).to_contain_text("switch back")
    expect(status).to_be_focused()
    expect(link).to_be_hidden()
    expect(offline.locator("[data-field-offline-form]")).to_be_empty()
    switch_lab(device, main)
    offline.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(shipment_entry(offline, shipment)).to_be_visible()
    open_reopened_sample(offline, sample)


@pytest.mark.django_db(transaction=True)
def test_late_shipment_review_cannot_redirect_a_reopened_sample(prepared_review):
    offline, device, main, west, sample = prepared_review
    shipment_entry(offline, sample.submission).click()

    def return_before_reply(route):
        response = route.fetch()
        assert response.ok
        switch_lab(device, west)
        expect(offline.locator("[data-field-offline-status]")).to_contain_text("switch back")
        switch_lab(device, main)
        open_reopened_sample(offline, sample)
        route.fulfill(response=response)

    status = f"**{reverse('field:collection-status')}"
    offline.route(status, return_before_reply, times=1)
    with offline.expect_response(status):
        offline.get_by_role("link", name="Review current shipment online").press("Enter")
    link = offline.get_by_role("link", name="Review current collection online")
    expect(link).not_to_have_attribute("aria-busy", "true")
    offline.get_by_role("button", name="Back to prepared samples").click()
    expect(shipment_entry(offline, sample.submission)).to_be_visible()


@pytest.mark.django_db(transaction=True)
def test_switch_during_planned_collection_discard_keeps_the_draft(
    page, demo, planned_samples, collection_labs
):
    _, west, _ = collection_labs
    sample = planned_samples[0]
    open_planned_samples(page, demo)
    page.goto(reverse("field:collect-sample", args=[sample.submission_id, sample.pk]))
    form = page.locator("[data-field-collection][data-scope]")
    save_collection_on_device(form)
    saved = _saved_rows(page)
    device = page.context.new_page()
    device.goto(reverse("field:device"))
    form.get_by_role("button", name="Discard saved collection").click()
    switch_during_status_check(page, device, west)
    form.get_by_role("button", name="Discard", exact=True).click()
    expect(form.locator("[data-field-collection-status]")).to_contain_text("switch back")
    assert _saved_rows(device) == saved


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("action", ["open", "context menu", "send", "details"])
def test_saved_collection_actions_recheck_lab_before_use(
    page, demo, planned_samples, collection_labs, action
):
    main, west, _ = collection_labs
    sample = planned_samples[0]
    panel, send = _open_saved_ready_collection(page, demo, sample)
    saved = _saved_rows(page)
    link = panel.get_by_role("link", name=sample.client_sample_id, exact=True)
    details = panel.get_by_text("View saved details", exact=True)
    control = {"open": link, "context menu": link, "send": send, "details": details}[action]
    device = page.context.new_page()
    device.goto(reverse("field:device"))
    control.focus()
    delay_identity_change(page)
    switch_lab(device, west)
    requests = []
    page.on("request", lambda request: requests.append(request.url))
    if action == "context menu":
        assert not link_menu_allowed(link)
    else:
        control.press("Enter")
    expect(panel.get_by_role("status")).to_contain_text("switch back")
    expect(panel.get_by_role("status")).to_be_focused()
    expect(panel).not_to_contain_text(sample.client_sample_id)
    collection_url = reverse("field:collect-sample", args=[sample.submission_id, sample.pk])
    status_url = reverse("field:collection-status")
    assert not any(url.endswith((collection_url, status_url)) for url in requests)
    assert _saved_rows(device) == saved
    switch_lab(device, main)
    recovered = device.get_by_role("button", name=f"Send collection for {sample.client_sample_id}")
    expect(recovered).to_be_enabled()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("action", ["discard", "print"])
def test_switch_during_saved_collection_check_keeps_the_draft(
    page, demo, planned_samples, collection_labs, action
):
    main, west, _ = collection_labs
    sample = planned_samples[0]
    open_planned_samples(page, demo)
    save_collection_on_device(open_collection(page, sample))
    saved = _saved_rows(page)
    page.goto(reverse("field:device"))
    panel = page.get_by_role("region", name="Saved collections")
    expect(panel).to_contain_text(sample.client_sample_id)
    device = page.context.new_page()
    device.goto(reverse("field:device"))
    page.evaluate("() => { window.print = () => { window.printInvoked = true; }; }")
    switch_during_status_check(page, device, west)
    if action == "discard":
        panel.get_by_role("button", name="Discard saved collection").click()
        panel.get_by_role("button", name="Discard", exact=True).click()
    else:
        panel.get_by_role("button", name="Print saved collection").click()
    expect(panel.get_by_role("status")).to_contain_text("switch back")
    expect(panel).not_to_contain_text(sample.client_sample_id)
    assert not page.evaluate("Boolean(window.printInvoked)")
    assert _saved_rows(device) == saved
    switch_lab(device, main)
    expect(device.get_by_role("region", name="Saved collections")).to_contain_text(
        sample.client_sample_id
    )


@pytest.mark.django_db(transaction=True)
def test_missing_field_marker_keeps_saved_planned_collection_hidden(
    page, demo, planned_samples, collection_labs
):
    sample = planned_samples[0]
    open_planned_samples(page, demo)
    save_collection_on_device(open_collection(page, sample))
    saved = _saved_rows(page)
    page.context.clear_cookies(name=LOGIN_COOKIE)
    page.goto(reverse("field:planned-samples"))
    panel = page.get_by_role("region", name="Saved collections")
    expect(panel.get_by_role("status")).to_contain_text("sign in again")
    expect(panel).not_to_contain_text(sample.client_sample_id)
    assert _saved_rows(page) == saved
    sign_out(page, "^demo_client")
    sign_in(page, "demo_client", demo.password)
    page.goto(reverse("field:device"))
    expect(panel).to_contain_text(sample.client_sample_id)


def open_after_switch(page, url, device, west):
    def switch_before_opening(route):
        response = route.fetch()
        assert response.ok
        switch_lab(device, west)
        route.fulfill(response=response)

    page.route(f"**{url}", switch_before_opening, times=1)
    page.goto(url)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("route", ["field:device", "field:planned-samples"])
def test_late_page_skips_saved_work_checks_in_another_lab(
    page, demo, planned_samples, collection_labs, route
):
    main, west, _ = collection_labs
    sample = planned_samples[0]
    open_planned_samples(page, demo)
    save_collection_on_device(open_collection(page, sample))
    saved = _saved_rows(page)
    device = page.context.new_page()
    device.goto(reverse("field:device"))
    late = page.context.new_page()
    requests = []
    late.on("request", lambda request: requests.append(request.url))
    # The service worker handles the exact /field/ launch URL before page routing.
    open_after_switch(late, f"{reverse(route)}?review=1", device, west)

    expect(late.locator("[data-field-recovery-status]")).to_contain_text("switch back")
    assert not any(url.endswith(reverse("field:collection-status")) for url in requests)
    if route == "field:device":
        expect(late.locator(".vr-page-actions a")).to_have_count(0)
        expect(late.get_by_role("region", name="Device clock")).to_contain_text("switch back")
        expect(late.locator("[data-field-new-recovery-status]")).to_contain_text("switch back")
        expect(late.locator("[data-field-handover-recovery-status]")).to_contain_text(
            ["switch back"] * 3
        )
    assert _saved_rows(late) == saved
    switch_lab(device, main)
    expect(device.get_by_role("region", name="Saved collections")).to_contain_text(
        sample.client_sample_id
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("label", "route", "action"),
    [
        ("Start from a kit", "client_commercial:submission-from-kit", "open"),
        ("Start from a kit", "client_commercial:submission-from-kit", "retry"),
        ("New collections", "field:new-collections", "middle click"),
        ("Planned samples", "field:planned-samples", "context menu"),
    ],
)
def test_device_links_stay_in_the_original_lab(page, demo, collection_labs, label, route, action):
    main, west, _ = collection_labs
    _register_browser(page, demo.password, "Field tablet")
    device = page.context.new_page()
    device.goto(reverse("field:device"))
    links = page.locator("main .vr-page-actions")
    link = links.get_by_role("link", name=label)
    expect(link).to_be_visible()
    if action == "retry":
        page.route(f"**{reverse(route)}", lambda request: request.fulfill(status=503), times=1)
        link.click()
        retry = page.get_by_role("button", name="Try again")
        expect(retry).to_be_visible()
    delay_identity_change(page)
    switch_lab(device, west)
    requests = []
    page.context.on("request", lambda request: requests.append(request.url))
    if action == "open":
        link.press("Enter")
    elif action == "retry":
        retry.click()
        dialog = page.get_by_role("dialog")
        expect(dialog).to_contain_text("switch back")
        dialog.get_by_role("button", name="Close form", exact=True).click()
    elif action == "middle click":
        link.click(button="middle")
    else:
        assert not link_menu_allowed(link)
    assert not any(reverse(route) in url for url in requests)
    expect(links.locator("a")).to_have_count(0)
    notice = page.get_by_role("alert").filter(has_text="Field device links closed")
    expect(notice).to_contain_text("switch back")
    expect(notice).to_be_focused()

    switch_lab(device, main)
    page.reload()
    expect(page.locator("[data-field-recovery-status]")).to_contain_text("No collections")
    page.context.clear_cookies(name=f"{GRANT_COOKIE}_{main.pk}")
    assert page.evaluate("vrFieldIdentity.current()") is None
    link.click()
    if label == "Start from a kit":
        dialog = page.get_by_role("dialog", name=label)
        expect(dialog).to_be_visible()
        switch_lab(device, west)
        expect(links.locator("a")).to_have_count(0)
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        expect(notice).to_be_focused()
    else:
        expect(page).to_have_url(reverse(route))


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("switch", ["before check", "during check", "after check"])
def test_device_clock_stays_in_the_original_lab(page, demo, collection_labs, switch):
    main, west, _ = collection_labs
    _register_browser(page, demo.password, "Clock tablet")
    expect(page.locator("[data-field-recovery-status]")).to_contain_text("No collections")
    clock = page.get_by_role("region", name="Device clock")
    check = clock.get_by_role("button", name="Check device clock")
    status = clock.get_by_role("status")
    device = page.context.new_page()
    device.goto(reverse("field:device"))
    if switch == "before check":
        delay_identity_change(page)
        switch_lab(device, west)
        requests = []
        page.on("request", lambda request: requests.append(request.url))
        check.press("Enter")
        assert not any(url.endswith(reverse("field:collection-status")) for url in requests)
    elif switch == "during check":
        switch_during_status_check(page, device, west)
        check.click()
    else:
        # The online clock comparison does not need the offline capture grant.
        page.context.clear_cookies(name=GRANT_COOKIE)
        check.click()
        expect(status).to_contain_text("Checked at")
        switch_lab(device, west)

    expect(status).to_contain_text("switch back")
    expect(status).not_to_contain_text("Checked at")
    expect(check).to_be_disabled()
    switch_lab(device, main)
    page.reload()
    check.click()
    expect(status).to_contain_text("Checked at")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("action", ["search", "open", "context menu", "prepare", "late", "columns"])
def test_new_collection_projects_stay_in_the_original_lab(page, demo, collection_labs, action):
    main, west, _ = collection_labs
    row = prepare_project(page, demo)
    device = page.context.new_page()
    device.goto(reverse("field:device"))
    url = reverse("field:new-collections")
    search = page.get_by_role("search", name="Filter projects").get_by_role("searchbox")
    if action == "late":
        open_after_switch(page, f"{url}?q=Creek", device, west)
    elif action == "columns":
        page.get_by_role("button", name="Columns", exact=True).click()
        dialog = page.get_by_role("dialog", name="Columns")
        expect(dialog).to_be_visible()
        switch_lab(device, west)
        expect(search).to_have_count(0)
        dialog.get_by_role("button", name="Done").click()
        expect(dialog).to_be_hidden()
    else:
        search.fill("Creek")
        delay_identity_change(page)
        switch_lab(device, west)
        requests = []
        page.on("request", lambda request: requests.append(request.url))
        if action == "search":
            search.press("Enter")
        elif action == "open":
            row.get_by_role("link", name=PROJECT).click()
        elif action == "context menu":
            assert not link_menu_allowed(row.get_by_role("link", name=PROJECT))
        else:
            page.get_by_role("button", name="Prepare for offline use").click()
        assert not any(url in request for request in requests)

    notice = page.get_by_role("alert").filter(has_text="Project list closed")
    expect(notice).to_contain_text("switch back")
    if action in {"search", "columns"}:
        expect(notice).to_be_focused()
    expect(search).to_have_count(0)
    expect(page.get_by_role("main")).not_to_contain_text(PROJECT)
    switch_lab(device, main)
    page.goto(url)
    expect(row).to_contain_text("Ready offline")


@pytest.mark.django_db(transaction=True)
def test_project_search_needs_the_original_sign_in_but_not_the_offline_grant(
    page, demo, collection_labs
):
    _, west, _ = collection_labs
    row = prepare_project(page, demo)
    page.context.clear_cookies(name=GRANT_COOKIE)
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(page.locator("[data-field-project-preparation-status]")).to_contain_text(
        "could not be verified"
    )
    search = page.get_by_role("search", name="Filter projects").get_by_role("searchbox")
    search.fill("Creek")
    search.press("Enter")
    expect(page.get_by_role("link", name="Clear all")).to_be_visible()
    expect(row).to_be_visible()

    device = page.context.new_page()
    device.goto(reverse("field:device"))
    switch_lab(device, west)
    expect(search).to_have_count(0)
    expect(row).to_have_count(0)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "action", ["sample", "submission", "context menu", "prepare", "columns", "dialog", "retry"]
)
def test_planned_sample_list_closes_on_lab_switch(
    page, demo, planned_samples, collection_labs, action
):
    main, west, _ = collection_labs
    sample = planned_samples[0]
    open_planned_samples(page, demo)
    device = page.context.new_page()
    device.goto(reverse("field:device"))
    row = sample_row(page, sample)
    if action == "columns":
        page.get_by_role("button", name="Columns", exact=True).click()
        dialog = page.get_by_role("dialog", name="Columns")
        expect(dialog).to_be_visible()
        switch_lab(device, west)
        dialog.get_by_role("button", name="Done").click()
    elif action == "dialog":
        dialog = open_collection(page, sample)
        switch_lab(device, west)
        expect(dialog).to_contain_text("switch back")
        dialog.get_by_role("button", name="Close form", exact=True).click()
    else:
        if action == "retry":
            disconnect(page)
            row.get_by_role("link", name=sample.client_sample_id, exact=True).click()
            dialog = page.get_by_role("dialog", name="Form unavailable")
            expect(dialog).to_be_visible()
            page.context.set_offline(False)
            page.wait_for_function("navigator.onLine")
        elif action == "prepare":
            select_sample(page, sample).check()
        delay_identity_change(page)
        switch_lab(device, west)
        requests = []
        page.on("request", lambda request: requests.append(request.url))
        if action == "prepare":
            page.get_by_role("button", name="Prepare for offline use").click()
        elif action == "context menu":
            link = row.get_by_role("link", name=sample.client_sample_id, exact=True)
            link.focus()
            assert not link_menu_allowed(link)
        elif action == "retry":
            dialog.get_by_role("button", name="Try again").click()
            expect(dialog).to_contain_text("switch back")
            dialog.get_by_role("button", name="Close form", exact=True).click()
        else:
            label = sample.client_sample_id if action == "sample" else sample.submission.number
            row.get_by_role("link", name=label, exact=True).press("Enter")
        assert not any("/planned-samples/" in url or "/submissions/" in url for url in requests)

    notice = page.get_by_role("alert").filter(has_text="Sample list closed")
    expect(notice).to_contain_text("switch back")
    expect(notice).to_be_focused()
    expect(page.get_by_role("main")).not_to_contain_text(sample.client_sample_id)
    switch_lab(device, main)
    page.goto(reverse("field:planned-samples"))
    expect(row).to_be_visible()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("late_page", [False, True])
def test_planned_sample_search_stays_in_the_original_lab(
    page, demo, planned_samples, collection_labs, late_page
):
    main, west, _ = collection_labs
    sample = planned_samples[0]
    open_planned_samples(page, demo)
    device = page.context.new_page()
    device.goto(reverse("field:device"))
    url = reverse("field:planned-samples")
    toolbar = page.get_by_role("search", name="Filter planned samples")
    search = toolbar.get_by_role("searchbox", name="Search")
    bottle = toolbar.get_by_label("Planned bottle code", exact=True)
    code = f"PLN-{sample.submission_id}-{sample.pk}-01"
    if late_page:
        open_after_switch(page, f"{url}?q=unmatched", device, west)
    else:
        bottle.fill(code)
        delay_identity_change(page)
        switch_lab(device, west)
        bottle.press("Enter")

    expect(page.locator("#field-samples-closed")).to_be_visible()
    expect(toolbar).to_have_count(0)
    expect(bottle).to_have_count(0)
    expect(search).to_have_count(0)
    switch_lab(device, main)
    page.goto(url)
    bottle.fill(code)
    bottle.press("Enter")
    expect(page.locator("[data-field-plan]")).to_have_count(1)
    expect(page.locator("[data-field-plan]")).to_contain_text(sample.client_sample_id)


@pytest.mark.django_db(transaction=True)
def test_connected_search_survives_loss_of_only_the_offline_grant(
    page, demo, planned_samples, collection_labs
):
    open_planned_samples(page, demo)
    expect(page.locator("[data-field-recovery-status]")).to_contain_text("No collections")
    page.context.clear_cookies(name=GRANT_COOKIE)
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(page.locator("[data-field-preparation-status]")).to_contain_text("could not be verified")
    search = page.get_by_role("searchbox", name="Search", exact=True)
    expect(search).to_be_enabled()
    search.fill(planned_samples[0].client_sample_id)
    search.press("Enter")
    expect(page.locator("[data-field-plan]")).to_have_count(1)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "action", ["sample", "prepare", "bottle", "retry", "shipment", "declaration"]
)
def test_shipment_sample_list_rechecks_lab_before_acting(
    page, demo, planned_samples, collection_labs, action
):
    _, west, _ = collection_labs
    sample = planned_samples[0]
    prepare = open_shipment(page, demo, sample.submission)
    device = page.context.new_page()
    device.goto(reverse("field:device"))
    table = page.get_by_role("table", name="Uncollected samples")
    link = table.get_by_role("link", name=sample.client_sample_id, exact=True)
    if action == "bottle":
        prepare.click()
        bottle = page.get_by_label("Planned bottle code", exact=True)
        bottle.fill(f"PLN-{sample.submission_id}-{sample.pk}-01")
    elif action == "retry":
        disconnect(page)
        link.click()
        dialog = page.get_by_role("dialog", name="Form unavailable")
        expect(dialog).to_be_visible()
        page.context.set_offline(False)
        page.wait_for_function("navigator.onLine")

    delay_identity_change(page)
    switch_lab(device, west)
    requests = []
    page.on("request", lambda request: requests.append(request.url))
    if action == "prepare":
        prepare.click()
    elif action == "bottle":
        bottle.press("Enter")
    elif action == "retry":
        dialog.get_by_role("button", name="Try again").click()
        expect(dialog).to_contain_text("switch back")
        dialog.get_by_role("button", name="Close form", exact=True).click()
    elif action == "shipment":
        page.get_by_role("link", name=sample.submission.number, exact=True).press("Enter")
    elif action == "declaration":
        declaration_summary(page).press("Enter")
    else:
        link.press("Enter")
    notice = page.get_by_role("alert").filter(has_text="Sample list closed")
    expect(notice).to_be_focused()
    expect(notice).to_contain_text("switch back")
    expect(table).to_have_count(0)
    expect(page.get_by_role("main")).not_to_contain_text(sample.client_sample_id)
    assert not any("/planned-samples/" in url or "/submissions/" in url for url in requests)
    if action == "prepare":
        assert not any(url.endswith(reverse("field:collection-status")) for url in requests)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("pending", ["launch", "saved plans", "prepared samples"])
def test_switch_while_shipment_status_is_pending(
    page, demo, planned_samples, collection_labs, pending
):
    _, west, _ = collection_labs
    prepare = open_shipment(page, demo, planned_samples[0].submission)
    device = page.context.new_page()
    device.goto(reverse("field:device"))
    expect(page.locator("[data-field-recovery-status]")).to_contain_text("No collections")
    if pending == "prepared samples":
        prepare.click()
        expect(page.locator("[data-field-preparation-status]")).to_contain_text("3 of 3")
    elif pending == "launch":
        page.evaluate("""() => {
            window.vrFieldLaunchReady = new Promise(resolve => window.resume = resolve);
        }""")
        prepare.click()
        expect(page.locator("[data-field-preparation-status]")).to_contain_text("Preparing")
    else:
        # Hold completion of the prepared plan read during a saved collections refresh.
        page.evaluate("""() => {
            const get = IDBObjectStore.prototype.get;
            IDBObjectStore.prototype.get = function (...args) {
                const request = get.apply(this, args);
                if (this.name === "preparationClock") {
                    IDBObjectStore.prototype.get = get;
                    const finish = this.transaction.oncomplete;
                    this.transaction.oncomplete = () => { window.resume = finish; };
                }
                return request;
            };
            document.querySelector("[data-field-recovery]").dispatchEvent(
                new Event("vr:field-refresh")
            );
        }""")
        page.wait_for_function("typeof window.resume === 'function'")

    delay_identity_change(page)
    switch_lab(device, west)
    requests = []
    page.on("request", lambda request: requests.append(request.url))
    if pending == "prepared samples":
        page.evaluate("window.dispatchEvent(new Event('focus'))")
    else:
        page.evaluate("window.resume(true)")
    status = page.locator(
        "[data-field-recovery-status]" if pending == "saved plans" else "#field-samples-closed"
    )
    expect(status).to_be_visible()
    expect(status).to_contain_text("switch back")
    assert not any(url.endswith(reverse("field:collection-status")) for url in requests)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("action", ["open", "late page", "context menu"])
def test_prepare_shipment_review_stays_in_the_original_lab(
    page, demo, planned_samples, collection_labs, action
):
    main, west, _ = collection_labs
    shipment = planned_samples[0].submission
    open_planned_samples(page, demo)
    device = page.context.new_page()
    device.goto(reverse("field:device"))
    url = reverse("field:prepare-shipment", args=[shipment.pk])
    review = page.get_by_role("link", name="Review shipment", exact=True)
    if action == "late page":
        requests = []
        page.on("request", lambda request: requests.append(request.url))
        open_after_switch(page, url, device, west)
        expect(page.locator("[data-field-recovery-status]")).to_contain_text("switch back")
        assert not any(url.endswith(reverse("field:collection-status")) for url in requests)
    else:
        page.goto(url)
        expect(review).to_be_enabled()
        delay_identity_change(page)
        switch_lab(device, west)
        if action == "context menu":
            assert not link_menu_allowed(review)
        else:
            review.press("Enter")

    expect(review).to_be_disabled()
    expect(page.locator("#field-samples-closed")).to_contain_text("switch back")
    expect(page.get_by_role("main")).not_to_contain_text(shipment.number)
    expect(page.locator("[data-field-review-offline]")).to_contain_text("switch back")
    switch_lab(device, main)
    page.bring_to_front()
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(review).to_be_enabled()
    review.press("Enter")
    expect(page.get_by_role("heading", name="Review shipment", level=1)).to_be_visible()


@pytest.fixture
def ready_shipment(demo):
    call_command("seed_commercial_demo", verbosity=0)
    shipment = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    return submissions.delete_sample(
        actor=shipment.created_by,
        submission_id=shipment.pk,
        sample_id=shipment.samples.get(collected_at=None).pk,
        expected_revision=shipment.revision,
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", ["switch", "late page", "submit", "edit", "context menu"])
def test_switch_closes_shipment_review(page, demo, ready_shipment, collection_labs, change):
    main, west, _ = collection_labs
    _register_browser(page, demo.password, "Main tablet")
    device = page.context.new_page()
    device.goto(reverse("field:device"))
    url = reverse("field:review-shipment", args=[ready_shipment.pk])
    submit = page.get_by_role("button", name="Submit to laboratory")
    edit = page.get_by_role("link", name="Edit shipment")
    requests = []
    if change == "late page":
        open_after_switch(page, url, device, west)
    else:
        page.goto(url)
        expect(submit).to_be_enabled()
        action = edit if change in {"edit", "context menu"} else submit
        action.focus()
        edit_url = edit.get_attribute("href")
        page.on("request", lambda request: requests.append(request.url))
        if change != "switch":
            delay_identity_change(page)
        switch_lab(device, west)
        if change == "context menu":
            assert not link_menu_allowed(edit)
        elif change != "switch":
            action.press("Enter")
        assert not any(request.endswith((url, edit_url)) for request in requests)

    notice = page.get_by_role("alert").filter(has_text="switch back")
    expect(notice).to_be_visible()
    if change != "late page":
        expect(notice).to_be_focused()
    expect(submit).to_be_disabled()
    expect(edit).to_be_hidden()
    expect(page.get_by_role("main")).not_to_contain_text(ready_shipment.number, use_inner_text=True)
    expect(page.get_by_role("region", name="Samples")).to_be_hidden()
    with lab_scope(ready_shipment.created_by, main.pk):
        assert not ready_shipment.snapshots.exists()

    switch_lab(device, main)
    expect(submit).to_be_disabled()
    page.reload()
    submit.press("Enter")
    expect(page.get_by_text("Shipment submitted for laboratory review.")).to_be_visible()
    with lab_scope(ready_shipment.created_by, main.pk):
        assert ready_shipment.snapshots.count() == 1


@pytest.mark.django_db(transaction=True)
def test_switch_clears_shipment_error(page, demo, ready_shipment, collection_labs):
    main, west, _ = collection_labs
    _register_browser(page, demo.password, "Main tablet")
    page.goto(reverse("field:review-shipment", args=[ready_shipment.pk]))
    # A test becomes unavailable after the review page loads.
    with lab_scope(ready_shipment.created_by, main.pk):
        sample = ready_shipment.samples.first()
        test = sample.tests.first()
        test.is_active = False
        test.save(update_fields=["is_active"])
    page.get_by_role("button", name="Submit to laboratory").click()
    expect(page.locator(".vr-messages")).to_contain_text(sample.client_sample_id)
    device = page.context.new_page()
    device.goto(reverse("field:device"))
    switch_lab(device, west)
    expect(page.get_by_role("alert").filter(has_text="switch back")).to_be_visible()
    expect(page.get_by_role("main")).not_to_contain_text(sample.client_sample_id)


@pytest.fixture
def dispatch_tabs(page, demo, accepted_shipment, collection_labs):
    main, west, _ = collection_labs
    with lab_scope(accepted_shipment.created_by, main.pk):
        snapshot = accepted_shipment.snapshots.get()
    _register_browser(page, demo.password, "Main tablet")
    device = page.context.new_page()
    device.goto(reverse("field:device"))
    return device, main, west, snapshot


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "action", ["Prepare transfer for offline use", "Save transfer on device", "View saved transfer"]
)
def test_prepare_transfer_rechecks_lab_before_acting(
    page, demo, accepted_shipment, dispatch_tabs, action
):
    device, main, west, snapshot = dispatch_tabs
    other = seed_second_sampler(demo.password)
    if action == "Prepare transfer for offline use":
        page.goto(reverse("field:prepare-transfer", args=[accepted_shipment.pk, snapshot.number]))
    else:
        prepare(page, accepted_shipment)
        code = snapshot.data["samples"][0]["containers"][0]["bottle_codes"][0]
        pick(field(page, "Your part in the transfer"), "sender")
        pick(field(page, "Other sampler"), str(other.pk))
        pick(field(page, "Bottles transferred"), [code])
        field(page, "Bottle condition").fill("Caps closed")
        if action == "View saved transfer":
            page.get_by_role("button", name="Save transfer on device").click()
            expect(page.locator("[data-transfer-saved]")).to_be_visible()

    target = page.get_by_text(action, exact=True)
    expect(target).to_be_enabled()
    delay_identity_change(page)
    switch_lab(device, west)
    target.press("Enter")
    status = page.locator("#transfer-status")
    expect(status).to_contain_text("switch back")
    expect(status).to_be_focused()
    expect(page.locator("[data-field-transfer]")).to_have_count(0)
    expect(page.get_by_role("button", name="Prepare transfer for offline use")).to_be_disabled()
    switch_lab(device, main)
    saved = device.locator("[data-transfer-recovery]")
    if action == "View saved transfer":
        saved.get_by_text(action, exact=True).click()
        expect(saved).to_contain_text("Caps closed")
    else:
        expect(saved).to_contain_text("No transfers are saved")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("action", ["open", "context menu"])
def test_prepared_transfer_field_work_link_stays_in_its_lab(
    page, demo, accepted_shipment, dispatch_tabs, action
):
    device, main, west, _ = dispatch_tabs
    seed_second_sampler(demo.password)
    prepare(page, accepted_shipment)
    link = page.locator("[data-open-transfer]")
    link.focus()
    assert link_menu_allowed(link)
    delay_identity_change(page)
    switch_lab(device, west)
    if action == "context menu":
        assert not link_menu_allowed(link)
    else:
        link.press("Enter")

    status = page.locator("#transfer-status")
    expect(status).to_contain_text("switch back")
    expect(status).to_be_focused()
    expect(link).to_be_hidden()
    expect(page.locator("[data-field-transfer]")).to_have_count(0)
    switch_lab(device, main)
    prepare(page, accepted_shipment)
    link.click()
    expect(page.locator("[data-transfer-recovery]")).to_be_visible()


@pytest.mark.django_db(transaction=True)
def test_reopened_transfer_rechecks_lab_before_showing_saved_details(
    page, demo, accepted_shipment, dispatch_tabs
):
    device, main, west, snapshot = dispatch_tabs
    other = seed_second_sampler(demo.password)
    code = snapshot.data["samples"][0]["containers"][0]["bottle_codes"][0]
    prepare(page, accepted_shipment)
    offline = capture_transfer(page, "sender", other, [code], "Caps closed")
    details = offline.get_by_text("View saved transfer", exact=True)
    details.click()  # Close the details opened by capture_transfer.
    delay_identity_change(offline)
    offline.context.set_offline(False)
    switch_lab(device, west)
    details.press("Enter")
    expect(offline.locator("[data-field-transfer]")).to_have_count(0)
    status = offline.locator("[data-field-offline-status]")
    expect(status).to_contain_text("switch back")
    expect(status).to_be_focused()
    offline.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(status).to_contain_text("switch back")
    switch_lab(device, main)
    offline.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(offline.locator("[data-field-offline-transfer]")).to_be_visible()
    saved = device.locator("[data-transfer-recovery]")
    saved.get_by_text("View saved transfer", exact=True).click()
    expect(saved).to_contain_text("Caps closed")


@pytest.mark.django_db(transaction=True)
def test_late_carrier_dispatch_cannot_adopt_the_new_lab(page, dispatch_tabs):
    device, _, west, snapshot = dispatch_tabs
    url = reverse("field:carrier-dispatch", args=[snapshot.submission_id, snapshot.number])
    open_after_switch(page, url, device, west)
    expect(page.locator("[data-field-handover] form")).to_be_hidden()
    expect(page.locator("[data-field-handover-status]")).to_contain_text("switch back")


def hold_camera_frame(page, scan):
    page.evaluate("""() => {
        BarcodeDetector.prototype.detect = () => new Promise(resolve => {
            bottleCamera.finish = resolve;
        });
    }""")
    scan.click()
    page.wait_for_function("() => Boolean(bottleCamera.finish)")


def scan_across_switch(page, scan, device, west, scanning, code):
    expect(scan).to_be_enabled()
    delay_identity_change(page)
    if scanning:
        # Hold a valid frame until the other tab has switched laboratories.
        hold_camera_frame(page, scan)
    switch_lab(device, west)
    if scanning:
        page.evaluate("rawValue => bottleCamera.finish([{format: 'code_128', rawValue}])", code)
    else:
        scan.click()


def offline_label_scan(page, demo, test):
    page.context.add_init_script(CAMERA_BROWSER)
    offline = save_offline(page, demo, test)
    editor = offline.locator("[data-field-labels]")
    editor.get_by_role("checkbox", name="Use preprinted field labels").check()
    bottle = field(editor, "Bottle 1 field code").element_handle()
    scan = editor.get_by_role("button", name="Scan with camera for bottle 1", exact=True)
    return offline, scan, bottle


@pytest.mark.django_db(transaction=True)
def test_expired_label_scan_keeps_unsaved_observations_for_copying(page, demo, settings):
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 1
    offline, scan, bottle = offline_label_scan(page, demo, water_test())
    location = field(offline.locator("[data-field-offline-form]"), "Collection location")
    location.fill("Unsaved creek observation")
    delay_identity_change(offline)
    hold_camera_frame(offline, scan)
    offline.evaluate(
        """cookie => {
            const expired = Date.now() + 86_401_000;
            Date.now = () => expired;
            document.cookie = cookie + '=; Max-Age=0; Path=/field/';
            bottleCamera.finish([{format: 'code_128', rawValue: 'FLD-000001-001'}]);
        }""",
        GRANT_COOKIE,
    )
    expect(location).to_have_value("Unsaved creek observation")
    expect(location).not_to_be_editable()
    expect(location).to_be_visible()
    expect(scan).to_be_disabled()
    assert not bottle.evaluate("field => field.value")
    assert offline.evaluate("bottleCamera.tracks.every(track => track.readyState === 'ended')")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("scanning", [False, True])
def test_new_collection_label_scan_stops_on_lab_switch(page, demo, collection_labs, scanning):
    main, west, test = collection_labs
    offline, scan, bottle = offline_label_scan(page, demo, test)
    offline.context.set_offline(False)
    device = offline.context.new_page()
    device.goto(reverse("field:device"))
    saved = stored_collections(offline)
    scan_across_switch(offline, scan, device, west, scanning, "FLD-000001-001")
    status = offline.locator("[data-field-offline-status]")
    expect(status).to_contain_text("switch back")
    expect(status).to_be_focused()
    expect(offline.locator("[data-field-labels]")).to_have_count(0)
    assert not bottle.evaluate("field => field.value")
    assert offline.evaluate("bottleCamera.requests.length") == int(scanning)
    assert offline.evaluate("bottleCamera.tracks.every(track => track.readyState === 'ended')")
    switch_lab(device, main)
    assert stored_collections(device) == saved
    expect(saved_panel(device)).to_contain_text(SAMPLE_ID)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("scanning", [False, True])
def test_carrier_scan_stops_on_lab_switch(page, accepted_shipment, dispatch_tabs, scanning):
    device, main, west, snapshot = dispatch_tabs
    page.add_init_script(CAMERA_BROWSER)
    dialog = open_connected_dispatch(page, accepted_shipment)
    bottles = dialog.locator("[name=bottle_codes]").element_handle()
    code = snapshot.data["samples"][0]["containers"][0]["bottle_codes"][0]
    scan_across_switch(page, camera_button(dialog), device, west, scanning, code)
    status = dialog.locator("[data-field-handover-status]")
    expect(status).to_contain_text("switch back")
    expect(status).to_be_focused()
    expect(dialog.locator("form")).to_be_hidden()
    assert not bottles.evaluate("field => field.value")
    assert page.evaluate("bottleCamera.requests.length") == int(scanning)
    assert page.evaluate("bottleCamera.tracks.every(track => track.readyState === 'ended')")
    switch_lab(device, main)
    expect(saved_handovers(device)).to_contain_text("No carrier handovers are saved")


@pytest.mark.django_db(transaction=True)
def test_reopened_dispatch_closes_before_scanning_in_another_lab(
    page, accepted_shipment, dispatch_tabs
):
    device, main, west, _ = dispatch_tabs
    page.context.add_init_script(CAMERA_BROWSER)
    prepare_dispatch(page, open_connected_dispatch(page, accepted_shipment))
    offline = launch_field_offline(page)
    with lab_scope(accepted_shipment.created_by, main.pk):
        form = open_prepared_dispatch(offline, accepted_shipment)
    delay_identity_change(offline)
    offline.context.set_offline(False)
    review = offline.get_by_role("link", name="Review current dispatch online")
    expect(review).to_be_visible()
    switch_lab(device, west)
    camera_button(form).click()
    status = offline.locator("[data-field-offline-status]")
    expect(status).to_contain_text("switch back")
    expect(status).to_be_focused()
    expect(review).to_be_hidden()
    assert not offline.evaluate("bottleCamera.requests.length")
    switch_lab(device, main)
    offline.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(offline.locator("[data-field-offline-dispatch]")).to_be_visible()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("action", [ACTION, SAVE, HANDOVER_PRINT])
def test_carrier_dispatch_rechecks_lab_before_acting(
    page, accepted_shipment, dispatch_tabs, action
):
    device, main, west, snapshot = dispatch_tabs
    code = snapshot.data["samples"][0]["containers"][0]["bottle_codes"][0]
    dialog = open_connected_dispatch(page, accepted_shipment)
    fill_handover(dialog, [code])
    button = dialog.get_by_role("button", name=action, exact=True)
    if action == HANDOVER_PRINT:
        dialog.get_by_role("button", name=SAVE, exact=True).click()
        expect(button).to_be_enabled()
        saved = stored_handover(page)
    page.evaluate("() => { window.print = () => { window.printInvoked = true; }; }")
    delay_identity_change(page)
    switch_lab(device, west)
    posts = []
    page.on("request", lambda req: posts.append(req.url) if req.method == "POST" else None)
    button.click()
    status = dialog.locator("[data-field-handover-status]")
    expect(status).to_contain_text("switch back")
    expect(status).to_be_focused()
    expect(dialog.locator("form")).to_be_hidden()
    expect(button).to_be_hidden()
    assert not posts
    assert not page.evaluate("Boolean(window.printInvoked)")
    switch_lab(device, main)
    if action == HANDOVER_PRINT:
        assert stored_handover(page) == saved
        expect(saved_handovers(device)).to_contain_text(accepted_shipment.number)
    else:
        expect(saved_handovers(device)).to_contain_text("No carrier handovers are saved")


def check_reopened_handover_switch(button, device, west, review_name, check_url, during_check):
    page = button.page
    page.evaluate("() => { window.print = () => { window.printInvoked = true; }; }")
    delay_identity_change(page)
    page.context.set_offline(False)
    review = page.get_by_role("link", name=review_name)
    expect(review).to_be_visible()
    expect(button).to_be_enabled()

    def deny_after_switch(route):
        switch_lab(device, west)
        route.fulfill(status=403)

    if during_check:
        page.route(check_url, deny_after_switch, times=1)
    else:
        switch_lab(device, west)
    button.press("Enter")
    status = page.locator("[data-field-offline-status]")
    expect(status).to_contain_text("switch back")
    expect(status).to_be_focused()
    expect(button).to_be_hidden()
    expect(review).to_be_hidden()
    assert not page.evaluate("Boolean(window.printInvoked)")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("action", "during_check"), [(SAVE, False), (HANDOVER_PRINT, False), (HANDOVER_PRINT, True)]
)
def test_reopened_dispatch_closes_on_lab_switch_when_saving_or_printing(
    page, accepted_shipment, dispatch_tabs, action, during_check
):
    device, main, west, snapshot = dispatch_tabs
    code = snapshot.data["samples"][0]["containers"][0]["bottle_codes"][0]
    prepare_dispatch(page, open_connected_dispatch(page, accepted_shipment))
    page = launch_field_offline(page)
    with lab_scope(accepted_shipment.created_by, main.pk):
        form = open_prepared_dispatch(page, accepted_shipment)
    fill_handover(form, [code])
    button = form.get_by_role("button", name=action, exact=True)
    if action == HANDOVER_PRINT:
        form.get_by_role("button", name=SAVE, exact=True).click()
        expect(button).to_be_enabled()
        saved = stored_handover(page)
    check_reopened_handover_switch(
        button,
        device,
        west,
        "Review current dispatch online",
        "**/dispatch/?delivery_id=*",
        during_check,
    )
    expect(form).not_to_contain_text(accepted_shipment.number)
    switch_lab(device, main)
    if action == HANDOVER_PRINT:
        assert stored_handover(page) == saved
        expect(saved_handovers(device)).to_contain_text(accepted_shipment.number)
    else:
        expect(saved_handovers(device)).to_contain_text("No carrier handovers are saved")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("action", "during_check"),
    [(DIRECT_SAVE, False), (HANDOVER_PRINT, False), (HANDOVER_PRINT, True)],
)
def test_reopened_direct_handover_closes_on_lab_switch(
    page, accepted_shipment, dispatch_tabs, action, during_check
):
    device, main, west, snapshot = dispatch_tabs
    sample = snapshot.data["samples"][0]
    prepare_handover(open_connected_handover(page, accepted_shipment, snapshot, sample))
    page = launch_field_offline(page)
    form = open_prepared_handover(page, accepted_shipment, snapshot, sample)
    field(form, "Bottle condition").fill("Caps intact")
    button = form.get_by_role("button", name=action, exact=True)
    if action == HANDOVER_PRINT:
        form.get_by_role("button", name=DIRECT_SAVE, exact=True).click()
        expect(button).to_be_enabled()
        saved = page.evaluate(READ_SAVED_HANDOVER)
    check_reopened_handover_switch(
        button,
        device,
        west,
        "Review current handover online",
        "**/handover/?delivery_id=*",
        during_check,
    )
    expect(form).not_to_contain_text(sample["client_sample_id"])
    expect(form).not_to_contain_text(accepted_shipment.number)
    switch_lab(device, main)
    panel = device.get_by_role("region", name="Saved direct handovers")
    if action == HANDOVER_PRINT:
        assert page.evaluate(READ_SAVED_HANDOVER) == saved
        expect(panel).to_contain_text(sample["client_sample_id"])
    else:
        expect(panel).to_contain_text("No direct handovers are saved")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("action", [PREPARE, DIRECT_SAVE, HANDOVER_PRINT])
def test_direct_handover_rechecks_lab_before_acting(page, accepted_shipment, dispatch_tabs, action):
    device, main, west, snapshot = dispatch_tabs
    sample = snapshot.data["samples"][0]
    dialog = open_connected_handover(page, accepted_shipment, snapshot, sample)
    field(dialog, "Bottle condition").fill("Caps intact")
    button = dialog.get_by_role("button", name=action, exact=True)
    if action == HANDOVER_PRINT:
        dialog.get_by_role("button", name=DIRECT_SAVE, exact=True).click()
    expect(button).to_be_enabled()
    page.evaluate("() => { window.print = () => { window.printInvoked = true; }; }")
    delay_identity_change(page)
    switch_lab(device, west)
    button.click()
    expect(dialog.locator("form")).to_be_hidden()
    expect(dialog.locator("[data-direct-handover-status]")).to_contain_text("switch back")
    assert not page.evaluate("Boolean(window.printInvoked)")
    switch_lab(device, main)
    saved = device.get_by_role("region", name="Saved direct handovers")
    if action == HANDOVER_PRINT:
        expect(saved).to_contain_text(sample["client_sample_id"])
    else:
        expect(saved).to_contain_text("No direct handovers are saved")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "action", ["View saved handover", "Send handover", HANDOVER_PRINT, "Discard"]
)
def test_saved_handover_rechecks_lab_before_acting(page, accepted_shipment, dispatch_tabs, action):
    device, main, west, snapshot = dispatch_tabs
    code = snapshot.data["samples"][0]["containers"][0]["bottle_codes"][0]
    dialog = open_connected_dispatch(page, accepted_shipment)
    fill_handover(dialog, [code])
    dialog.get_by_role("button", name=SAVE, exact=True).click()
    expect(dialog).to_contain_text("Handover saved on this device.")
    page.goto(reverse("field:device"))
    panel = saved_handovers(page)
    expect(panel).to_contain_text(accepted_shipment.number)
    saved = stored_handover(page)
    if action == "Discard":
        panel.get_by_role("button", name="Discard saved handover").click()
    page.evaluate("() => { window.print = () => { window.printInvoked = true; }; }")
    delay_identity_change(page)
    switch_lab(device, west)
    posts = []
    page.on("request", lambda req: posts.append(req.url) if req.method == "POST" else None)
    panel.get_by_text(action, exact=True).press("Enter")
    status = panel.get_by_role("status")
    expect(status).to_contain_text("switch back")
    expect(status).to_be_focused()
    expect(panel).not_to_contain_text(accepted_shipment.number)
    assert not posts
    assert not page.evaluate("Boolean(window.printInvoked)")
    assert stored_handover(page) == saved
    switch_lab(device, main)
    expect(saved_handovers(device)).to_contain_text(accepted_shipment.number)


@pytest.mark.django_db(transaction=True)
def test_switch_during_saved_direct_handover_print_check(page, accepted_shipment, dispatch_tabs):
    device, main, west, snapshot = dispatch_tabs
    sample = snapshot.data["samples"][0]
    dialog = open_connected_handover(page, accepted_shipment, snapshot, sample)
    field(dialog, "Bottle condition").fill("Caps intact")
    dialog.get_by_role("button", name=DIRECT_SAVE, exact=True).click()
    expect(dialog).to_contain_text("Handover saved on this device.")
    page.goto(reverse("field:device"))
    panel = page.get_by_role("region", name="Saved direct handovers")
    expect(panel).to_contain_text(sample["client_sample_id"])
    delay_identity_change(page)
    page.evaluate("() => { window.print = () => { window.printInvoked = true; }; }")

    def switch_before_reply(route):
        response = route.fetch()
        assert response.status == 204
        switch_lab(device, west)
        route.fulfill(response=response)

    page.route("**/handover/?delivery_id=*", switch_before_reply, times=1)
    panel.get_by_role("button", name=HANDOVER_PRINT).click()
    expect(panel.get_by_role("status")).to_contain_text("switch back")
    expect(panel).not_to_contain_text(sample["client_sample_id"])
    assert not page.evaluate("Boolean(window.printInvoked)")
    switch_lab(device, main)
    expect(device.get_by_role("region", name="Saved direct handovers")).to_contain_text(
        sample["client_sample_id"]
    )


@pytest.mark.django_db(transaction=True)
def test_late_planned_collection_form_cannot_adopt_the_new_lab(
    page, demo, planned_samples, collection_labs
):
    _, west, _ = collection_labs
    sample = planned_samples[0]
    open_planned_samples(page, demo)
    device = page.context.new_page()
    device.goto(reverse("field:device"))
    url = reverse("field:collect-sample", args=[sample.submission_id, sample.pk])

    open_after_switch(page, url, device, west)
    expect(page.locator("[data-field-collection-status]")).to_contain_text("switch back")
    expect(page.locator("[data-field-collection] form")).to_be_hidden()
    expect(page.get_by_role("region", name="Collection plan")).to_be_hidden()


@pytest.mark.django_db(transaction=True)
def test_print_rechecks_the_lab_after_reading_a_saved_new_collection(saved_new_collection):
    device, _, west = saved_new_collection
    other = device.context.new_page()
    other.goto(reverse("field:device"))
    panel = saved_panel(device)
    delay_identity_change(device)
    device.evaluate("() => { window.print = () => { window.printInvoked = true; }; }")
    intercept_saved_read(device, abort=False)
    panel.get_by_role("button", name="Print saved copy").click()
    expect(device.locator("body")).to_have_attribute("data-read-held", "yes")
    switch_lab(other, west)
    device.evaluate("() => window.finishReadingCollection()")
    expect(panel.get_by_role("status")).to_contain_text("switch back")
    assert not device.evaluate("Boolean(window.printInvoked)")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("action", ["save", "pending save", "discard", "confirm", "print"])
def test_reopened_new_collection_closes_on_lab_switch(page, demo, collection_labs, action):
    main, west, test = collection_labs
    offline = launch_field_offline(save_offline(page, demo, test))
    saved_button(offline).click()
    form = offline.locator("[data-field-new-collection]")
    expect(field(form, "Your sample ID")).to_have_value(SAMPLE_ID)
    offline.context.set_offline(False)
    device = offline.context.new_page()
    device.goto(reverse("field:device"))
    saved = stored_collections(device)
    delay_identity_change(offline)
    discard = form.get_by_role("button", name="Discard saved collection")
    if action == "save":
        # A lab change must take precedence over local validation.
        field(form, "Collection location").clear()
    elif action == "pending save":
        # Delay a failed prepared-project check until the lab has changed.
        field(form, "Collection location").fill("Upstream of the footbridge")
        offline.evaluate("""() => {
            const get = IDBObjectStore.prototype.get;
            IDBObjectStore.prototype.get = function (...args) {
                const request = get.apply(this, args);
                if (this.name === "prepared") {
                    IDBObjectStore.prototype.get = get;
                    const finish = this.transaction.onabort;
                    this.transaction.onabort = () => {
                        window.finishReadingCollection = finish;
                        document.body.dataset.readHeld = "yes";
                    };
                    this.transaction.abort();
                }
                return request;
            };
        }""")
        save(form)
    elif action == "confirm":
        discard.click()
    elif action == "print":
        offline.evaluate("() => { window.print = () => { window.printInvoked = true; }; }")
        intercept_saved_read(offline, abort=False)
        form.get_by_role("button", name="Print saved copy").click()
    if action in ("pending save", "print"):
        expect(offline.locator("body")).to_have_attribute("data-read-held", "yes")

    switch_lab(device, west)
    if action == "save":
        save(form)
    elif action == "discard":
        discard.click()
    elif action == "confirm":
        form.get_by_role("button", name="Discard", exact=True).click()
    else:
        offline.evaluate("() => window.finishReadingCollection()")

    status = offline.locator("[data-field-offline-status]")
    expect(status).to_contain_text("switch back")
    expect(status).to_be_focused()
    expect(form).to_have_count(0)
    assert not offline.evaluate("Boolean(window.printInvoked)")
    switch_lab(device, main)
    assert stored_collections(device) == saved
    expect(send_button(saved_panel(device))).to_be_enabled()


@pytest.fixture
def new_collection_form(page, demo, collection_labs):
    main, west, test = collection_labs
    row = prepare_project(page, demo)
    row.get_by_role("link", name=PROJECT, exact=True).click()
    form = page.locator("[data-field-new-collection]")
    fill_grab(form, test)
    save(form)
    expect(form.get_by_role("button", name="Discard saved collection")).to_be_visible()
    device = page.context.new_page()
    device.goto(reverse("field:device"))
    return form, device, main, west


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("delayed", [False, True])
def test_switch_before_confirming_discard_keeps_new_collection(new_collection_form, delayed):
    form, device, main, west = new_collection_form
    saved = stored_collections(device)
    field(form, "Collection location").fill("Unsaved field location")
    form.get_by_role("button", name="Discard saved collection").click()
    discard = form.get_by_role("button", name="Discard", exact=True)
    expect(discard).to_be_visible()
    if delayed:
        delay_identity_change(form.page)
    switch_lab(device, west)
    if delayed:
        discard.click()
    expect(form.locator("[data-field-new-collection-status]")).to_contain_text("switch back")
    expect(discard).to_be_hidden()
    expect(form.get_by_role("button", name="Discard saved collection")).to_be_disabled()
    expect(form.get_by_role("button", name="Save on this device")).to_be_disabled()
    expect(form.get_by_role("button", name="Print saved copy")).to_be_disabled()
    expect(field(form, "Collection location")).to_have_value("Unsaved field location")
    assert stored_collections(device) == saved
    switch_lab(device, main)
    expect(send_button(saved_panel(device))).to_be_enabled()


@pytest.mark.django_db(transaction=True)
def test_new_collection_form_rechecks_lab_before_printing(new_collection_form):
    form, device, _, west = new_collection_form
    page = form.page
    delay_identity_change(page)
    page.evaluate("() => { window.print = () => { window.printInvoked = true; }; }")
    intercept_saved_read(page, abort=False)
    form.get_by_role("button", name="Print saved copy").click()
    expect(page.locator("body")).to_have_attribute("data-read-held", "yes")
    switch_lab(device, west)
    page.evaluate("() => window.finishReadingCollection()")
    expect(form.locator("[data-field-new-collection-status]")).to_contain_text("switch back")
    assert not page.evaluate("Boolean(window.printInvoked)")


@pytest.mark.django_db(transaction=True)
def test_new_save_can_print_after_discard_during_a_print_read(new_collection_form):
    form, *_ = new_collection_form
    page = form.page
    page.evaluate("() => { window.print = () => { window.printInvoked = true; }; }")
    intercept_saved_read(page, abort=False)
    print_copy = form.get_by_role("button", name="Print saved copy")
    print_copy.click()
    expect(page.locator("body")).to_have_attribute("data-read-held", "yes")
    form.get_by_role("button", name="Discard saved collection").click()
    form.get_by_role("button", name="Discard", exact=True).click()
    expect(print_copy).to_be_hidden()
    page.evaluate("() => window.finishReadingCollection()")
    save(form)
    expect(print_copy).to_be_enabled()
    assert not page.evaluate("Boolean(window.printInvoked)")
    print_copy.click()
    expect(page.locator("[data-field-print-sheet]")).to_contain_text(SAMPLE_ID)
    assert page.evaluate("Boolean(window.printInvoked)")
