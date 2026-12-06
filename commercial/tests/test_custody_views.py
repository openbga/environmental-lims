import hashlib
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.template.loader import render_to_string
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from pytest_django.asserts import assertContains, assertInHTML, assertNotContains

from commercial import custody_pdf, field_devices, labels, submissions
from commercial.models import CustodySheetFile, Submission, SubmissionContainer
from core.models import AuditEvent
from receipt import labels as receipt_labels
from receipt.models import CustodyEvent, Order, Sample

from .conftest import CONTAINERS, make_user, sample_data
from .test_submission_collection_times import POSITION, record_collection
from .test_submissions import add_sample, current, draft, submit

pytestmark = pytest.mark.django_db


@pytest.fixture
def render_sheet(monkeypatch):
    render = Mock(return_value=b"%PDF-test")
    monkeypatch.setattr(custody_pdf, "render_custody_sheet", render)
    return render


def test_draft_worksheet_uses_only_current_editable_revision(client, lab, monkeypatch):
    sub = draft(lab, declared_seal_numbers="SEAL-0017")
    colleague = make_user("field_colleague", client=lab["a"]["client"])
    client.force_login(colleague)
    render = Mock(return_value=b"%PDF-draft")
    monkeypatch.setattr(custody_pdf, "render_draft_worksheet", render)

    def worksheet_url():
        return reverse("client_commercial:submission-draft-worksheet", args=[sub.pk, current(sub)])

    empty = worksheet_url()
    assert client.get(empty).status_code == 404
    sample = add_sample(lab, sub, collected_at=None)
    stale = client.get(empty)
    assert stale.status_code == 409
    assert b"Reload the submission" in stale.content
    render.assert_not_called()

    record_collection(lab, sample, end=datetime(2020, 11, 1, 6, 5, tzinfo=UTC), position=POSITION)
    url = worksheet_url()
    revision = current(sub)
    events = AuditEvent.objects.count()
    response = client.get(url)
    assert response.content == b"%PDF-draft"
    assert response["Content-Disposition"] == (
        f'attachment; filename="{sub.number}-draft-r{revision}-field-worksheet.pdf"'
    )
    assert response["Cache-Control"] == "private, no-store"
    data = render.call_args.args[0]
    assert render.call_args.kwargs == {"revision": revision}
    assert data["samples"][0]["client_sample_id"] == sample.client_sample_id
    assert data["samples"][0]["device_position"] == POSITION
    assert data["declared_seal_numbers"] == "SEAL-0017"
    assert current(sub) == revision
    assert AuditEvent.objects.count() == events
    assert not sub.snapshots.exists() and not CustodySheetFile.objects.exists()

    submit(lab, sub)
    assert client.get(url).status_code == 404
    render.assert_called_once()


@pytest.mark.parametrize("budget", ["note_bytes", "manifest_items"])
def test_draft_print_limits_apply_before_loading_notes_and_manifest(
    client, lab, monkeypatch, budget
):
    sub = draft(lab)
    sub.special_instructions = "é"
    sub.save(update_fields=["special_instructions"])
    add_sample(lab, sub, field_notes="é")
    if budget == "note_bytes":
        monkeypatch.setattr(custody_pdf, "MAX_NOTE_BYTES", 3)
    else:
        monkeypatch.setattr(custody_pdf, "MAX_MANIFEST_ITEMS", 1)
    read = Mock(side_effect=AssertionError("Oversized worksheet loaded"))
    monkeypatch.setattr(submissions, "declaration_data", read)
    client.force_login(lab["a"]["user"])
    url = reverse("client_commercial:submission-draft-worksheet", args=[sub.pk, current(sub)])
    response = client.get(url)
    assert response.status_code == 422
    assert response.content.decode() == custody_pdf.TOO_LARGE
    read.assert_not_called()


