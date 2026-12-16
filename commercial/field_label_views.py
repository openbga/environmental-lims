"""Staff register and printing for unassigned field labels."""

import re
from uuid import uuid4

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db.models import Count, F, Q
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods, require_safe

from core.lookups import RemoteSelect
from receipt.forms import StyledForm
from receipt.labels import MAX_LABELS, render_label_pdf
from receipt.models import Client

from .field_labels import issue_sheet, sheet_bottles, unused_labels
from .forms import FilterForm, apply_errors
from .lists import grid_response
from .models import FieldLabelSheet
from .permissions import INTAKE_ROLES, staff_role_required


class IssueSheetForm(StyledForm, forms.Form):
    request_id = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)
    client = forms.ModelChoiceField(
        queryset=Client.objects.filter(is_active=True), widget=RemoteSelect("active-clients")
    )
    quantity = forms.IntegerField(
        label="Number of labels",
        min_value=1,
        max_value=MAX_LABELS,
        help_text=f"Issue up to {MAX_LABELS} labels. Use one for each physical bottle.",
    )


class SheetFilter(FilterForm):
    availability = forms.ChoiceField(
        required=False,
        choices=[("", "All sheets"), ("unused", "Unused labels left"), ("used", "All assigned")],
    )


def _sheets():
    return FieldLabelSheet.objects.select_related("client", "issued_by").annotate(
        remaining=F("quantity") - Count("claims")
    )


def _number_query(query):
    match = re.fullmatch(r"FLD-([0-9]{6,19})(?:-([0-9]{3}))?", query, re.I | re.ASCII)
    if not match or not 0 < int(match[1]) < 2**63:
        return Q(pk__in=[])
    number = Q(pk=int(match[1]))
    if match[2]:
        return number & Q(quantity__gte=int(match[2])) if int(match[2]) else Q(pk__in=[])
    return number


@staff_role_required(*INTAKE_ROLES)
@require_safe
def sheet_list(request):
    def availability(sheets, cleaned):
        if cleaned["availability"] == "unused":
            return sheets.filter(remaining__gt=0)
        if cleaned["availability"] == "used":
            return sheets.filter(remaining=0)
        return sheets

    return grid_response(
        request,
        queryset=_sheets(),
        columns={
            "sheet": "pk",
            "client": "client__name",
            "quantity": "quantity",
            "unused": "remaining",
            "owner": "issued_by__username",
            "issued": "issued_at",
        },
        default_sort="-issued",
        form_class=SheetFilter,
        search_fields=("client__name", "client__account_number", "issued_by__username"),
        search_extra=_number_query,
        refine=availability,
        template="commercial/field_label_list.html",
        title="Field label sheets",
    )


@staff_role_required(*INTAKE_ROLES)
@require_http_methods(["GET", "POST"])
def sheet_create(request):
    form = IssueSheetForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            sheet = issue_sheet(actor=request.user, **form.cleaned_data)
        except ValidationError as exc:
            apply_errors(form, exc)
        else:
            messages.success(request, f"Sheet {sheet.number} issued for {sheet.client.name}.")
            return redirect("commercial:field-label-detail", pk=sheet.pk)
    return render(
        request,
        "commercial/field_label_form.html",
        {"page_title": "Issue field labels", "form": form},
    )


@staff_role_required(*INTAKE_ROLES)
@require_safe
def sheet_detail(request, pk):
    sheet = get_object_or_404(FieldLabelSheet.objects.select_related("client", "issued_by"), pk=pk)
    bottles = list(sheet_bottles(sheet))
    return render(
        request,
        "commercial/field_label_detail.html",
        {
            "page_title": sheet.number,
            "sheet": sheet,
            "bottles": bottles,
            "remaining": sum(event is None for _, event in bottles),
        },
    )


@staff_role_required(*INTAKE_ROLES)
@require_safe
def sheet_pdf(request, pk):
    sheet = get_object_or_404(FieldLabelSheet.objects.select_related("client"), pk=pk)
    try:
        pdf = render_label_pdf(unused_labels(sheet))
    except ValidationError as exc:
        return HttpResponseBadRequest(" ".join(exc.messages))
    response = HttpResponse(pdf, content_type="application/pdf")
    response["Content-Disposition"] = f'inline; filename="{sheet.number}-unused.pdf"'
    response["Cache-Control"] = "private, no-store"
    return response
