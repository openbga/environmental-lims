from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from django.utils import timezone

from catalog.models import Analyte
from commercial import custody_pdf
from commercial.models import Submission, SubmissionSnapshot
from receipt.models import Project

from .test_submission_collection_times import POSITION, record_collection
from .test_submissions import add_sample, draft, submit


def declaration(*samples, **overrides):
    return {
        "number": "SUB-012345",
        "coc_reference": "EXAMPLE-COC-12345",
        "client": "Example Utilities",
        "project": {"name": "Outfall 001 monthly monitoring"},
        "samples": list(samples),
        **overrides,
    }


def snapshot(*samples, **overrides):
    return SubmissionSnapshot(
        number=2,
        submitted_at=datetime(2026, 11, 1, 7, tzinfo=UTC),
        data=declaration(*samples, **overrides),
    )


def sample(**overrides):
    return {
        "client_sample_id": "EXAMPLE-001",
        "matrix": "water",
        "matrix_label": "Water",
        "source_label": "Surface water",
        "sample_type_label": "Field duplicate",
        "collection_type": "composite",
        "collection_started_at": {"iso": "2026-11-01T01:20:00-04:00", "display": "01:20 EDT"},
        "collected_at": {"iso": "2026-11-01T01:30:00-05:00", "display": "01:30 EST"},
        "collector_name": "Casey Example",
        "collection_location": "Outfall 001 sampling port",
        "tests": [{"id": 1, "label": "Lead · SYN-M (1) · Water · µg/L"}],
        "containers": [{"quantity": 2, "description": "250 mL HDPE", "preservation": "pH < 2"}],
        **overrides,
    }


def page_text(page):
    return " ".join(box.text for box in page._page_box.descendants() if hasattr(box, "text"))


def test_render_uses_frozen_names_and_no_live_data(lab, django_assert_num_queries):
    seal_numbers = "0007-a / 00Bb#08"
    submission = draft(lab, declared_seal_numbers=seal_numbers)
    collected = add_sample(
        lab,
        submission,
        collected_at=None,
        field_notes="Declared text <strong>with angle brackets</strong>",
    )
    record_collection(
        lab, collected, end=datetime(2020, 11, 1, 6, 5, tzinfo=UTC), position=POSITION
    )
    snapshot = submit(lab, submission).snapshots.get()
    Submission.objects.filter(pk=submission.pk).update(declared_seal_numbers="LIVE-SEALS")
    definition = lab["tests"]["lead"]
    Analyte.objects.filter(pk=definition.analyte_id).update(name="Renamed analyte")
    Project.objects.filter(pk=submission.project_id).update(name="Renamed project")
    submission.samples.update(client_sample_id="RENAMED-SAMPLE", collector_name="Renamed collector")

    with django_assert_num_queries(0):
        document = custody_pdf.render_document(snapshot)
    text = " ".join(map(page_text, document.pages))
    for evidence in (
        "Example Utilities Outfall 001",
        "COC-2026-0412",
        "Declared custody seal numbers",
        seal_numbers,
        "OF001-0001",
        "Lead · SYN-M (1) · Water · µg/L",
        "250 mL HDPE",
        "HNO3 to pH < 2",
        "Declared text <strong>with angle brackets</strong>",
        "Position method Device position",
        "Latitude (°) 41.123456789012340",
        "Longitude (°) -73.123456789012340",
        "Reported accuracy (m) 4.5700",
        "Device capture time (UTC) 2020-11-01T06:05:14.017Z",
    ):
        assert evidence in text
    assert "RENAMED" not in text and "Renamed" not in text and "LIVE-SEALS" not in text


def test_declared_times_and_blank_collection_and_transfer_fields():
    planned = sample(
        client_sample_id="PLANNED-002",
        collection_started_at=None,
        collected_at=None,
        planned_collection_on="2026-12-03",
    )
    data = snapshot(sample(collection_time_zone="America/New_York"), planned)
    with timezone.override("America/Los_Angeles"):
        document = custody_pdf.render_document(data)
    text = " ".join(map(page_text, document.pages))
    for evidence in (
        "Collection time zone America/New_York",
        "2026-11-01 01:20:00-04:00",
        "2026-11-01 01:30:00-05:00",
        "No collection time declared",
        "Planned collection date 2026-12-03",
        "Start date and local time",
        "Start time zone / UTC offset",
        "End date and local time",
        "End time zone / UTC offset",
        "Actual collection location",
        "Sign for collection",
        "Relinquished date and local time",
        "Received date and local time",
        "Relinquished time zone / UTC offset",
        "Received time zone / UTC offset",
        "Samples / containers transferred",
        "Condition and seal numbers",
        "Tracking number",
        "Laboratory receipt is recorded separately.",
    ):
        assert evidence in text
    assert text.count("Collector signature") == 2
    assert text.count("Relinquishing signature") == 2
    assert text.count("Recipient signature") == 2
    assert all((page.width, page.height) == (816, 1056) for page in document.pages)
    assert custody_pdf.render_custody_sheet(data).startswith(b"%PDF-")