def test_failed_draft_print_can_be_retried_without_changing_the_shipment(client, lab, monkeypatch):
    sub = draft(lab)
    add_sample(lab, sub)
    revision = current(sub)
    url = reverse("client_commercial:submission-draft-worksheet", args=[sub.pk, revision])
    client.force_login(lab["a"]["user"])
    events = AuditEvent.objects.count()
    monkeypatch.setattr(
        custody_pdf,
        "render_draft_worksheet",
        Mock(
            side_effect=[
                custody_pdf.CustodySheetTooLarge(),
                custody_pdf.CustodySheetRenderError(),
                b"%PDF-draft",
            ]
        ),
    )
    for status, message in ((422, custody_pdf.TOO_LARGE), (503, custody_pdf.RENDER_FAILED)):
        response = client.get(url)
        assert response.status_code == status
        assert response.content.decode() == message
        assert response["Cache-Control"] == "private, no-store"
        assert response["X-Content-Type-Options"] == "nosniff"
        assert "Content-Disposition" not in response

    assert client.get(url).content == b"%PDF-draft"
    assert current(sub) == revision
    assert not sub.snapshots.exists() and not CustodySheetFile.objects.exists()
    assert AuditEvent.objects.count() == events


def test_draft_worksheet_checks_client_and_method_before_rendering(client, lab, monkeypatch):
    sub = draft(lab)
    add_sample(lab, sub)
    url = reverse("client_commercial:submission-draft-worksheet", args=[sub.pk, current(sub)])
    render = Mock()
    monkeypatch.setattr(custody_pdf, "render_draft_worksheet", render)
    assert client.get(url).status_code == 302
    for user, status in ((lab["b"]["user"], 404), (lab["custodian"], 403)):
        client.force_login(user)
        assert client.get(url).status_code == status
        assert client.head(url).status_code == status
    client.force_login(lab["a"]["user"])
    assert client.post(url).status_code == 405
    render.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_draft_bottle_labels_print_current_codes_and_revision_without_writes(
    client, lab, monkeypatch
):
    sub = draft(lab)
    sample = add_sample(lab, sub, collected_at=None)
    revision = current(sub)
    url = reverse("client_commercial:submission-draft-labels", args=[sub.pk, revision])
    client.force_login(lab["a"]["user"])
    events = AuditEvent.objects.count()
    generate_rows = labels.planned_labels
    render_pdf = receipt_labels.render_label_pdf

    def collect_labels(submission, *, draft_revision):
        assert connection.in_atomic_block
        return generate_rows(submission, draft_revision=draft_revision)

    def render(rows):
        assert not connection.in_atomic_block
        return render_pdf(rows)

    monkeypatch.setattr(labels, "planned_labels", collect_labels)
    monkeypatch.setattr(receipt_labels, "render_label_pdf", render)
    response = client.get(url)
    assert response.status_code == 200
    assert response["Content-Type"] == "application/pdf"
    assert response["Content-Disposition"] == (
        f'attachment; filename="{sub.number}-draft-r{revision}-planned-labels.pdf"'
    )
    assert response["Cache-Control"] == "private, no-store"
    assert response["X-Content-Type-Options"] == "nosniff"
    assert response.content.startswith(b"%PDF-")
    assert current(sub) == revision
    assert AuditEvent.objects.count() == events
    assert not sub.snapshots.exists()
    assert not any(m.objects.exists() for m in (CustodySheetFile, Order, Sample, CustodyEvent))

    if pdftotext := shutil.which("pdftotext"):
        extracted = subprocess.run(
            [pdftotext, "-layout", "-", "-"],
            input=response.content,
            capture_output=True,
            check=True,
        ).stdout.decode()
        pages = extracted.strip().split("\f")
        assert len(pages) == 2
        for ordinal, page in enumerate(pages, start=1):
            printed = " ".join(page.split())
            assert f"PLN-{sub.pk}-{sample.pk}-{ordinal:02d}" in printed
            assert f"Draft revision {revision}" in printed
            assert "PLANNED" in printed
            assert "Not received, not a lab ID" in printed


