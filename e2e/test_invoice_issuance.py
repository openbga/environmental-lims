"""Staff review, issue, download and void an invoice in the normal workflow."""

import re
from codecs import BOM_UTF8
from csv import DictReader
from datetime import date, timedelta
from decimal import Decimal
from io import StringIO

import pytest
from django.urls import reverse
from django.utils import timezone
from helpers import field, grid_search, pdf_text, pick, sign_in
from playwright.sync_api import Page, expect
from test_invoice_manual import manual_draft as manual_draft

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize(
    "width,theme,accept_due_date", [(1280, "light", True), (390, "dark", False)]
)
def test_choose_net_terms_due_date_at_issue(
    page: Page, manual_draft, monkeypatch, width, theme, accept_due_date
):
    from commercial import invoices

    demo, draft = manual_draft
    billing = {name: getattr(draft, name) for name in invoices.BILLING_FIELDS}
    billing["payment_terms"] = "net_30"
    draft = invoices.save_invoice_draft(
        actor=draft.created_by,
        draft_id=draft.pk,
        expected_revision=draft.revision,
        billing=billing,
        lines=list(draft.lines.values("id", "description", "quantity", "unit_price")),
        reason="Synthetic Net 30 agreement",
    )
    page.set_viewport_size({"width": width, "height": 900})
    sign_in(page, "demo_project_manager", demo.password)
    page.evaluate("theme => localStorage.setItem('vr-theme', theme)", theme)
    detail_url = reverse("commercial:invoice-detail", args=[draft.pk])
    page.goto(detail_url)
    reviewed_at = timezone.now()
    proposed = timezone.localdate(reviewed_at, timezone.get_default_timezone()) + timedelta(days=30)
    due_time = f'time[datetime="{proposed.isoformat()}"]'
    # Keep the browser's review and submission on the same lab calendar date.
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: reviewed_at)
        page.get_by_role("link", name="Review and issue", exact=True).press("Enter")
        dialog = page.locator("#vr-form-dialog")
        expect(page.locator("#vr-form-title")).to_have_text("Issue invoice")
        expect(dialog.get_by_text("Proposed due date", exact=True)).to_be_visible()
        expect(dialog.locator(due_time)).to_be_visible()
        choice = dialog.get_by_role("checkbox", name="Use proposed due date", exact=True)
        expect(choice).not_to_be_checked()
        draft.refresh_from_db()
        assert draft.due_date is None
        if accept_due_date:
            choice.press("Space")
            expect(choice).to_be_checked()

        dialog.get_by_role("button", name="Issue invoice", exact=True).press("Enter")
        expect(dialog).to_be_hidden()
        expect(page.get_by_text(re.compile(r"^Invoice .+ issued\.$"))).to_be_visible()
    assert page.url.endswith(detail_url)
    draft.refresh_from_db()
    invoice = draft.issued_invoice
    assert date.fromisoformat(invoice.snapshot["issued_date"]) + timedelta(days=30) == proposed
    assert draft.due_date == (proposed if accept_due_date else None)
    assert invoice.snapshot["due_date"] == (proposed.isoformat() if accept_due_date else None)
    expect(page.locator(due_time)).to_have_count(int(accept_due_date))
    with page.expect_download() as downloaded:
        page.get_by_role("link", name="Download invoice PDF", exact=True).press("Enter")
    pdf = downloaded.value.path()
    assert pdf.read_bytes() == bytes(invoice.pdf)
    assert re.findall(r"^Due (\d{4}-\d{2}-\d{2})$", pdf_text(pdf), re.MULTILINE) == (
        [proposed.isoformat()] if accept_due_date else []
    )

    page.goto(reverse("commercial:invoice-list"))
    grid_search(page, "Filter draft invoices").fill(invoice.number)
    pick(field(page, "Status"), label="Issued")
    field(page, "Due from").fill(proposed.isoformat())
    field(page, "Due through").fill(proposed.isoformat())
    page.get_by_role("button", name="Apply", exact=True).click()
    expect(page.get_by_role("link", name=invoice.number, exact=True)).to_have_count(
        int(accept_due_date)
    )
    assert not page.console_errors


