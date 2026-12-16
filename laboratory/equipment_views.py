"""Equipment register, calibration and maintenance events."""

from datetime import date

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from accounts.roles import has_role
from core.due import due_state
from core.grids import PageSizeForm

from . import calibration, storage_temperatures
from . import equipment as service
from .forms import (
    AcceptCalibrationForm,
    CloseReviewForm,
    EquipmentEventForm,
    EquipmentFilter,
    EquipmentForm,
    ReviewDecisionForm,
    StatusForm,
    StorageReadingForm,
    UseCheckSettingForm,
    apply_errors,
)
from .lists import grid_response
from .models import (
    Equipment,
    EquipmentEvent,
    EquipmentSetting,
    FailureReview,
    FailureReviewItem,
)
from .permissions import (
    ACCEPTANCE_ROLES,
    EQUIPMENT_MANAGER_ROLES,
    EQUIPMENT_ROLES,
    SETTING_ROLES,
    STAFF_ROLES,
    STORAGE_READING_ROLES,
    staff_role_required,
)
from .selectors import equipment_due, equipment_with_due, history
from .views import form_page, role_flags

COLUMNS = {
    "asset": "asset_id",
    "name": "name",
    "type": "equipment_type",
    "location": "location",
    "status": "status",
    "calibration_due": "calibration_due",
    "maintenance_due": "maintenance_due",
}


def _crumbs(*items):
    return [("Equipment", reverse("laboratory:equipment-list")), *items]


@staff_role_required(*STAFF_ROLES)
def equipment_list(request):
    today = timezone.localdate()

    def refine(queryset, cleaned):
        if cleaned.get("status"):
            queryset = queryset.filter(status=cleaned["status"])
        if cleaned.get("equipment_type"):
            queryset = queryset.filter(equipment_type__icontains=cleaned["equipment_type"])
        if cleaned.get("location"):
            queryset = queryset.filter(location__icontains=cleaned["location"])
        if cleaned.get("due"):
            queryset = equipment_due(
                queryset, cleaned["due"], today, cleaned.get("days") or 30, request.user
            )
        if temperature_state := cleaned.get("temperature_state"):
            queryset = storage_temperatures.storage_units(queryset)
            if temperature_state == "outside":
                queryset = queryset.filter(last_temperature_outside=True)
        return queryset

    return grid_response(
        request,
        queryset=storage_temperatures.with_latest_reading(equipment_with_due()),
        columns=COLUMNS,
        default_sort="asset",
        form_class=EquipmentFilter,
        search_fields=(
            "asset_id",
            "name",
            "manufacturer",
            "model",
            "serial_number",
            "equipment_type",
        ),
        refine=refine,
        template="laboratory/equipment_list.html",
        inline=("status", "due", "days"),
        more=("equipment_type", "location", "temperature_state"),
        title="Equipment",
        extra={
            "today": today,
            "use_checks_on": EquipmentSetting.current().use_checks,
            "accept_count": calibration.acceptable_by(request.user)
            .values("equipment_id")
            .distinct()
            .count(),
            **role_flags(request.user),
        },
    )


USE_CHECKS_SHOWN = 50
URGENCY = {"overdue": 0, "soon": 1, "ok": 2, "none": 3}


def most_urgent_event(equipment):
    """The event kind the header's one primary records: the more urgent of calibration and
    maintenance by due state (overdue, then due soon), the earlier due date on a tie, and
    calibration when neither is more urgent."""

    def rank(due):
        kind, _ = due_state(due)
        return (URGENCY[kind], due or date.max)

    calibration, maintenance = rank(equipment.calibration_due), rank(equipment.maintenance_due)
    return "maintenance" if maintenance < calibration else "calibration"