def test_draft_bottle_labels_check_owner_method_current_revision_and_editable_state(
    client, lab, monkeypatch
):
    sub = draft(lab)
    empty_url = reverse("client_commercial:submission-draft-labels", args=[sub.pk, current(sub)])
    add_sample(lab, sub, collected_at=None)
    revision = current(sub)
    url = reverse("client_commercial:submission-draft-labels", args=[sub.pk, revision])
    detail = reverse("client_commercial:submission-detail", args=[sub.pk])
    render = Mock(return_value=b"%PDF-test")
    monkeypatch.setattr(receipt_labels, "render_label_pdf", render)

    assert client.get(url).status_code == 302
    for user, status in ((lab["b"]["user"], 404), (lab["custodian"], 403)):
        client.force_login(user)
        assert client.get(url).status_code == status
    client.force_login(make_user("label_colleague", client=lab["a"]["client"]))
    assert client.post(url).status_code == 405
    assertContains(client.get(empty_url), "Reload the submission", status_code=409)
    render.assert_not_called()
    assertContains(client.get(detail), f'href="{url}"')
    assert client.head(url).status_code == 200
    assert client.get(url).status_code == 200
    assert render.call_count == 2

    sub = submit(lab, sub)
    assert client.get(url).status_code == 404
    assertNotContains(client.get(detail), f'href="{url}"')
    assert render.call_count == 2
    sub = submissions.return_submission(
        actor=lab["custodian"], submission_id=sub.pk, snapshot_number=1, reason="Check bottles."
    )
    returned_url = reverse("client_commercial:submission-draft-labels", args=[sub.pk, sub.revision])
    assertContains(client.get(detail), f'href="{returned_url}"')
    assert client.get(returned_url).status_code == 200
    assert client.get(url).status_code == 409
    assert render.call_count == 3


def test_draft_bottle_labels_check_quantity_before_generation(client, lab, monkeypatch):
    sub = draft(lab)
    detail = reverse("client_commercial:submission-detail", args=[sub.pk])
    client.force_login(lab["a"]["user"])
    assertContains(client.get(detail), "Declare a container to download labels.")
    render = Mock(return_value=b"%PDF-test")
    generate = Mock(wraps=labels.planned_labels)
    monkeypatch.setattr(receipt_labels, "render_label_pdf", render)
    monkeypatch.setattr(labels, "planned_labels", generate)

    empty_url = reverse("client_commercial:submission-draft-labels", args=[sub.pk, current(sub)])
    assertContains(client.get(empty_url), "Declare a container", status_code=404)
    generate.assert_not_called()
    render.assert_not_called()

    samples = [add_sample(lab, sub, client_sample_id=f"BOTTLES-{index}") for index in range(10)]
    containers = SubmissionContainer.objects.filter(sample__in=samples)
    containers.update(quantity=20)
    url = reverse("client_commercial:submission-draft-labels", args=[sub.pk, current(sub)])
    assert client.get(url).status_code == 200
    assert len(render.call_args.args[0]) == 200
    generate.assert_called_once()
    render.assert_called_once()

    SubmissionContainer.objects.create(sample=samples[0], description="Spare bottle")
    assertContains(client.get(detail), "Over 200 bottles.")
    assertContains(client.get(url), "Print at most 200 labels", status_code=422)
    generate.assert_called_once()
    render.assert_called_once()


@pytest.mark.parametrize(
    ("error", "status", "message"),
    (
        (ValidationError("Label text does not fit"), 422, "Label text does not fit"),
        (RuntimeError("Rendering unavailable"), 503, "Could not create the labels"),
    ),
)
def test_draft_bottle_label_render_failure_is_private(
    client, lab, monkeypatch, error, status, message
):
    sub = draft(lab)
    add_sample(lab, sub)
    revision = current(sub)
    url = reverse("client_commercial:submission-draft-labels", args=[sub.pk, revision])
    client.force_login(lab["a"]["user"])
    monkeypatch.setattr(receipt_labels, "render_label_pdf", Mock(side_effect=error))

    response = client.get(url)
    assertContains(response, message, status_code=status)
    assert response["Cache-Control"] == "private, no-store"
    assert "Content-Disposition" not in response
    assert Submission.objects.get(pk=sub.pk).revision == revision