@pytest.mark.parametrize("width,theme", [(1280, "light"), (390, "dark")])
def test_review_issue_download_void_and_find_invoice(
    page: Page, manual_draft, settings, width, theme
):
    from commercial import invoices

    demo, draft = manual_draft
    settings.REPORT_SYNTHETIC_DATA_NOTICE = True
    billing = {name: getattr(draft, name) for name in invoices.BILLING_FIELDS}
    billing["payment_terms"] = "net_30"
    draft = invoices.save_invoice_draft(
        actor=draft.created_by,
        draft_id=draft.pk,
        expected_revision=draft.revision,
        billing=billing,
        lines=list(draft.lines.values("id", "description", "quantity", "unit_price")),
        reason="Synthetic due date",
        due_date=date(2027, 1, 31),
    )
    draft = invoices.add_invoice_draft_line(
        actor=draft.created_by,
        draft_id=draft.pk,
        expected_revision=draft.revision,
        kind="tax",
        description="Synthetic internal assessment source",
        quantity=1,
        unit_price=Decimal("0.13"),
        reason="Synthetic assessed amount",
    )
    total = f"${draft.total:,.2f}"
    page.set_viewport_size({"width": width, "height": 900})
    sign_in(page, "demo_project_manager", demo.password)
    page.evaluate("theme => localStorage.setItem('vr-theme', theme)", theme)
    detail_url = reverse("commercial:invoice-detail", args=[draft.pk])
    csv_url = reverse("commercial:invoice-accounting-csv", args=[draft.pk])
    csv_link = page.get_by_role("link", name="Download accounting CSV", exact=True)
    page.goto(detail_url)
    expect(csv_link).to_have_count(0)
    assert page.request.get(csv_url).status == 404
    page.get_by_role("link", name="Review and issue", exact=True).press("Enter")
    dialog = page.locator("#vr-form-dialog")
    expect(page.locator("#vr-form-title")).to_have_text("Issue invoice")
    expect(dialog.get_by_role("heading", name="Billing details", exact=True)).to_be_visible()
    expect(dialog.locator('time[datetime="2027-01-31"]')).to_be_visible()
    choice = dialog.get_by_role("checkbox", name="Use proposed due date", exact=True)
    expect(choice).to_have_count(0)
    expect(dialog.locator("table tfoot")).to_contain_text(total)
    expect(dialog.get_by_role("cell", name="Tax", exact=True)).to_be_visible()
    expect(dialog.get_by_text("Synthetic internal assessment source", exact=True)).to_have_count(0)
    # The action row is the dialog's last element: Cancel, then Issue invoice.
    actions = dialog.locator(".vr-form-actions").last
    expect(actions.get_by_role("link", name="Cancel", exact=True)).to_be_visible()
    expect(actions.get_by_role("button", name="Issue invoice", exact=True)).to_be_visible()
    dialog.get_by_role("button", name="Help", exact=True).click()
    help_panel = page.locator("#vr-documentation")
    expect(help_panel.get_by_role("heading", name="Issue invoice", exact=True)).to_be_visible()
    help_panel.get_by_role("button", name="Close documentation", exact=True).click()

    dialog.get_by_role("button", name="Issue invoice", exact=True).press("Enter")
    expect(dialog).to_be_hidden()
    expect(page.get_by_text(re.compile(r"^Invoice .+ issued\.$"))).to_be_visible()
    assert page.url.endswith(detail_url)
    draft.refresh_from_db()
    invoice = draft.issued_invoice
    expect(page.get_by_role("heading", name=invoice.number, exact=True)).to_be_visible()
    expect(page.get_by_text("Synthetic internal assessment source", exact=True)).to_be_visible()
    expect(page.get_by_role("link", name="Edit", exact=True)).to_have_count(0)
    with page.expect_download() as first:
        page.get_by_role("link", name="Download invoice PDF", exact=True).click()
    original = first.value
    assert original.suggested_filename == f"{invoice.number}.pdf"
    assert original.path().read_bytes() == bytes(invoice.pdf)

    expect(csv_link).to_have_attribute("href", csv_url)
    with page.expect_download() as accounting_csv:
        csv_link.press("Enter")
    accounting_csv = accounting_csv.value
    assert accounting_csv.suggested_filename == f"{invoice.number}-accounting.csv"
    contents = accounting_csv.path().read_bytes()
    assert contents.startswith(BOM_UTF8)
    rows = list(DictReader(StringIO(contents.decode("utf-8-sig"), newline="")))
    assert rows == [
        {
            "invoice_number": invoice.number,
            "line_position": str(line.position),
            "issue_date": invoice.snapshot["issued_date"],
            "due_date": "2027-01-31",
            "client_name": draft.client_name,
            "client_account_code": draft.account_code,
            "order_reference": draft.order_reference,
            "purchase_order": draft.po_number,
            "currency": "USD",
            "line_type": "Tax" if line.kind == "tax" else "Test",
            "description": "Tax" if line.kind == "tax" else line.description,
            "quantity": str(line.quantity),
            "unit_price": f"{line.unit_price:.2f}",
            "line_amount": f"{line.amount:.2f}",
            "synthetic_data": "true",
        }
        for line in draft.lines.all()
    ]

    page.get_by_role("link", name="Void invoice", exact=True).press("Enter")
    dialog = page.locator("#vr-form-dialog")
    expect(page.locator("#vr-form-title")).to_have_text("Void invoice")
    dialog.get_by_role("button", name="Help", exact=True).click()
    expect(help_panel.get_by_role("heading", name="Void invoice", exact=True)).to_be_visible()
    help_panel.get_by_role("button", name="Close documentation", exact=True).click()
    dialog.get_by_role("button", name="Void invoice", exact=True).click()
    reason = field(dialog, "Reason for voiding")
    expect(reason).to_have_attribute("aria-invalid", "true")
    expect(reason).to_be_focused()
    reason.fill("Synthetic replacement requested")
    dialog.get_by_role("button", name="Void invoice", exact=True).click()
    expect(dialog).not_to_be_visible()
    expect(
        page.get_by_text("Invoice voided. Its original PDF and history are retained.")
    ).to_be_visible()
    expect(csv_link).to_have_count(0)
    assert page.request.get(csv_url).status == 404
    with page.expect_download() as second:
        page.get_by_role("link", name="Download original PDF", exact=True).click()
    assert second.value.suggested_filename == original.suggested_filename
    assert second.value.path().read_bytes() == original.path().read_bytes()

    page.goto(reverse("commercial:invoice-list"))
    grid_search(page, "Filter draft invoices").fill(invoice.number)
    pick(field(page, "Status"), label="Voided")
    page.get_by_role("button", name="Apply", exact=True).click()
    expect(page.get_by_role("link", name=invoice.number, exact=True)).to_be_visible()
    page.goto(reverse("receipt:order-detail", args=[draft.order_id]))
    expect(page.get_by_role("link", name="New draft invoice", exact=True)).to_be_visible()
    assert not page.console_errors

    page.context.clear_cookies()
    sign_in(page, "demo_client", demo.password)
    page.get_by_role("link", name="Invoices", exact=True).click()
    expect(page.get_by_role("heading", name="Invoices", level=1)).to_be_visible()
    invoice_link = page.get_by_role("link", name=f"Download invoice {invoice.number} PDF")
    row = page.get_by_role("row").filter(has=invoice_link)
    expect(row.get_by_role("cell", name="Voided", exact=True)).to_be_visible()
    expect(row.get_by_role("cell", name=total, exact=True)).to_be_visible()
    expect(row.get_by_role("cell", name="2027-01-31", exact=True)).to_be_visible()
    assert "Synthetic replacement requested" not in page.content()
    assert "Synthetic internal assessment source" not in page.content()
    with page.expect_download() as portal:
        invoice_link.press("Enter")
    assert portal.value.path().read_bytes() == original.path().read_bytes()
    page.get_by_role("button", name="Help", exact=True).click()
    expect(help_panel.get_by_role("heading", name="Invoices", exact=True)).to_be_visible()
    expect(help_panel.get_by_text("Download an invoice", exact=True)).to_be_visible()
    assert not page.console_errors

    assert page.goto(detail_url).status == 403
    assert page.request.get(reverse("commercial:invoice-pdf", args=[draft.pk])).status == 403
    assert page.request.get(csv_url).status == 403
