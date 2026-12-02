from datetime import UTC, datetime
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from pytest_django.asserts import assertContains, assertInHTML

from commercial import custody_pdf, field_devices, submissions
from core.models import AuditEvent
from receipt.models import CustodyEvent, Order, Sample

from .conftest import make_user
from .test_submissions import add_sample, current, draft, submit

pytestmark = pytest.mark.django_db


@pytest.fixture
def render_sheet(monkeypatch):
    render = Mock(return_value=b"%PDF-test")
    monkeypatch.setattr(custody_pdf, "render_custody_sheet", render)
    return render


def test_only_intake_staff_and_owning_client_can_download(client, lab, render_sheet):
    sub = draft(lab)
    add_sample(lab, sub)
    urls = {
        namespace: reverse(f"{namespace}:submission-custody-sheet", args=[sub.pk, 1])
        for namespace in ("commercial", "client_commercial")
    }
    for url in urls.values():
        assert client.get(url).status_code == 302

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
    render_sheet.assert_not_called()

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
    assert render_sheet.call_count == 4


def test_download_targets_exact_frozen_version_and_keeps_history(client, lab, render_sheet):
    first_seals, second_seals = "0007-a / 00Bb#08", "0008-c / 00Dd#09"
    sub = draft(lab, declared_seal_numbers=first_seals)
    add_sample(lab, sub)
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
    assert client.get(portal_v1).status_code == 200
    returned = render_sheet.call_args.args[0]
    assert returned.pk == first.pk and returned.data["coc_reference"] == "COC-2026-0412"
    assert returned.data["declared_seal_numbers"] == first_seals
    assert sub.status == "returned"
    initial_revision = sub.revision
    sub.refresh_from_db()
    assert sub.status == "returned" and sub.revision == initial_revision
    assert AuditEvent.objects.count() == events
    assert not Order.objects.exists()

    sub = submit(lab, sub)
    second = sub.snapshots.get(number=2)
    portal_v2 = reverse("client_commercial:submission-custody-sheet", args=[sub.pk, 2])
    portal_detail = client.get(detail)
    assert portal_v1.encode() in portal_detail.content
    assert portal_v2.encode() in portal_detail.content
    assert client.get(portal_v1).status_code == 200
    rendered = render_sheet.call_args.args[0]
    assert rendered.pk == first.pk and rendered.data["declared_seal_numbers"] == first_seals
    assert client.get(portal_v2).status_code == 200
    rendered = render_sheet.call_args.args[0]
    assert rendered.pk == second.pk and rendered.data["declared_seal_numbers"] == second_seals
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
    assert client.get(staff_v1).status_code == 200
    assert render_sheet.call_args.args[0].pk == first.pk

    sub = submissions.accept_submission(
        actor=lab["custodian"], submission_id=sub.pk, snapshot_number=2
    )
    assert client.get(staff_v2).status_code == 200
    sub = submissions.cancel_expected_submission(
        actor=lab["custodian"],
        submission_id=sub.pk,
        expected_revision=sub.revision,
        reason="Shipment did not arrive",
    )
    events = AuditEvent.objects.count()
    frozen = list(sub.snapshots.values())
    order = list(Order.objects.filter(pk=sub.order_id).values())
    assert client.get(staff_v2).status_code == 200
    client.force_login(lab["a"]["user"])
    assert client.get(portal_v2).status_code == 200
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

    failed = client.get(url)
    assert failed.status_code == 503
    assert "Content-Disposition" not in failed.headers
    assert failed["Cache-Control"] == "private, no-store"
    assert b"Try again or contact the laboratory." in failed.content
    assert b"synthetic failure" not in failed.content
    assert client.get(url).content == b"%PDF-test"
    assert AuditEvent.objects.count() == events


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