@staff_role_required(*STAFF_ROLES)
def equipment_detail(request, pk):
    equipment = get_object_or_404(
        storage_temperatures.with_latest_reading(equipment_with_due()), pk=pk
    )
    storage_readings = None
    if equipment.storage_temperature_min is not None or equipment.last_temperature_at is not None:
        sizes = PageSizeForm(request.GET)
        size = sizes.cleaned_data.get("per_page") if sizes.is_valid() else None
        readings = equipment.storage_readings.select_related(
            "calibration", "recorded_by", "corrects", "corrected_by"
        )
        storage_readings = Paginator(readings, size or 25).get_page(request.GET.get("reading_page"))
    events = list(
        equipment.events.select_related(
            "performed_by", "recorded_by", "corrects", "corrected_by", "acceptance"
        )[:200]
    )
    checks = equipment.batch_use_checks.select_related("batch", "checked_by")
    return render(
        request,
        "laboratory/equipment_detail.html",
        {
            "page_title": equipment.asset_id,
            "equipment": equipment,
            "storage_readings": storage_readings,
            "show_storage_temperatures": storage_readings is not None,
            "can_record_storage": has_role(request.user, *STORAGE_READING_ROLES),
            "acceptable_ids": set(
                calibration.acceptable_by(request.user)
                .filter(equipment=equipment)
                .values_list("pk", flat=True)
            ),
            "reviews": [
                (review, *calibration.review_state(review))
                for review in equipment.failure_reviews.select_related("failed_event")[:50]
            ],
            "return_blockers": (
                calibration.return_blockers(equipment)
                if equipment.status != Equipment.Status.IN_SERVICE
                else []
            ),
            "use_checks": list(checks[:USE_CHECKS_SHOWN]),
            "use_check_count": checks.count(),
            "use_checks_on": EquipmentSetting.current().use_checks,
            "primary_event": most_urgent_event(equipment),
            "thermometer": thermometer_state(equipment) if equipment.is_thermometer else None,
            "events": events,
            "nonconformances": equipment.nonconformances.order_by("-pk")[:20],
            "history": history(equipment)[:50],
            **role_flags(request.user),
        },
    )


def thermometer_state(equipment):
    """What a receipt with this thermometer applies now: the calibration whose correction
    applies, or why none does."""
    applied = calibration.thermometer_correction(equipment)
    if applied is not None:
        return {"calibration": applied, "reason": ""}
    counted = calibration.latest_counted_calibration(equipment)
    if counted is None:
        reason = "No accepted calibration."
    elif counted.outcome != EquipmentEvent.Outcome.ACCEPTABLE:
        reason = "The calibration that counts failed."
    else:
        reason = "The calibration that counts carries no correction."
    pending = calibration.pending_calibration(equipment)
    if pending is not None and pending.temperature_correction is not None:
        reason += " A newer calibration with a correction awaits acceptance."
    return {"calibration": None, "reason": reason}


@staff_role_required(*EQUIPMENT_MANAGER_ROLES)
@require_http_methods(["GET", "POST"])
def equipment_edit(request, pk=None):
    equipment = get_object_or_404(Equipment, pk=pk) if pk else None
    form = EquipmentForm(request.POST or None, equipment=equipment)
    if request.method == "POST" and form.is_valid():
        data = dict(form.cleaned_data)
        reason = data.pop("reason", "")
        revision = data.pop("expected_revision", None)
        try:
            saved = service.save_equipment(
                actor=request.user,
                equipment_id=equipment.pk if equipment else None,
                expected_revision=revision,
                reason=reason,
                **data,
            )
        except ValidationError as exc:
            apply_errors(form, exc)
        else:
            messages.success(request, f"Saved {saved.asset_id}.")
            return redirect("laboratory:equipment-detail", pk=saved.pk)
    back = (
        reverse("laboratory:equipment-detail", kwargs={"pk": equipment.pk})
        if equipment
        else reverse("laboratory:equipment-list")
    )
    return form_page(
        request,
        form,
        title=f"Edit {equipment.asset_id}" if equipment else "New equipment",
        cancel_url=back,
        submit="Save changes" if equipment else "Create equipment",
        crumbs=_crumbs(
            *(
                [(equipment.asset_id, back), (f"Edit {equipment.asset_id}", None)]
                if equipment
                else [("New equipment", None)]
            )
        ),
        status=422 if request.method == "POST" and form.errors else 200,
    )


