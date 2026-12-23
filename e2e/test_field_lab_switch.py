"""Prepared forms follow the selected laboratory throughout a single sign-in."""

import pytest
from django.db import connection
from django.urls import reverse
from helpers import field, sign_in, sign_out
from playwright.sync_api import expect
from test_field_collection import open_planned_samples
from test_field_dispatch import _register_browser
from test_field_dispatch import accepted_shipment as accepted_shipment
from test_field_new_collection import (
    SAMPLE_ID,
    intercept_saved_read,
    stored_collections,
    water_test,
)
from test_field_new_collection_send import SEND_URL, save_offline, saved_panel, send_button
from test_field_shipment_submission import shipment_entry
from test_offline_sampler_transfers import prepare
from test_prepared_direct_handover import (
    open_connected_handover,
    open_prepared_handover,
    prepare_handover,
)
from test_prepared_field_samples import (
    launch_field_offline,
    open_field_connected,
    open_reopened_sample,
    open_shipment,
    prepare_samples,
)
from test_prepared_field_samples import planned_samples as planned_samples

from commercial.field_collection_access import LOGIN_COOKIE
from core.lab_access import add_lab
from core.management.commands._demo_full import seed_second_sampler
from core.models import Lab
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
    switch_lab(device, west)
    guidance = "switch back in the other tab and open Field device while connected"
    expect(page.locator("[data-field-preparation-status]")).to_contain_text(guidance)
    expect(page.locator("[data-field-recovery-status]")).to_contain_text(guidance)
    if whole_shipment:
        expect(page.locator("[data-field-declaration-status]")).to_contain_text(guidance)
    expect(page.locator("[data-field-plan-ready]:visible")).to_have_count(0)
    page.close()

    back = return_from_empty_lab(device, main, shipment)
    if whole_shipment:
        expect(shipment_entry(back, shipment)).to_be_visible()
    open_reopened_sample(back, sample)


@pytest.fixture
def saved_new_collection(page, demo, owner, web_role, monkeypatch):
    main = Lab.objects.get(pk=1)
    test = water_test()
    west = add_lab(actor=owner, lab=Lab(name="West laboratory"))
    monkeypatch.setitem(connection.settings_dict["OPTIONS"], "assume_role", web_role)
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
    panel = device.get_by_role("region", name="Saved new collections")
    expect(panel.get_by_role("status")).to_contain_text("sign in again")
    expect(panel).not_to_contain_text(SAMPLE_ID)
    assert stored_collections(device) == saved
    sign_out(device, "^demo_client")
    sign_in(device, "demo_client", demo.password)
    device.goto(reverse("field:device"))
    expect(send_button(saved_panel(device))).to_be_enabled()


@pytest.mark.django_db(transaction=True)
def test_print_rechecks_the_lab_after_reading_a_saved_new_collection(saved_new_collection):
    device, _, west = saved_new_collection
    other = device.context.new_page()
    other.goto(reverse("field:device"))
    panel = saved_panel(device)
    # Simulate the interval before a polling browser reports the cookie change.
    device.evaluate("""() => {
        document.addEventListener("vr:field-identity-changed", event => {
            event.stopImmediatePropagation();
        }, true);
        window.print = () => { window.printInvoked = true; };
    }""")
    intercept_saved_read(device, abort=False)
    panel.get_by_role("button", name="Print saved copy").click()
    expect(device.locator("body")).to_have_attribute("data-read-held", "yes")
    switch_lab(other, west)
    device.evaluate("() => window.finishReadingCollection()")
    expect(panel.get_by_role("status")).to_contain_text("switch back")
    assert not device.evaluate("Boolean(window.printInvoked)")