def test_only_intake_staff_and_owning_client_can_download(client, lab, render_sheet):
    sub = draft(lab)
    add_sample(lab, sub)
    urls = {
        namespace: reverse(f"{namespace}:submission-custody-sheet", args=[sub.pk, 1])
        for namespace in ("commercial", "client_commercial")
    }
    for url in urls.values():
        assert client.get(url).status_code == 302
        assert client.head(url).status_code == 302

    colleague = make_user("portal_colleague", client=lab["a"]["client"])
    client.force_login(colleague)
    assert client.get(urls["client_commercial"]).status_code == 404
    portal_detail = reverse("client_commercial:submission-detail", args=[sub.pk])
    assert urls["client_commercial"].encode() not in client.get(portal_detail).content
    client.force_login(lab["custodian"])
    assert client.get(urls["commercial"]).status_code == 404

    sub = submit(lab, sub)
    bare_superuser = make_user("bare_superuser")
    bare_superuser.is_superuser = True
    bare_superuser.save(update_fields=["is_superuser"])
    for user, namespace, status in (
        (lab["b"]["user"], "client_commercial", 404),
        (colleague, "commercial", 403),
        (lab["pm"], "client_commercial", 403),
        (lab["analyst"], "commercial", 403),
        (bare_superuser, "commercial", 403),
    ):
        client.force_login(user)
        assert client.get(urls[namespace]).status_code == status
        assert client.head(urls[namespace]).status_code == status
    render_sheet.assert_not_called()
    assert not CustodySheetFile.objects.exists()

    for user, namespace in (
        (colleague, "client_commercial"),
        (lab["pm"], "commercial"),
        (lab["custodian"], "commercial"),
        (lab["admin"], "commercial"),
    ):
        client.force_login(user)
        response = client.get(urls[namespace])
        assert response.status_code == 200
        assert response.content == b"%PDF-test"
        assert response["Content-Type"] == "application/pdf"
        assert response["Content-Disposition"] == (
            f'attachment; filename="{sub.number}-v1-paper-custody.pdf"'
        )
        assert response["Cache-Control"] == "private, no-store"
        assert response["X-Content-Type-Options"] == "nosniff"
        assert client.post(urls[namespace]).status_code == 405
    render_sheet.assert_called_once()
    stored = CustodySheetFile.objects.get(snapshot=sub.snapshots.get(number=1))
    assert bytes(stored.content) == b"%PDF-test"
    assert stored.sha256 == hashlib.sha256(b"%PDF-test").hexdigest()

    client.force_login(lab["b"]["user"])
    assert client.get(urls["client_commercial"]).status_code == 404
    assert client.head(urls["client_commercial"]).status_code == 404


def test_head_keeps_pdf_headers_without_saving_a_sheet(client, lab, render_sheet):
    sub = draft(lab)
    add_sample(lab, sub)
    sub = submit(lab, sub)
    client.force_login(lab["a"]["user"])
    url = reverse("client_commercial:submission-custody-sheet", args=[sub.pk, 1])
    provisional_pdf = b"%PDF-preview-only"
    published_pdf = b"%PDF-saved"
    render_sheet.side_effect = [provisional_pdf, published_pdf]

    head = client.head(url)
    assert head.status_code == 200 and head.content == b""
    assert head["Content-Length"] == str(len(provisional_pdf))
    assert not CustodySheetFile.objects.exists()

    get = client.get(url)
    assert get.status_code == 200 and get.content == published_pdf
    saved_head = client.head(url)
    assert saved_head.status_code == 200 and saved_head.content == b""
    assert saved_head["Content-Length"] == get["Content-Length"] == str(len(published_pdf))
    for header in (
        "Content-Type",
        "Content-Disposition",
        "Cache-Control",
        "X-Content-Type-Options",
    ):
        assert saved_head[header] == head[header] == get[header]
    assert render_sheet.call_count == 2
    assert bytes(CustodySheetFile.objects.get().content) == published_pdf