@staff_role_required(*EQUIPMENT_MANAGER_ROLES)
@require_http_methods(["GET", "POST"])
def equipment_status(request, pk):
    equipment = get_object_or_404(Equipment, pk=pk)
    form = StatusForm(request.POST or None, equipment=equipment)
    if request.method == "POST" and form.is_valid():
        try:
            service.set_status(actor=request.user, equipment_id=equipment.pk, **form.cleaned_data)
        except ValidationError as exc:
            apply_errors(form, exc)
        else:
            messages.success(request, "Status changed.")
            return redirect("laboratory:equipment-detail", pk=equipment.pk)
    return form_page(
        request,
        form,
        title="Change status",
        cancel_url=reverse("laboratory:equipment-detail", kwargs={"pk": equipment.pk}),
        submit="Change status",
        crumbs=_crumbs(
            (
                equipment.asset_id,
                reverse("laboratory:equipment-detail", kwargs={"pk": equipment.pk}),
            ),
            ("Change status", None),
        ),
        notes=[
            "Status history is kept. Retired equipment takes no new events.",
            *(
                [
                    "Returning this equipment to service is not possible yet. "
                    + " ".join(calibration.return_blockers(equipment))
                ]
                if equipment.status != Equipment.Status.IN_SERVICE
                and calibration.return_blockers(equipment)
                else []
            ),
        ],
        status=422 if request.method == "POST" and form.errors else 200,
    )


@staff_role_required(*STORAGE_READING_ROLES)
@require_http_methods(["GET", "POST"])
def storage_reading_edit(request, pk, reading_pk=None):
    equipment = get_object_or_404(Equipment, pk=pk)
    corrects = get_object_or_404(equipment.storage_readings, pk=reading_pk) if reading_pk else None
    detail = _detail_url(equipment)
    if request.method == "GET":
        if equipment.status == Equipment.Status.RETIRED or (
            corrects is None and equipment.storage_temperature_min is None
        ):
            messages.error(
                request, "A new reading needs a range and equipment that is not retired."
            )
            return redirect(detail)
        if corrects and hasattr(corrects, "corrected_by"):
            messages.error(
                request, "This reading was already corrected. Open the latest correction."
            )
            return redirect(detail)
    form = StorageReadingForm(request.POST if request.method == "POST" else None, corrects=corrects)
    if request.method == "POST" and form.is_valid():
        try:
            storage_temperatures.record_reading(
                actor=request.user,
                equipment_id=equipment.pk,
                corrects_id=corrects.pk if corrects else None,
                **form.cleaned_data,
            )
        except ValidationError as exc:
            apply_errors(form, exc)
        else:
            messages.success(
                request, "Correction recorded." if corrects else "Temperature recorded."
            )
            return redirect(detail)
    title = "Correct temperature reading" if corrects else "Record temperature"
    return form_page(
        request,
        form,
        title=title,
        cancel_url=f"{detail}#storage-temperatures",
        submit=title,
        crumbs=_crumbs((equipment.asset_id, detail), (title, None)),
        notes=["The original stays in the history with its range and thermometer evidence."]
        if corrects
        else (),
        status=422 if request.method == "POST" and form.errors else 200,
    )


