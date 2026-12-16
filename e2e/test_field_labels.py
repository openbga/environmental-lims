"""A custodian prints a sheet before any sample exists."""

import pytest
from django.urls import reverse
from helpers import field, pdf_pages, pdf_text, pick
from playwright.sync_api import Page, expect

from commercial.models import FieldLabelSheet
from receipt.models import Project

pytestmark = pytest.mark.django_db(transaction=True)


def print_field_sheet(page: Page, client, quantity, path):
    page.goto(reverse("commercial:submission-list"))
    page.get_by_role("link", name="Field label sheets").click()
    page.get_by_role("link", name="Issue field labels").click()
    dialog = page.get_by_role("dialog", name="Issue field labels")
    expect(dialog).to_be_visible()
    pick(field(dialog, "Client"), label=client.name)
    field(dialog, "Number of labels").fill(str(quantity))
    dialog.get_by_role("button", name="Issue field labels").click()
    link = page.get_by_role("link", name="Print unused labels")
    expect(link).to_be_visible()
    response = page.context.request.get(link.get_attribute("href"))
    assert response.ok
    path.write_bytes(response.body())
    assert pdf_pages(path) == quantity
    pages = [text for text in pdf_text(path).split("\f") if text.strip()]
    codes = [text.strip().splitlines()[-1] for text in pages]
    sheet = FieldLabelSheet.objects.get(client=client)
    assert codes == [sheet.bottle_code(i) for i in range(1, quantity + 1)]
    for code in codes:
        expect(page.get_by_role("rowheader", name=code, exact=True)).to_be_visible()
    return codes


def test_print_single_use_labels_before_collection(page: Page, sign_in_as, tmp_path):
    sign_in_as("custodian")
    account = Project.objects.get(name="Test Creek Outfall 001").client
    print_field_sheet(page, account, 3, tmp_path / "bottles.pdf")
