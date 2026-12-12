import shutil
import subprocess
from dataclasses import replace
from xml.etree import ElementTree

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from receipt.labels import Label, barcode_svg, render_label_pdf, sample_labels

pytestmark = pytest.mark.django_db


def test_identity_labels_encode_stable_ids_without_receipt_mutation(intake):
    sample = intake["sample"]()
    container = sample.containers.get()
    labels = sample_labels([sample], copies=2)
    assert len(labels) == 2 and labels[0].code == f"C-{container.pk:08d}"
    assert labels[0].heading == container.label
    assert sample_labels([sample], kind="samples")[0].code == sample.lab_id
    svg = ElementTree.fromstring(barcode_svg(labels[0].code))
    assert svg.tag.endswith("svg") and len(list(svg.iter())) > 20
    sample.refresh_from_db()
    assert sample.revision == 1 and sample.custody_events.count() == 1
    for kwargs in [{"copies": 0}, {"copies": 11}, {"kind": "planned"}]:
        with pytest.raises(ValidationError):
            sample_labels([sample], **kwargs)
    with pytest.raises(ValidationError, match="No received"):
        sample_labels([])
    with pytest.raises(ValidationError, match="200 labels"):
        sample_labels([sample] * 21, copies=10)


def test_real_label_pdf_has_one_fixed_size_page_per_label_with_long_client_id(intake):
    from weasyprint import HTML

    sample = intake["sample"](client_sample_id="LONG-FIELD-IDENTIFIER-" + "X" * 98)
    labels = sample_labels([sample], copies=2)
    pdf = render_label_pdf(labels)
    assert pdf.startswith(b"%PDF-")
    from django.template.loader import render_to_string

    document = HTML(
        string=render_to_string(
            "receipt/pdf/labels.html",
            {
                "rows": [{"label": item, "barcode": barcode_svg(item.code)} for item in labels],
            },
        )
    ).render()
    assert len(document.pages) == 2
    assert all(page.width == 384 and page.height == 192 for page in document.pages)


def test_draft_revision_fits_next_to_the_code_on_a_full_planned_label():
    label = Label(
        code="PLN-123456-123456-20",
        heading="PLANNED · SUB-123456 · bottle 20 of 20",
        sample_id="G" * 59 + "…",
        detail="Not received, not a lab ID · " + "G" * 39 + "… · " + "G" * 39 + "…",
        collected="not yet, planned 2026-12-05",
    )
    pdf = render_label_pdf([label, replace(label, draft_revision=2)])
    assert pdf.startswith(b"%PDF-")
    if pdftotext := shutil.which("pdftotext"):
        text = subprocess.check_output([pdftotext, "-layout", "-", "-"], input=pdf).decode()
        staff, draft = text.split("\f")[:2]
        assert label.code in staff and "Draft revision" not in staff
        assert any(label.code in line and "Draft revision 2" in line for line in draft.splitlines())


def test_download_checks_scope_options_and_returns_native_pdf(client, intake):
    sample = intake["sample"]()
    url = reverse("receipt:sample-labels", args=[sample.pk])
    assert client.get(url).status_code == 302
    client.force_login(intake["user"]("portal", client=intake["client"]))
    assert client.get(url).status_code == 403
    client.force_login(intake["actor"])
    assert client.get(url, {"copies": "bad"}).status_code == 400
    response = client.get(url)
    assert response.status_code == 200 and response.content.startswith(b"%PDF-")
    assert response["Content-Type"] == "application/pdf"
    assert response["Cache-Control"] == "private, no-store"