def test_legacy_declaration_uses_only_its_recorded_labels_and_time():
    legacy = sample(
        collected_at={"display": "2026-11-01 01:30 EST"},
        collection_started_at="2026-11-01 01:20 EDT",
        tests=[17, {"id": 23}, "SYN-T (2)"],
    )
    for optional in ("matrix_label", "source_label", "sample_type_label"):
        legacy.pop(optional)
    text = " ".join(map(page_text, custody_pdf.render_document(snapshot(legacy)).pages))
    assert "Matrix / source Water" in text
    assert "Declared custody seal numbers" not in text
    assert "Planned bottle codes" not in text and "PLN-" not in text
    assert "Draft revision" not in text
    assert "Collection time zone" not in text
    assert "Device position" not in text
    assert "2026-11-01 01:20 EDT" in text and "2026-11-01 01:30 EST" in text
    assert all(label in text for label in ("Test ID 17", "Test ID 23", "SYN-T (2)"))


def test_multiline_seal_declaration_can_span_pages():
    seals = ["FIRST-0000", *(f"{number:03d}" for number in range(1, 120)), "LAST-0124"]
    data = snapshot(sample(), declared_seal_numbers="\n".join(seals))
    pages = list(map(page_text, custody_pdf.render_document(data).pages))

    assert f"Declared custody seal numbers {seals[0]}" in pages[0]
    assert any(seals[-1] in text for text in pages[1:])


def test_long_manifest_repeats_page_identity_and_preserves_all_evidence():
    long_id = "W" * 115 + "-LAST"
    long_ref = "W" * 106 + "-COC-LAST"
    data = snapshot(
        sample(
            client_sample_id=long_id,
            field_notes="\n".join(f"Observation {n:03d}." for n in range(130)),
            tests=[{"id": n, "label": f"Frozen intended test {n:02d}"} for n in range(25)],
            containers=[
                {
                    "quantity": 1,
                    "description": f"Container {n:02d} " + "W" * 135,
                    "preservation": f"Preservative {n:02d} " + "M" * 180,
                    "bottle_codes": [f"PLN-12345-67890-{n + 1:02d}"],
                }
                for n in range(20)
            ],
        ),
        coc_reference=long_ref,
        draft_revision=1200,
    )
    pages = list(map(page_text, custody_pdf.render_document(data).pages))
    assert len(pages) >= 4
    assert all("Paper chain of custody" in text for text in pages)
    assert all("SUB-012345 | Declaration v2 | Draft revision 1200" in text for text in pages)
    assert all(f"Page {n} of {len(pages)}" in text for n, text in enumerate(pages, 1))
    for n in range(130):
        assert sum(f"Observation {n:03d}." in text for text in pages) == 1
    for n in range(25):
        assert sum(f"Frozen intended test {n:02d}" in text for text in pages) == 1
    for n in range(20):
        content_page = next(text for text in pages if f"Container {n:02d}" in text)
        assert "Sample 1" in content_page and f"Preservative {n:02d}" in content_page
        assert f"PLN-12345-67890-{n + 1:02d}" in content_page
    # Repeat the precise ID for the collector to sign, even when the signature is on a later page.
    assert sum("".join(text.split()).count(long_id) for text in pages) == 2
    assert "Transfer 1" in pages[-1] and "Transfer 2" in pages[-1]


