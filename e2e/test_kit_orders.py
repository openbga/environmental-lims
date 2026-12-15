"""Check the optional order in the dialog and finish a pending link from the packed kit."""

import re

import pytest
from django.urls import reverse
from helpers import field, pick
from playwright.sync_api import Page, expect
from test_kit_custody import packed_kit

from core import lab_ops
from receipt.kit_models import Kit

pytestmark = pytest.mark.django_db(transaction=True)


def test_order_preview_confirmation_and_retry(page: Page, sign_in_as, settings, monkeypatch):
    template = packed_kit(pack_in_browser=True)
    client = template.project.client
    client.account_number = "SYN-CO"
    client.save()
    settings.LAB_OPS_URL = "https://orders.example.invalid"
    settings.PUBLIC_BASE_URL = "https://laboratory.example.invalid"
    settings.LAB_OPS_SUPPLY_TOKEN = "synthetic-supply"
    sent = []

    def read(token, account, number):
        assert account == "SYN-CO" and number == "REQ-000123"
        return {"status": "waiting_client", "fields": {"tracking": "001298"}}

    def link(token, reference, key):
        sent.append((reference, key))
        if len(sent) == 1:
            raise lab_ops.Unavailable

    monkeypatch.setattr(lab_ops, "read_order", read)
    monkeypatch.setattr(lab_ops, "link", link)
    sign_in_as("custodian")
    page.goto(reverse("receipt:kit-create"))
    dialog = page.locator("#vr-form-dialog")
    pick(field(dialog, "Kit template"), label=f"{client.name} / {template}")
    field(dialog, "Order number").fill("REQ-000123")
    dialog.get_by_role("button", name="Check supply order").click()
    expect(dialog.get_by_text("Waiting for client", exact=True)).to_be_visible()
    expect(dialog.get_by_text("001298", exact=True)).to_be_visible()
    assert not Kit.objects.exists() and not sent
    dialog.get_by_role("button", name="Confirm and pack").click()
    expect(page.get_by_role("heading", level=1, name=re.compile(r"^KIT-"))).to_be_visible()
    order = page.get_by_role("region", name="Lab Ops supply order")
    expect(order).to_contain_text("Kit link pending")
    expect(page.get_by_role("link", name="Print labels")).to_be_visible()
    order.get_by_role("button", name="Retry kit link").click()
    expect(order).to_contain_text("Lab Ops confirmed the kit link")
    assert len(sent) == 2 and sent[0] == sent[1]
    assert sent[0][0]["identifier"] == Kit.objects.get().number
