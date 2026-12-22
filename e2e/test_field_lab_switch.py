"""Prepared forms follow the selected laboratory throughout a single sign-in."""

import pytest
from django.db import connection
from django.urls import reverse
from helpers import field
from playwright.sync_api import expect
from test_field_dispatch import _register_browser
from test_field_dispatch import accepted_shipment as accepted_shipment
from test_offline_sampler_transfers import prepare
from test_prepared_direct_handover import (
    open_connected_handover,
    open_prepared_handover,
    prepare_handover,
)
from test_prepared_field_samples import launch_field_offline, open_field_connected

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
    back = launch_field_offline(device)
    transfer = back.locator("[data-field-offline-transfer]")
    expect(transfer).to_be_visible()
    transfer.click()
    expect(back.get_by_role("button", name="Save transfer on device")).to_be_enabled()
    open_prepared_handover(launch_field_offline(back), shipment, snapshot, sample)
