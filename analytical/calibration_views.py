"""Staff pages for immutable instrument-reported calibration records."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import F
from django.http import Http404, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse

from core.models import AuditEvent

from . import calibration, calibration_fit, selectors, services
from .calibration_forms import CalibrationFitForm, CalibrationForm
from .forms import add_service_errors
from .models import Batch, RunCalibration
from .qc import FAIL
from .views import _grid, _paginate, _render, _staff


@login_required
def calibration_create(request, pk):
    _staff(request)
    services.require_role(request.user, services.ANALYST)
    batch = get_object_or_404(Batch.objects.select_related("method"), pk=pk)
    if batch.kind != "analytical":
        raise Http404
    form = CalibrationForm(request.POST if request.method == "POST" else None, batch=batch)
    if request.method == "POST" and form.is_valid():
        try:
            curve = calibration.record_calibration(
                actor=request.user, batch_id=batch.pk, **form.cleaned_data
            )
        except ValidationError as exc:
            if hasattr(exc, "error_dict") and "definition" in exc.error_dict:
                errors = dict(exc.error_dict)
                errors["definition_id"] = errors.pop("definition")
                exc = ValidationError(errors)
            add_service_errors(form, exc)
        else:
            messages.success(
                request, "Recorded calibration evidence. The record is kept unchanged."
            )
            return redirect("analytical:calibration-detail", pk=curve.pk)
    batch_url = reverse("analytical:batch-detail", args=[batch.pk])
    return _render(
        request,
        "form.html",
        {
            "page_title": "Record calibration",
            "form": form,
            "crumbs": [
                ("Batches & QC", reverse("analytical:batch-list")),
                (batch.number, batch_url),
                ("Record calibration", None),
            ],
            "cancel_url": batch_url,
            "submit_label": "Record calibration",
            "config_note": "Record the evidence supplied by the instrument. After recording it, "
            "you can inspect the points in the read-only Calibration fit worksheet. "
            "To correct the evidence, record a new calibration reference.",
        },
    )


def _revision_filter_url(request, **filters):
    params = request.GET.copy()
    params.pop("page", None)
    for key, value in filters.items():
        if value:
            params[key] = value
        else:
            params.pop(key, None)
    query = f"?{params.urlencode()}" if params else ""
    return f"{request.path}{query}#result-revisions"


@login_required
def calibration_detail(request, pk):
    _staff(request)
    if request.method not in ("GET", "HEAD"):
        return HttpResponseNotAllowed(["GET", "HEAD"])
    curve = get_object_or_404(RunCalibration.objects.select_related("batch", "created_by"), pk=pk)
    revisions = (
        curve.revisions.select_related("result__requested_test__sample")
        .annotate(verification_is_current=F("calibration_verification__is_current"))
        .order_by("-entered_at", "-pk")
    )
    verification = request.GET.get("verification", "")
    recovery = request.GET.get("recovery", "")
    superseded_only = verification == "superseded"
    failed_recovery_only = recovery == FAIL
    invalid_revision_filter = verification not in ("", "superseded") or recovery not in ("", FAIL)
    if invalid_revision_filter:
        revisions = revisions.none()
    else:
        if superseded_only:
            revisions = revisions.filter(verification_is_current=False)
        if failed_recovery_only:
            revisions = selectors.with_failed_verification_recovery(revisions)

    page = _paginate(_grid(request), revisions)
    recoveries = selectors.recorded_verification_recoveries(page)
    for revision in page:
        revision.recorded_recovery = recoveries.get(revision.calibration_verification_id)

    no_results_title = None
    if superseded_only and not failed_recovery_only:
        no_results_title = "No revisions with superseded observations"
    elif failed_recovery_only and not superseded_only:
        no_results_title = "No revisions with failed recovery"

    events = AuditEvent.objects.filter(
        object_type="analytical.runcalibration", object_id=str(curve.pk)
    ).select_related("actor")
    fit_data = None
    if any(field in request.GET for field in CalibrationFitForm.base_fields):
        fit_data = request.GET.copy()
        fit_data.setdefault("model", "linear")  # Weighting-only worksheet links used a line.
    fit_form = CalibrationFitForm(fit_data)
    fit = None
    fit_model = None
    fit_weighting_label = None
    fit_errors = []
    if fit_form.is_bound and fit_form.is_valid():
        model = fit_form.cleaned_data["model"]
        weighting = fit_form.cleaned_data["weighting"]
        try:
            fit = calibration_fit.calculate_fit(
                curve.points,
                weighting,
                model,
                max_error=fit_form.cleaned_data["max_error"],
                lowest_max_error=fit_form.cleaned_data["lowest_max_error"],
            )
        except ValidationError as exc:
            fit_errors = exc.messages
        else:
            fit_model = model
            fit_weighting_label = dict(fit_form.fields["weighting"].choices)[weighting]
    return _render(
        request,
        "calibration_detail.html",
        {
            "page_title": curve.reference,
            "curve": curve,
            "fit_form": fit_form,
            "fit": fit,
            "fit_model": fit_model,
            "fit_errors": fit_errors,
            "fit_weighting_label": fit_weighting_label,
            "show_error_limits": fit is not None and fit_form.cleaned_data["max_error"] is not None,
            "points": fit["rows"] if fit else curve.points,
            "page_obj": page,
            "verification": verification,
            "recovery": recovery,
            "superseded_only": superseded_only,
            "failed_recovery_only": failed_recovery_only,
            "revision_filters_active": superseded_only or failed_recovery_only,
            "invalid_revision_filter": invalid_revision_filter,
            "no_results_title": no_results_title,
            "verification_filter_url": _revision_filter_url(
                request, verification=None if superseded_only else "superseded"
            ),
            "recovery_filter_url": _revision_filter_url(
                request, recovery=None if failed_recovery_only else FAIL
            ),
            "clear_revision_filters_url": _revision_filter_url(
                request, verification=None, recovery=None
            ),
            "events": events,
        },
    )
