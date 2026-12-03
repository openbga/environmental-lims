"""Authorized downloads of frozen client submissions for handwritten custody."""

import logging

from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_safe

from . import custody_pdf
from .models import Submission, SubmissionSnapshot
from .permissions import INTAKE_ROLES, client_required, staff_role_required

log = logging.getLogger(__name__)


def _download(request, pk, number, **scope):
    snapshot = get_object_or_404(
        SubmissionSnapshot.objects.exclude(submission__status=Submission.Status.DRAFT),
        submission_id=pk,
        number=number,
        **scope,
    )
    try:
        pdf = custody_pdf.custody_sheet_bytes(snapshot, persist=request.method == "GET")
    except custody_pdf.CustodySheetTooLarge:
        response = HttpResponse(custody_pdf.TOO_LARGE, status=422, content_type="text/plain")
    except custody_pdf.CustodySheetRenderError:
        log.error("Paper custody sheet rendering failed for submission snapshot %s", snapshot.pk)
        response = HttpResponse(custody_pdf.RENDER_FAILED, status=503, content_type="text/plain")
    except custody_pdf.CustodySheetIntegrityError as exc:
        log.error(
            "Stored paper custody sheet hash mismatch for submission snapshot %s", snapshot.pk
        )
        response = HttpResponse(str(exc), status=500, content_type="text/plain")
    else:
        response = HttpResponse(pdf, content_type="application/pdf")
        filename = f"{snapshot.data['number']}-v{snapshot.number}-paper-custody.pdf"
        response["Content-Disposition"] = content_disposition_header(True, filename)
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@staff_role_required(*INTAKE_ROLES)
@require_safe
def staff_download(request, pk, number):
    return _download(request, pk, number)


@client_required
@require_safe
def client_download(request, pk, number):
    return _download(request, pk, number, submission__client_id=request.user.client_id)
