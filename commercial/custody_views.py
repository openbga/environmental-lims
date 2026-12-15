"""Authorized paper downloads for field collection and custody."""

import logging
from functools import partial

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Func, IntegerField, Sum
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_safe

from receipt import labels as receipt_labels

from . import custody_pdf, field_custody, labels, submissions
from .models import FieldCustodyFile, Submission, SubmissionSnapshot
from .permissions import INTAKE_ROLES, client_required, staff_role_required

log = logging.getLogger(__name__)


def _download_error(message, status):
    return HttpResponse(
        message,
        status=status,
        content_type="text/plain",
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


def _pdf_download(submission_id, filename, read_pdf):
    try:
        pdf = read_pdf()
    except custody_pdf.CustodySheetTooLarge:
        return _download_error(custody_pdf.TOO_LARGE, 422)
    except custody_pdf.CustodySheetRenderError:
        log.error("Custody document rendering failed for submission %s", submission_id)
        return _download_error(custody_pdf.RENDER_FAILED, 503)
    except custody_pdf.CustodySheetIntegrityError as exc:
        log.error("Stored custody PDF integrity failure for submission %s", submission_id)
        return _download_error(str(exc), 500)
    return _pdf_attachment(pdf, filename)


def _pdf_attachment(pdf, filename):
    response = HttpResponse(pdf, content_type="application/pdf")
    response["Content-Disposition"] = content_disposition_header(True, filename)
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _download(request, pk, number, **scope):
    snapshot = get_object_or_404(
        SubmissionSnapshot.objects.exclude(submission__status=Submission.Status.DRAFT),
        submission_id=pk,
        number=number,
        **scope,
    )
    return _pdf_download(
        pk,
        f"{snapshot.data['number']}-v{snapshot.number}-paper-custody.pdf",
        partial(custody_pdf.custody_sheet_bytes, snapshot, persist=request.method == "GET"),
    )


def _field_record(request, pk, number, copy_id, **scope):
    snapshot = get_object_or_404(
        SubmissionSnapshot.objects.select_related("submission"),
        outcome=SubmissionSnapshot.Outcome.ACCEPTED,
        submission_id=pk,
        number=number,
        **scope,
    )
    suffix = f"-{copy_id}" if copy_id else ""
    try:
        return _pdf_download(
            pk,
            f"{snapshot.data['number']}-v{number}-field-custody{suffix}.pdf",
            partial(
                field_custody.record_bytes,
                snapshot,
                persist=request.method == "GET",
                copy_id=copy_id,
            ),
        )
    except FieldCustodyFile.DoesNotExist as exc:
        raise Http404 from exc


@staff_role_required(*INTAKE_ROLES)
@require_safe
def staff_field_record(request, pk, number, copy_id=None):
    return _field_record(request, pk, number, copy_id)


@client_required
@require_safe
def client_field_record(request, pk, number, copy_id=None):
    return _field_record(request, pk, number, copy_id, submission__client_id=request.user.client_id)


def _byte_length(field):
    return Func(field, function="pg_catalog.octet_length", output_field=IntegerField())


def _draft_too_large(submission):
    # Notes are unbounded text fields. Count bytes and manifest rows in PostgreSQL
    # before fetching them into the web process, with the parent still locked.
    samples = submission.samples
    sizes = samples.aggregate(
        count=Count("pk"), note_bytes=Sum(_byte_length("field_notes"), default=0)
    )
    if not sizes["count"]:
        raise Http404("Add a sample before downloading a field worksheet.")
    if sizes["note_bytes"] + submission.instruction_bytes > custody_pdf.MAX_NOTE_BYTES:
        return True
    # Calculate the two counts separately to avoid multiplying tests by containers.
    tests = samples.aggregate(count=Count("tests"))["count"]
    containers = samples.aggregate(count=Count("containers"))["count"]
    return tests + containers > custody_pdf.MAX_MANIFEST_ITEMS


@client_required
@require_safe
def draft_worksheet(request, pk, revision):
    # Sample and shipment edits take the same parent lock. Release it before PDF layout.
    with transaction.atomic():
        submission = get_object_or_404(
            Submission.objects.select_for_update()
            .defer("special_instructions")
            .annotate(instruction_bytes=_byte_length("special_instructions")),
            pk=pk,
            client_id=request.user.client_id,
            status__in=submissions.EDITABLE,
        )
        if submission.revision != revision:
            return _download_error(
                "This shipment changed. Reload the submission to download its current worksheet.",
                409,
            )
        if _draft_too_large(submission):
            return _download_error(custody_pdf.TOO_LARGE, 422)
        data = submissions.declaration_data(submission)
    return _pdf_download(
        pk,
        f"{data['number']}-draft-r{revision}-field-worksheet.pdf",
        partial(custody_pdf.render_draft_worksheet, data, revision=revision),
    )


@client_required
@require_safe
def draft_labels(request, pk, revision):
    # Freeze the label rows under the same parent lock as the draft edits.
    with transaction.atomic():
        submission = get_object_or_404(
            Submission.objects.select_for_update().only("number", "revision"),
            pk=pk,
            client_id=request.user.client_id,
            status__in=submissions.EDITABLE,
        )
        if submission.revision != revision:
            return _download_error(
                "This shipment changed. Reload the submission to download its current labels.",
                409,
            )
        quantity = submission.samples.aggregate(total=Sum("containers__quantity", default=0))[
            "total"
        ]
        if not quantity:
            return _download_error("Declare a container before downloading labels.", 404)
        if quantity > receipt_labels.MAX_LABELS:
            return _download_error(
                f"Print at most {receipt_labels.MAX_LABELS} labels at a time. "
                "Ask the laboratory for help printing labels for this shipment.",
                422,
            )
        rows = labels.planned_labels(submission, draft_revision=revision)
    try:
        pdf = receipt_labels.render_label_pdf(rows)
    except ValidationError as exc:
        return _download_error(" ".join(exc.messages), 422)
    except Exception:
        log.error("Planned bottle label rendering failed for submission %s", pk)
        return _download_error("Could not create the labels. Try again in a moment.", 503)
    return _pdf_attachment(pdf, f"{submission.number}-draft-r{revision}-planned-labels.pdf")


@staff_role_required(*INTAKE_ROLES)
@require_safe
def staff_download(request, pk, number):
    return _download(request, pk, number)


@client_required
@require_safe
def client_download(request, pk, number):
    return _download(request, pk, number, submission__client_id=request.user.client_id)
