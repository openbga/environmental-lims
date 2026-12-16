"""Clients can see and download only their own frozen invoice documents."""

import hashlib
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone

from commercial import invoices
from commercial.models import InvoiceDraft
from commercial.tests.test_invoice_issue_views import draft as draft
from commercial.tests.test_invoice_issue_views import rendered_pdf as rendered_pdf
from commercial.tests.test_invoices import create, save
from commercial.tests.test_invoices import received as received

pytestmark = pytest.mark.django_db


def test_portal_invoice_lifecycle(client, lab, draft, rendered_pdf, received, price_list, settings):
    list_url = reverse("client_commercial:invoice-list")
    pdf_url = reverse("client_commercial:invoice-pdf", args=[draft.pk])

    client.force_login(lab["a"]["user"])
    assert b"No invoices yet" in client.get(list_url).content
    assert client.get(pdf_url).status_code == 404

    cancelled = invoices.cancel_invoice_draft(
        actor=lab["pm"],
        draft_id=draft.pk,
        expected_revision=draft.revision,
        reason="Synthetic cancellation reason",
    )
    cancelled_url = reverse("client_commercial:invoice-pdf", args=[cancelled.pk])
    assert client.get(cancelled_url).status_code == 404

    draft = save(lab, create(lab, received, price_list), due_date=date(2028, 3, 30))
    draft = invoices.add_invoice_draft_line(
        actor=lab["pm"],
        draft_id=draft.pk,
        expected_revision=draft.revision,
        kind="tax",
        description="Synthetic private assessment reference",
        quantity=1,
        unit_price=Decimal("0.25"),
        reason="Synthetic private tax reason",
    )
    settings.TIME_ZONE = "America/New_York"
    with patch(
        "commercial.invoices.timezone.now", return_value=datetime(2028, 3, 1, 2, tzinfo=UTC)
    ):
        draft = invoices.issue_invoice(
            actor=lab["pm"], draft_id=draft.pk, expected_revision=draft.revision
        )
    invoice = draft.issued_invoice
    pdf_url = reverse("client_commercial:invoice-pdf", args=[draft.pk])
    staff_url = reverse("commercial:invoice-pdf", args=[draft.pk])

    client.force_login(lab["pm"])
    staff = client.get(staff_url)
    assert staff.status_code == 200
    assert client.get(list_url).status_code == client.get(pdf_url).status_code == 403

    client.force_login(lab["b"]["user"])
    assert b"No invoices yet" in client.get(list_url).content
    assert client.get(pdf_url).status_code == 404

    client.logout()
    assert client.get(list_url).status_code == client.get(pdf_url).status_code == 302

    client.force_login(lab["a"]["user"])
    with timezone.override(UTC):
        listing = client.get(list_url, {"q": draft.order_reference})
    assert listing.status_code == 200
    assert "no-store" in listing["Cache-Control"]
    assert len(listing.context["page_obj"]) == 1
    assert f'href="{pdf_url}"'.encode() in listing.content
    assert invoice.number.encode() in listing.content
    assert draft.order_reference.encode() in listing.content
    assert b"2028-02-29" in listing.content  # the issue date printed in the invoice's lab zone
    assert b"2028-03-30" in listing.content
    assert f"${draft.total:,.2f}".encode() in listing.content
    assert b"Issued</td>" in listing.content
    assert b"No invoices match these filters" in client.get(list_url, {"q": "absent"}).content

    downloaded = client.get(pdf_url)
    assert downloaded.status_code == 200
    assert downloaded["Content-Type"] == "application/pdf"
    assert downloaded["Content-Disposition"] == staff["Content-Disposition"]
    assert downloaded["Cache-Control"] == "private, no-store"
    assert downloaded.content == staff.content == rendered_pdf
    assert hashlib.sha256(downloaded.content).hexdigest() == invoice.sha256
    assert client.get(staff_url).status_code == 403

    invoices.void_invoice(
        actor=lab["pm"],
        draft_id=draft.pk,
        expected_revision=draft.revision,
        reason="Synthetic private void reason",
    )
    replacement = create(lab, received, price_list)
    listing = client.get(list_url)
    assert len(listing.context["page_obj"]) == 1
    assert b"Voided</td>" in listing.content
    assert b"Synthetic private" not in listing.content
    for hidden in (replacement, cancelled):
        assert hidden.number.encode() not in listing.content
        assert (
            client.get(reverse("client_commercial:invoice-pdf", args=[hidden.pk])).status_code
            == 404
        )
    assert InvoiceDraft.objects.filter(order=received.order).count() == 3
    assert client.get(pdf_url).content == rendered_pdf