def test_download_targets_exact_frozen_version_and_keeps_history(client, lab, render_sheet):
    first_seals, second_seals = "0007-a / 00Bb#08", "0008-c / 00Dd#09"
    first_pdf, second_pdf = b"%PDF-original-sheet", b"%PDF-updated-sheet"
    render_sheet.side_effect = [first_pdf, second_pdf]
    sub = draft(lab, declared_seal_numbers=first_seals)
    sample = add_sample(lab, sub, collected_at=None)
    collected_at = datetime(2020, 11, 1, 6, 5, tzinfo=UTC)
    record_collection(lab, sample, end=collected_at, position=POSITION)
    sub = submit(lab, sub)
    first = sub.snapshots.get(number=1)
    submissions.return_submission(
        actor=lab["custodian"], submission_id=sub.pk, snapshot_number=1, reason="Update reference"
    )
    sub.refresh_from_db()
    client.force_login(lab["a"]["user"])
    edit_url = reverse("client_commercial:submission-edit", args=[sub.pk])
    assert client.get(edit_url).context["form"]["declared_seal_numbers"].value() == first_seals
    edit_fields = {
        "expected_revision": sub.revision,
        "project": sub.project_id,
        "coc_reference": "COC-UPDATED",
    }
    invalid = client.post(edit_url, {**edit_fields, "declared_seal_numbers": "0" * 501})
    assert invalid.status_code == 200 and "declared_seal_numbers" in invalid.context["form"].errors
    assert not AuditEvent.objects.filter(action="submission.updated").exists()
    assert (
        client.post(edit_url, {**edit_fields, "declared_seal_numbers": second_seals}).status_code
        == 302
    )
    sub.refresh_from_db()
    assert sub.declared_seal_numbers == second_seals
    edited = AuditEvent.objects.get(action="submission.updated")
    assert edited.before["declared_seal_numbers"] == first_seals
    assert edited.after["declared_seal_numbers"] == second_seals
    detail = reverse("client_commercial:submission-detail", args=[sub.pk])
    assert second_seals.encode() in client.get(detail).content

    portal_v1 = reverse("client_commercial:submission-custody-sheet", args=[sub.pk, 1])
    events = AuditEvent.objects.count()
    assert client.get(portal_v1).content == first_pdf
    returned = render_sheet.call_args.args[0]
    assert returned.pk == first.pk and returned.data["coc_reference"] == "COC-2026-0412"
    assert returned.data["declared_seal_numbers"] == first_seals
    assert returned.data["samples"][0]["device_position"] == POSITION
    assert sub.status == "returned"
    initial_revision = sub.revision
    sub.refresh_from_db()
    assert sub.status == "returned" and sub.revision == initial_revision
    assert AuditEvent.objects.count() == events
    assert not Order.objects.exists()

    submissions.save_sample(
        actor=lab["a"]["user"],
        submission_id=sub.pk,
        sample_id=sample.pk,
        expected_revision=current(sub),
        tests=[lab["tests"]["lead"]],
        containers=CONTAINERS,
        **sample_data(lab, collected_at=collected_at, collection_location="Corrected location"),
    )
    sub = submit(lab, sub)
    second = sub.snapshots.get(number=2)
    portal_v2 = reverse("client_commercial:submission-custody-sheet", args=[sub.pk, 2])
    portal_detail = client.get(detail)
    assert portal_v1.encode() in portal_detail.content
    assert portal_v2.encode() in portal_detail.content
    assert client.get(portal_v1).content == first_pdf
    render_sheet.assert_called_once()
    assert client.get(portal_v2).content == second_pdf
    rendered = render_sheet.call_args.args[0]
    assert rendered.pk == second.pk and rendered.data["declared_seal_numbers"] == second_seals
    assert "device_position" not in rendered.data["samples"][0]
    no_version = reverse("client_commercial:submission-custody-sheet", args=[sub.pk, 3])
    assert client.get(no_version).status_code == 404

    client.force_login(lab["custodian"])
    staff_v1 = reverse("commercial:submission-custody-sheet", args=[sub.pk, 1])
    staff_v2 = reverse("commercial:submission-custody-sheet", args=[sub.pk, 2])
    staff_detail = reverse("commercial:submission-detail", args=[sub.pk])
    page_v1 = client.get(staff_detail, {"s": 1}).content
    page_v2 = client.get(staff_detail).content
    assert staff_v1.encode() in page_v1 and staff_v2.encode() in page_v2
    assert first_seals.encode() in page_v1 and second_seals.encode() not in page_v1
    assert second_seals.encode() in page_v2 and first_seals.encode() not in page_v2
    assert client.get(staff_v1).content == first_pdf

    sub = submissions.accept_submission(
        actor=lab["custodian"], submission_id=sub.pk, snapshot_number=2
    )
    assert client.get(staff_v2).content == second_pdf
    sub = submissions.cancel_expected_submission(
        actor=lab["custodian"],
        submission_id=sub.pk,
        expected_revision=sub.revision,
        reason="Shipment did not arrive",
    )
    events = AuditEvent.objects.count()
    frozen = list(sub.snapshots.values())
    order = list(Order.objects.filter(pk=sub.order_id).values())
    assert client.get(staff_v2).content == second_pdf
    client.force_login(lab["a"]["user"])
    assert client.get(portal_v2).content == second_pdf
    assert render_sheet.call_count == 2
    assert dict(CustodySheetFile.objects.values_list("snapshot_id", "content")) == {
        first.pk: first_pdf,
        second.pk: second_pdf,
    }
    sub.refresh_from_db()
    assert sub.status == "cancelled"
    assert list(sub.snapshots.values()) == frozen
    assert list(Order.objects.values()) == order
    assert AuditEvent.objects.count() == events
    assert not Sample.objects.exists() and not CustodyEvent.objects.exists()