@staff_role_required(*EQUIPMENT_ROLES)
@require_http_methods(["GET", "POST"])
def event_edit(request, pk, event_pk=None):
    """Record a calibration/maintenance event, or (with event_pk) a correction of an earlier one."""
    equipment = get_object_or_404(Equipment, pk=pk)
    corrects = (
        get_object_or_404(EquipmentEvent, pk=event_pk, equipment=equipment) if event_pk else None
    )
    form = EquipmentEventForm(
        request.POST or None,
        request.FILES or None,
        corrects=corrects,
        kind=request.GET.get("kind"),
        equipment=equipment,
    )
    detail = reverse("laboratory:equipment-detail", kwargs={"pk": equipment.pk})
    if corrects and hasattr(corrects, "corrected_by"):
        messages.error(request, "This event was already corrected. Correct the newer record.")
        return redirect(detail)
    if request.method == "POST" and form.is_valid():
        data = dict(form.cleaned_data)
        data["kind"] = corrects.kind if corrects else data["kind"]
        try:
            event = service.record_equipment_event(
                actor=request.user,
                equipment_id=equipment.pk,
                corrects_id=corrects.pk if corrects else None,
                **data,
            )
        except ValidationError as exc:
            apply_errors(form, exc)
        else:
            messages.success(request, "Correction recorded." if corrects else "Event recorded.")
            if event.outcome == EquipmentEvent.Outcome.NOT_ACCEPTABLE:
                messages.warning(
                    request,
                    "Outcome not acceptable. Consider opening a nonconformance for this asset.",
                )
            return redirect(detail)
    title = (
        "Correct event"
        if corrects
        else {"calibration": "Record calibration", "maintenance": "Record maintenance"}.get(
            request.GET.get("kind"), "Record event"
        )
    )
    return form_page(
        request,
        form,
        title=title,
        cancel_url=detail,
        submit=title,
        crumbs=_crumbs((equipment.asset_id, detail), (title, None)),
        notes=[
            "The earlier record stays in the history and is marked as corrected."
            if corrects
            else "The next due date is the lab's decision. This system does not suggest intervals."
        ],
        status=422 if request.method == "POST" and form.errors else 200,
    )


@staff_role_required(*SETTING_ROLES)
@require_http_methods(["GET", "POST"])
def use_check_setting(request):
    """Turn the batch equipment use check on or off. The admin role only."""
    setting = EquipmentSetting.current()
    form = UseCheckSettingForm(request.POST or None, setting=setting)
    if request.method == "POST" and form.is_valid():
        try:
            _, changed = service.set_use_checks(
                actor=request.user,
                use_checks=form.cleaned_data["use_checks"],
                expected_revision=form.cleaned_data["expected_revision"],
                reason=form.cleaned_data["reason"],
            )
        except ValidationError as exc:
            apply_errors(form, exc)
        else:
            if changed:
                messages.success(
                    request,
                    "Equipment use checks are on. Choosing equipment for a batch is now checked."
                    if form.cleaned_data["use_checks"]
                    else "Equipment use checks are off. Equipment is recorded for information.",
                )
            else:
                messages.info(request, "No changes to save.")
            return redirect("laboratory:equipment-list")
    return form_page(
        request,
        form,
        title="Equipment use checks",
        cancel_url=reverse("laboratory:equipment-list"),
        submit="Save setting",
        crumbs=_crumbs(("Use checks", None)),
        notes=[
            f"Use checks are {'on' if setting.use_checks else 'off'} now. They are off until "
            "an admin turns them on. Turning them on or off does not change batches that already "
            "have equipment or the evidence already kept.",
        ],
        status=422 if request.method == "POST" and form.errors else 200,
    )


def _detail_url(equipment):
    return reverse("laboratory:equipment-detail", kwargs={"pk": equipment.pk})


@staff_role_required(*ACCEPTANCE_ROLES)
@require_http_methods(["GET", "POST"])
def event_accept(request, pk, event_pk):
    """Accept a passing calibration as someone other than who recorded or performed it."""
    equipment = get_object_or_404(Equipment, pk=pk)
    event = get_object_or_404(EquipmentEvent, pk=event_pk, equipment=equipment)
    detail = _detail_url(equipment)
    refusal = calibration.acceptance_refusal(event, request.user)
    if refusal and request.method == "GET":
        messages.error(request, refusal.message)
        return redirect(detail)
    form = AcceptCalibrationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            calibration.accept_calibration(
                actor=request.user,
                equipment_id=equipment.pk,
                event_id=event.pk,
                note=form.cleaned_data["note"],
            )
        except (ValidationError, PermissionDenied) as exc:
            messages.error(request, " ".join(getattr(exc, "messages", None) or [str(exc)]))
            return redirect(detail)
        messages.success(request, "Calibration accepted. It now counts for the use check.")
        return redirect(detail)
    return form_page(
        request,
        form,
        title="Accept calibration",
        cancel_url=detail,
        submit="Accept calibration",
        crumbs=_crumbs(
            (equipment.asset_id, detail),
            (f"Accept calibration of {event.performed_on:%Y-%m-%d}", None),
        ),
        notes=[
            f"You are accepting the calibration performed on {event.performed_on:%Y-%m-%d} "
            f"({event.get_outcome_display().lower()}). It counts for the use check only after "
            "someone other than who recorded or performed it accepts it."
        ],
        status=422 if request.method == "POST" and form.errors else 200,
    )


