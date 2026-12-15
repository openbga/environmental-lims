"""Match from a registered browser, recover the link in intake, and confirm receipt defaults."""

import pytest
from django.urls import reverse
from helpers import field, sign_in
from playwright.sync_api import expect
from test_direct_intake_handover import show_help
from test_field_dispatch import _register_browser
from test_field_dispatch import accepted_shipment as accepted_shipment

from core import lab_ops

pytestmark = pytest.mark.django_db(transaction=True)


def test_match_pickup_and_retry_at_intake(
    page, new_context, demo, accepted_shipment, settings, monkeypatch
):
    shipment = accepted_shipment
    shipment.client.account_number = "SYN-CO"
    shipment.client.save()
    settings.LAB_OPS_URL = "https://orders.example.invalid"
    settings.PUBLIC_BASE_URL = "https://laboratory.example.invalid"
    settings.LAB_OPS_PICKUP_TOKEN = "synthetic-pickup"
    settings.LAB_OPS_PICKUP_FORM_PATH = "/portal/requests/collect/"
    sent = []
    data = {
        "number": "REQ-427",
        "status": "open",
        "site": {"name": "Test Creek"},
        "fields": {
            "container-count": "4",
            "ready-at": "2026-12-15 08:00",
            "courier": "Synthetic courier D",
        },
    }

    def read(token, account, number):
        assert token == "synthetic-pickup" and account == "SYN-CO" and number == "REQ-427"
        return data

    def send(token, reference, key):
        sent.append((reference, key))
        if len(sent) == 1:
            raise lab_ops.Unavailable

    monkeypatch.setattr(lab_ops, "open_orders", lambda token, account, cursor: ([data], None))
    monkeypatch.setattr(lab_ops, "read_order", read)
    monkeypatch.setattr(lab_ops, "link", send)
    page.set_viewport_size({"width": 390, "height": 844})
    _register_browser(page, demo.password, "Pickup phone")
    page.goto(reverse("client_commercial:submission-detail", args=[shipment.pk]))
    page.get_by_role("link", name="Shipment pickup", exact=True).click()
    dialog = page.get_by_role("dialog", name="Shipment pickup")
    show_help(page, dialog.get_by_role("button", name="Help"), "Show open pickups")
    dialog.get_by_role("button", name="Show open pickups").click()
    expect(dialog).to_contain_text("2026-12-15 08:00")
    expect(dialog).not_to_contain_text("Synthetic courier D")
    assert not sent
    dialog.get_by_role("button", name="Confirm pickup REQ-427").click()
    panel = page.get_by_role("region", name="Pickup request", exact=True)
    expect(panel).to_contain_text("Custody link pending")
    expect(panel).not_to_contain_text("Synthetic courier D")
    staff = new_context().new_page()
    sign_in(staff, "demo_custodian", demo.password)
    staff.goto(reverse("commercial:submission-detail", args=[shipment.pk]))
    pickup = staff.get_by_role("region", name="Pickup request", exact=True)
    expect(pickup).to_contain_text("Synthetic courier D")
    pickup.get_by_role("link", name="Shipment pickup", exact=True).click()
    retry = staff.get_by_role("dialog", name="Shipment pickup")
    show_help(staff, retry.get_by_role("button", name="Help"), "Retry custody link")
    retry.get_by_role("button", name="Retry custody link").click()
    expect(retry).to_be_hidden()
    expect(pickup).to_contain_text("Custody link confirmed")
    assert len(sent) == 2 and sent[0] == sent[1]
    first = shipment.snapshots.get().data["samples"][0]["client_sample_id"]
    staff.get_by_role("link", name=f"Receive {first}", exact=True).click()
    receipt = staff.get_by_role("dialog", name="Receive sample", exact=True)
    expect(receipt).to_contain_text("REQ-427")
    expect(field(receipt, "Relinquished by")).to_have_value("Synthetic courier D")