def test_custody_render_failures_explain_how_to_continue(client, lab, render_sheet):
    sub = draft(lab)
    add_sample(lab, sub)
    sub = submit(lab, sub)
    client.force_login(lab["custodian"])
    url = reverse("commercial:submission-custody-sheet", args=[sub.pk, 1])
    render_sheet.side_effect = [
        custody_pdf.CustodySheetTooLarge(custody_pdf.TOO_LARGE),
        custody_pdf.CustodySheetRenderError("synthetic failure"),
        b"%PDF-test",
    ]
    events = AuditEvent.objects.count()

    oversized = client.get(url)
    assert oversized.status_code == 422
    assert b"Contact the laboratory to arrange a paper chain of custody." in oversized.content
    assert "Content-Disposition" not in oversized.headers
    assert not CustodySheetFile.objects.exists()

    failed = client.get(url)
    assert failed.status_code == 503
    assert "Content-Disposition" not in failed.headers
    assert failed["Cache-Control"] == "private, no-store"
    assert b"Try again or contact the laboratory." in failed.content
    assert b"synthetic failure" not in failed.content
    assert not CustodySheetFile.objects.exists()
    assert client.get(url).content == b"%PDF-test"
    assert bytes(CustodySheetFile.objects.get().content) == b"%PDF-test"
    assert AuditEvent.objects.count() == events


