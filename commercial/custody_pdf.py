"""A paper chain of custody for one frozen client submission version."""

import hashlib
import json
from datetime import UTC
from pathlib import Path

from django.template.loader import render_to_string

from .models import CustodySheetFile

TEMPLATE = "commercial/pdf/custody_sheet.html"
STYLESHEET = Path(__file__).resolve().parent / "static/commercial/custody_sheet.css"
MAX_SOURCE_BYTES = 1024 * 1024
MAX_MANIFEST_ITEMS = 3000
MAX_NOTE_BYTES = 64 * 1024
MAX_NOTE_BREAKS = 2000
MAX_PDF_BYTES = 10 * 1024 * 1024

TOO_LARGE = (
    "This declaration is too large to print as one custody sheet. "
    "Contact the laboratory to arrange a paper chain of custody."
)
RENDER_FAILED = (
    "The paper custody sheet could not be generated. Try again or contact the laboratory."
)
INTEGRITY_FAILED = "This paper custody sheet failed its integrity check. Contact the laboratory."


class CustodySheetRenderError(Exception):
    pass


class CustodySheetTooLarge(CustodySheetRenderError):
    pass


class CustodySheetIntegrityError(Exception):
    pass


def _collection_time(value):
    if isinstance(value, dict):
        # The ISO value preserves the offset in force at collection, including DST transitions.
        iso = value.get("iso")
        return iso.replace("T", " ", 1) if iso else value.get("display")
    return value  # Earlier declarations can carry a plain timestamp.


def _test_label(test):
    if isinstance(test, dict):
        return test.get("label") or f"Test ID {test['id']}"
    return f"Test ID {test}" if isinstance(test, int) else test


def _check_bounds(data):
    # Short test/container labels can generate many layout elements even in a small JSON
    # payload. A long note, including runs of newlines, can add pages with few elements.
    samples = data["samples"]
    item_count = sum(len(sample["tests"]) + len(sample["containers"]) for sample in samples)
    notes = [data.get("special_instructions"), *(sample.get("field_notes") for sample in samples)]
    notes = [note for note in notes if note]
    if item_count > MAX_MANIFEST_ITEMS or sum(map(len, notes)) > MAX_NOTE_BYTES:
        raise CustodySheetTooLarge(TOO_LARGE)
    note_bytes = sum(len(note.encode("utf-8")) for note in notes)
    line_breaks = sum(note.count("\n") + note.count("\r") - note.count("\r\n") for note in notes)
    if note_bytes > MAX_NOTE_BYTES or line_breaks > MAX_NOTE_BREAKS:
        raise CustodySheetTooLarge(TOO_LARGE)
    source_bytes = 0
    for chunk in json.JSONEncoder(ensure_ascii=False).iterencode(data):
        source_bytes += len(chunk.encode("utf-8"))
        if source_bytes > MAX_SOURCE_BYTES:
            raise CustodySheetTooLarge(TOO_LARGE)


def render_document(snapshot):
    """Lay out the declaration and blank handwriting fields without loading live records."""
    try:
        data = snapshot.data
        _check_bounds(data)
        from weasyprint import CSS, HTML
        from weasyprint.urls import URLFetcher

        samples = [
            {
                **sample,
                "collection_started_at": _collection_time(sample.get("collection_started_at")),
                "collected_at": _collection_time(sample.get("collected_at")),
                "test_labels": [_test_label(test) for test in sample["tests"]],
            }
            for sample in data["samples"]
        ]
        html = render_to_string(
            TEMPLATE,
            {
                "declaration": data,
                "samples": samples,
                "version": snapshot.number,
                "submitted_at": snapshot.submitted_at.astimezone(UTC).isoformat(" ", "seconds"),
                "transfers": range(1, 3),
            },
        )
        fetcher = URLFetcher(allowed_protocols=())
        stylesheet = CSS(string=STYLESHEET.read_text(encoding="utf-8"), url_fetcher=fetcher)
        return HTML(string=html, url_fetcher=fetcher).render(stylesheets=[stylesheet])
    except CustodySheetRenderError:
        raise
    except Exception as exc:
        raise CustodySheetRenderError(RENDER_FAILED) from exc


def render_custody_sheet(snapshot) -> bytes:
    """Render one explicitly selected SubmissionSnapshot as a US Letter PDF."""
    document = render_document(snapshot)
    try:
        pdf = document.write_pdf()
    except Exception as exc:
        raise CustodySheetRenderError(RENDER_FAILED) from exc
    if not pdf:
        raise CustodySheetRenderError(RENDER_FAILED)
    if len(pdf) > MAX_PDF_BYTES:
        raise CustodySheetTooLarge(TOO_LARGE)
    return pdf


def custody_sheet_bytes(snapshot, *, persist: bool) -> bytes:
    """Read a saved sheet or render it from the authorized, frozen declaration."""
    try:
        stored = CustodySheetFile.objects.get(snapshot=snapshot)
    except CustodySheetFile.DoesNotExist:
        pdf = render_custody_sheet(snapshot)
        if not persist:
            return pdf
        # Layout is complete before competing inserts meet at the unique snapshot key.
        stored, created = CustodySheetFile.objects.get_or_create(
            snapshot=snapshot, defaults={"content": pdf, "sha256": hashlib.sha256(pdf).hexdigest()}
        )
        if created:
            return pdf

    content = bytes(stored.content)
    if hashlib.sha256(content).hexdigest() != stored.sha256:
        raise CustodySheetIntegrityError(INTEGRITY_FAILED)
    return content