def test_draft_prints_revision_on_collection_continuation_and_transfer_pages():
    data = declaration(
        sample(
            client_sample_id="PLANNED-GRAB",
            collection_type="grab",
            collection_started_at=None,
            collected_at=None,
            planned_collection_on="2026-12-08",
            field_notes="\n".join(f"Observation {n:03d}." for n in range(130)),
        ),
        sample(
            client_sample_id="PLANNED-COMPOSITE",
            collection_started_at=None,
            collected_at=None,
        ),
        sample(client_sample_id="COLLECTED-COMPOSITE", collection_time_zone="America/New_York"),
        carrier="Synthetic Courier / EXAMPLE-670",
        cooler_count=2,
        declared_seal_numbers="0007-A, 0008-B",
    )
    document = custody_pdf._render_document(data, revision=7)
    pages = list(map(page_text, document.pages))
    assert len(pages) >= 4
    assert all("Draft field worksheet" in page for page in pages)
    assert all("Submission SUB-012345 | Draft revision 7" in page for page in pages)
    assert all(f"Page {n} of {len(pages)}" in page for n, page in enumerate(pages, 1))
    assert all(
        "Paper chain of custody" not in page and "Submitted (UTC)" not in page for page in pages
    )
    assert "Transfer 1" in pages[-1] and "Transfer 2" in pages[-1]
    text = " ".join(pages)
    for value in (
        "Submit the declaration separately in the client portal.",
        "Synthetic Courier / EXAMPLE-670",
        "Declared coolers / packages 2",
        "0007-A, 0008-B",
        "Planned collection date 2026-12-08",
        "Collection date and local time",
        "Start date and local time",
        "End time zone / UTC offset",
        "Sign for collection | COLLECTED-COMPOSITE",
        "2026-11-01 01:20:00-04:00",
        "2026-11-01 01:30:00-05:00",
        "Actual collection location",
        "Lead · SYN-M (1) · Water · µg/L",
        "2 × 250 mL HDPE · pH < 2",
        "Observation 129.",
        "Samples / containers transferred",
        "Condition and seal numbers",
        "Received time zone / UTC offset",
        "Relinquishing signature",
        "Tracking number",
    ):
        assert value in text
    assert all((page.width, page.height) == (816, 1056) for page in document.pages)
    assert custody_pdf.render_draft_worksheet(data, revision=7).startswith(b"%PDF-")


def test_draft_distinguishes_missing_reference_tests_and_containers():
    data = declaration(sample(tests=[], containers=[]), coc_reference="")
    document = custody_pdf._render_document(data, revision=1)
    text = " ".join(" ".join(map(page_text, document.pages)).split())
    assert "Chain of custody reference Not entered" in text
    assert "No tests specified." in text
    assert "No containers specified." in text


@pytest.mark.parametrize(
    ("limit", "maximum"),
    [
        ("MAX_SOURCE_BYTES", 10),
        ("MAX_MANIFEST_ITEMS", 1),
        ("MAX_NOTE_BYTES", 5),
        ("MAX_NOTE_BREAKS", 1),
    ],
)
def test_oversized_source_fails_before_layout(monkeypatch, limit, maximum):
    def unexpected(*_args, **_kwargs):
        pytest.fail("Oversized input reached the template renderer")

    monkeypatch.setattr(custody_pdf, limit, maximum)
    monkeypatch.setattr(custody_pdf, "render_to_string", unexpected)
    with pytest.raises(custody_pdf.CustodySheetTooLarge, match="Contact the laboratory"):
        custody_pdf.render_custody_sheet(snapshot(sample(field_notes="First\nSecond\nThird")))
    with pytest.raises(custody_pdf.CustodySheetTooLarge, match="Contact the laboratory"):
        custody_pdf.render_draft_worksheet(
            declaration(sample(field_notes="First\nSecond\nThird")), revision=1
        )


def test_oversized_pdf_fails_in_full(monkeypatch):
    monkeypatch.setattr(custody_pdf, "MAX_PDF_BYTES", 10)
    monkeypatch.setattr(
        custody_pdf, "render_document", lambda _: SimpleNamespace(write_pdf=lambda: b"%PDF-" * 3)
    )
    with pytest.raises(custody_pdf.CustodySheetTooLarge, match="Contact the laboratory"):
        custody_pdf.render_custody_sheet(snapshot(sample()))


def test_oversized_draft_pdf_fails_in_full(monkeypatch):
    monkeypatch.setattr(custody_pdf, "MAX_PDF_BYTES", 10)
    with pytest.raises(custody_pdf.CustodySheetTooLarge, match="Contact the laboratory"):
        custody_pdf.render_draft_worksheet(declaration(sample()), revision=1)