def test_corrupt_sheet_fails_closed_without_rendering_a_replacement(client, lab, render_sheet):
    sub = draft(lab)
    add_sample(lab, sub)
    sub = submit(lab, sub)
    content = b"%PDF-corrupt"
    digest = hashlib.sha256(b"%PDF-original").hexdigest()
    stored = CustodySheetFile.objects.create(
        snapshot=sub.snapshots.get(number=1), content=content, sha256=digest
    )
    client.force_login(lab["custodian"])
    url = reverse("commercial:submission-custody-sheet", args=[sub.pk, 1])

    response = client.get(url)
    assert response.status_code == 500
    assert response.content.decode() == custody_pdf.INTEGRITY_FAILED
    assert response["Cache-Control"] == "private, no-store"
    assert response["X-Content-Type-Options"] == "nosniff"
    assert "Content-Disposition" not in response.headers
    assert client.head(url).status_code == 500
    render_sheet.assert_not_called()
    stored.refresh_from_db()
    assert bytes(stored.content) == content and stored.sha256 == digest


@pytest.mark.django_db(transaction=True)
def test_concurrent_first_downloads_share_one_saved_sheet(lab, render_sheet):
    sub = draft(lab)
    add_sample(lab, sub)
    sub = submit(lab, sub)
    arrivals = Barrier(2)
    variants = [b"%PDF-first-concurrent-render", b"%PDF-second-concurrent-render"]
    render_sheet.side_effect = lambda _: variants[arrivals.wait(timeout=10)]

    def download(user, namespace):
        try:
            client = Client()
            client.force_login(user)
            url = reverse(f"{namespace}:submission-custody-sheet", args=[sub.pk, 1])
            response = client.get(url)
            return response.status_code, response.content
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        staff = pool.submit(download, lab["custodian"], "commercial")
        portal = pool.submit(download, lab["a"]["user"], "client_commercial")
        staff_status, staff_content = staff.result(timeout=20)
        portal_status, portal_content = portal.result(timeout=20)

    assert staff_status == portal_status == 200
    stored = CustodySheetFile.objects.get(snapshot=sub.snapshots.get(number=1))
    assert staff_content == portal_content == bytes(stored.content)
    assert staff_content in variants
    assert stored.sha256 == hashlib.sha256(staff_content).hexdigest()
    assert render_sheet.call_count == 2


def test_staff_snapshot_shows_frozen_site_times_with_both_offsets(client, lab):
    sub = draft(lab)
    sample = add_sample(lab, sub, collection_type="composite", collected_at=None)
    actor = lab["a"]["user"]
    device = field_devices.register_device(actor=actor, browser_id=uuid4(), name="Field tablet")
    field_devices.record_collection(
        actor=actor,
        browser_id=device.browser_id,
        submission_id=sub.pk,
        sample_id=sample.pk,
        expected_revision=current(sub),
        collection_started_at=datetime(2025, 11, 2, 5, 50, tzinfo=UTC),
        collected_at=datetime(2025, 11, 2, 6, 10, tzinfo=UTC),
        collector_name="Casey Example",
        collection_location="Outfall 001",
        time_zone="America/New_York",
    )
    with timezone.override("America/Chicago"):
        sub = submit(lab, sub)

    client.force_login(lab["custodian"])
    with timezone.override("America/Los_Angeles"):
        response = client.get(reverse("commercial:submission-detail", args=[sub.pk]))
    assertContains(
        response,
        """<td class="vr-nowrap">
          2025-11-02 01:50 UTC-04:00 →<br>
          2025-11-02 01:10 UTC-05:00
          <div class="vr-muted small">America/New_York</div>
        </td>""",
        html=True,
    )


def test_staff_snapshot_shows_legacy_collection_labels_as_recorded():
    legacy = {
        "client_sample_id": "LEGACY-01",
        "matrix": "water",
        "collection_type": "composite",
        "collection_started_at": "2025-11-02 01:50 EDT",
        "collected_at": {"display": "2025-11-02 01:10 EST"},
    }
    html = render_to_string("commercial/_snapshot.html", {"data": {"samples": [legacy]}})
    assertInHTML('<td class="vr-nowrap">2025-11-02 01:50 EDT →<br>2025-11-02 01:10 EST</td>', html)