@staff_role_required(*STAFF_ROLES)
def failure_review(request, pk):
    review = get_object_or_404(
        FailureReview.objects.select_related("equipment", "failed_event", "last_accepted_event"),
        pk=pk,
    )
    state, undecided = calibration.review_state(review)
    rows = calibration.review_rows(review)
    closure = getattr(review, "closure", None)
    return render(
        request,
        "laboratory/failure_review.html",
        {
            "page_title": f"Failure review {review.equipment.asset_id}",
            "review": review,
            "equipment": review.equipment,
            "items": rows,
            "state": state,
            "undecided": undecided,
            "closure": closure,
            "can_decide": has_role(request.user, *ACCEPTANCE_ROLES),
            "history": history(review.equipment)[:50],
        },
    )


@staff_role_required(*ACCEPTANCE_ROLES)
@require_http_methods(["GET", "POST"])
def review_decide(request, pk, item_pk):
    review = get_object_or_404(FailureReview.objects.select_related("equipment"), pk=pk)
    item = get_object_or_404(
        FailureReviewItem.objects.select_related("batch"), pk=item_pk, review=review
    )
    page = reverse("laboratory:failure-review", kwargs={"pk": review.pk})
    form = ReviewDecisionForm(
        request.POST or None, initial={"expected_state": calibration.item_state(item)}
    )
    if request.method == "POST" and form.is_valid():
        try:
            calibration.decide_item(
                actor=request.user, review_id=review.pk, item_id=item.pk, **form.cleaned_data
            )
        except ValidationError as exc:
            apply_errors(form, exc)
        except PermissionDenied as exc:
            messages.error(request, str(exc))
            return redirect(page)
        else:
            messages.success(request, f"Decision recorded for {item.batch.number}.")
            return redirect(page)
    return form_page(
        request,
        form,
        title=f"Decide {item.batch.number}",
        cancel_url=page,
        submit="Record decision",
        crumbs=_crumbs(
            (review.equipment.asset_id, _detail_url(review.equipment)),
            ("Failure review", page),
            (f"Decide {item.batch.number}", None),
        ),
        notes=[
            "A decision is added to the history and cannot be edited. Until the review is "
            "closed you can record another decision for this batch; the latest stands."
        ],
        status=422 if request.method == "POST" and form.errors else 200,
    )


@staff_role_required(*ACCEPTANCE_ROLES)
@require_http_methods(["GET", "POST"])
def review_close(request, pk):
    review = get_object_or_404(FailureReview.objects.select_related("equipment"), pk=pk)
    page = reverse("laboratory:failure-review", kwargs={"pk": review.pk})
    form = CloseReviewForm(
        request.POST or None, initial={"expected_decisions": calibration.decisions_token(review)}
    )
    if request.method == "POST" and form.is_valid():
        try:
            calibration.close_review(actor=request.user, review_id=review.pk, **form.cleaned_data)
        except ValidationError as exc:
            apply_errors(form, exc)
        except PermissionDenied as exc:
            messages.error(request, str(exc))
            return redirect(page)
        else:
            messages.success(request, "Review closed.")
            return redirect(page)
    return form_page(
        request,
        form,
        title="Close failure review",
        cancel_url=page,
        submit="Close review",
        crumbs=_crumbs(
            (review.equipment.asset_id, _detail_url(review.equipment)),
            ("Failure review", page),
            ("Close", None),
        ),
        notes=[
            "A review closes when every batch has a decision. Closing ends decisions; the "
            "equipment can return to service once a later passing calibration is accepted."
        ],
        status=422 if request.method == "POST" and form.errors else 200,
    )
