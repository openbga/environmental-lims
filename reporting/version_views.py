"""Issued report versions: the records behind Laboratory performance's report amendments."""

from django import forms
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import HttpResponseBadRequest
from django.shortcuts import render

from accounts.roles import require_staff
from core.grids import GridRequest, active_filters
from core.months import Month, MonthField
from receipt.forms import StyledForm
from receipt.lists import toolbar_context

from .models import ReportVersion

COLUMNS = {
    "released": "released_at",
    "report": "report_id",
    "client": "report__project__client__name",
}


class VersionFilter(StyledForm, forms.Form):
    q = forms.CharField(required=False, max_length=200, label="Search")
    released = MonthField(
        label="Released in",
        help_text="Calendar month (YYYY-MM, laboratory time) the version was released.",
    )
    kind = forms.ChoiceField(
        required=False,
        label="Version",
        choices=[
            ("", "Any version"),
            ("amendment", "Amendments of an earlier version"),
            ("original", "First issue"),
        ],
    )


@login_required
def version_list(request):
    require_staff(request.user)
    try:
        grid = GridRequest.parse(request.GET, COLUMNS, "-released")
    except ValueError as exc:
        return HttpResponseBadRequest(str(exc))
    data = request.GET.copy()
    data["q"] = grid.query
    form = VersionFilter(data)
    queryset = ReportVersion.objects.select_related("report__project__client")
    if form.is_valid():
        if query := form.cleaned_data["q"]:
            queryset = queryset.filter(
                Q(report__title__icontains=query)
                | Q(report__project__name__icontains=query)
                | Q(report__project__client__name__icontains=query)
            )
        if form.cleaned_data["released"]:
            month = Month.parse(form.cleaned_data["released"])
            queryset = queryset.filter(released_at__gte=month.start, released_at__lt=month.end)
        match form.cleaned_data["kind"]:
            case "amendment":
                queryset = queryset.filter(amends__isnull=False)
            case "original":
                queryset = queryset.filter(amends__isnull=True)
    else:
        queryset = queryset.none()
    chips = active_filters(request, form) if form.is_valid() else []
    return render(
        request,
        "reporting/version_list.html",
        {
            "page_title": "Issued report versions",
            "page_obj": grid.page(queryset, COLUMNS),
            "filter_form": form,
            "q": grid.query,
            "sort": grid.sort,
            "per_page": grid.per_page,
            "active_filters": chips,
            **toolbar_context(
                form,
                chips,
                inline=("released", "kind"),
                placeholder="Report title, project or client",
            ),
        },
    )
