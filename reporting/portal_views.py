"""Client portal. Every query starts from the signed-in user's client; a record of another
client is indistinguishable from a missing one (404). Staff accounts are refused (403)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import wraps
from uuid import UUID

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import (
    Case,
    CharField,
    Count,
    F,
    Max,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Coalesce
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from core.grids import GridRequest, active_filters
from core.lab_access import select_lab
from receipt.models import Order, Project, RequestedTest, Sample

from .content import synthetic_notice
from .daily_load import calculate_daily_load, daily_load_input, daily_load_supported
from .forms import DailyLoadForm, GrabFlowForm, ResultCSVTemplateForm
from .location_history import comparison_context
from .location_history import location_history as issued_location_history
from .models import Report, ReportFile, ReportVersion
from .monthly_concentrations import apply_grab_flows, issued_collection_date
from .monthly_concentrations import monthly_concentrations as issued_monthly_concentrations
from .packages import export_report_package
from .queries import (
    approved_tests,
    cited_tests_q,
    count_subquery,
    report_number,
    reported_tests,
    reported_versions,
    started_tests,
)
from .results_csv import example_csv_template, export_results_csv
from .results_xlsx import export_results_xlsx
from .views import pdf_response, toolbar_fields

SAMPLE_STATUSES = [
    ("received", "Received", "neutral"),
    ("in_analysis", "In analysis", "progress"),
    ("reporting", "Report in preparation", "info"),
    ("reported", "Reported", "success"),
    ("on_hold", "On hold", "hold"),
    ("rejected", "Rejected at receipt", "danger"),
]
STATUS_LABELS = {k: (label, tone) for k, label, tone in SAMPLE_STATUSES}
SAMPLE_COLUMNS = {
    "client_sample_id": "client_sample_id",
    "lab_id": "lab_id",
    "project": "order__project__name",
    "matrix": "matrix",
    "collected_at": "collected_at",
    "received_at": "received_at",
    "status": "status",
    "collection_location": "collection_location",
}
REPORT_COLUMNS = {
    "number": "pk",
    "title": "title",
    "project": "project__name",
    "status": "latest_version",
    "first_released": "first_released_at",
    "released": "released_at",
}
PROJECT_COLUMNS = {
    "name": "name",
    "program": "program",
    "turnaround_days": "turnaround_days",
    "samples": "sample_count",
    "last_received": "last_received_order",
    "reports": "report_count",
}
LOCATION_HISTORY_COLUMNS = {"collected_at": "collected_at"}
NEVER = datetime(1, 1, 1, tzinfo=UTC)


class PortalFilterForm(forms.Form):
    """Portal list filters. Project choices are the signed-in client's own projects, so another
    client's project is a validation error (no rows), never ignored or broadened."""

    q = forms.CharField(required=False, label="Search")
    project = forms.ModelChoiceField(
        Project.objects.none(), required=False, empty_label="All projects"
    )

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["project"].queryset = (
            client_projects(user).select_related("client").order_by("name")
        )


# Groups of the statuses above that the home page opens as one list.
OPEN_STATUSES = ("received", "in_analysis", "reporting")  # received, not yet reported
ATTENTION_STATUSES = ("on_hold", "rejected")  # needs the client's attention


def _is_uuid(text):
    try:
        UUID(text)
    except ValueError:
        return False
    return True


class PortalSampleFilterForm(PortalFilterForm):
    status = forms.ChoiceField(
        required=False,
        choices=[
            ("", "Any status"),
            ("open", "In progress (not yet reported)"),
            ("attention", "On hold or rejected at receipt"),
        ]
        + [(k, label) for k, label, _ in SAMPLE_STATUSES],
    )
    deadline = forms.ChoiceField(
        required=False,
        label="Delivery date",
        choices=[("", "Any"), ("overdue", "Past its delivery date")],
    )
    coc = forms.CharField(required=False, max_length=120, label="Chain of custody")
    order = forms.ModelChoiceField(Order.objects.none(), required=False, label="Order")
    collected_from = forms.DateField(
        required=False, label="Collected from", widget=forms.DateInput(attrs={"type": "date"})
    )
    collected_to = forms.DateField(
        required=False, label="Collected to", widget=forms.DateInput(attrs={"type": "date"})
    )

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, user=user, **kwargs)
        # One of this client's own orders by its id; any other id is a validation error.
        orders = self.fields["order"]
        orders.queryset = Order.objects.filter(project__client_id=user.client_id).select_related(
            "project"
        )
        orders.label_from_instance = lambda order: f"{order.coc_reference} ({order.project.name})"
        # The list offers no orders to pick from (a client reaches this filter from a row of the
        # home page); it shows the chosen one so it can be cleared.
        chosen = self.data.get("order") if self.is_bound else None
        choices = [("", "Any order")]
        if chosen and (
            order := orders.queryset.filter(pk=chosen).first() if _is_uuid(chosen) else None
        ):
            choices.append((str(order.pk), orders.label_from_instance(order)))
        orders.widget.choices = choices


class PortalReportFilterForm(PortalFilterForm):
    amended = forms.ChoiceField(
        required=False,
        label="Amendments",
        choices=[("", "Any"), ("recent", "Amended in the last 30 days")],
    )


class LocationHistoryFilterForm(forms.Form):
    analyte = forms.CharField(required=False, max_length=160)


class LocationLimitForm(forms.Form):
    upper_limit = forms.RegexField(
        regex=r"\A[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d{1,3})?\Z",
        label="Upper limit",
        required=False,
        max_length=60,
        widget=forms.NumberInput,
        error_messages={
            "invalid": "Enter a decimal number. An exponent can have up to three digits."
        },
    )

    def clean_upper_limit(self):
        text = self.cleaned_data["upper_limit"]
        return Decimal(text) if text else None


def client_required(view):
    @login_required
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if request.user.client_id is None or not request.user.is_active:
            raise PermissionDenied("The client portal is for client accounts.")
        return view(request, *args, **kwargs)

    return wrapper


def _context(request, title, **extra):
    return {
        "page_title": title,
        "client": request.user.client,
        "synthetic_notice": synthetic_notice(),
        **extra,
    }


def client_projects(user):
    return Project.objects.filter(client_id=user.client_id)


def client_reports(user):
    return Report.objects.filter(project__client_id=user.client_id, latest_version__gt=0)


def client_versions(user):
    return ReportVersion.objects.filter(report__project__client_id=user.client_id)


def client_sample_rows(user):
    """The client's samples, with nothing computed per sample."""
    return Sample.objects.filter(order__project__client_id=user.client_id)


def open_samples_q(user):
    """A Q on the client's samples: received and not yet reported, so not rejected or on hold, with
    no tests or a test whose current result no issued report of theirs cites (the statuses
    Received, In analysis and Report in preparation of `client_samples`). The tests with and
    without a citation are read once as sets of sample ids; the home page figure, its table of
    nearest delivery dates and the Samples list with status In progress all use this."""
    client_id = user.client_id
    tests = RequestedTest.objects.filter(sample__order__project__client_id=client_id)
    uncited = tests.exclude(cited_tests_q(client_id)).values("sample_id")
    return (
        Q(order__project__client_id=client_id)
        & ~Q(disposition__in=("reject", "hold"))
        & (~Q(pk__in=tests.values("sample_id")) | Q(pk__in=uncited))
    )


def client_samples(user):
    reported = reported_versions(OuterRef("pk"), report__project__client_id=user.client_id)
    tests = RequestedTest.objects.filter(sample=OuterRef("pk"))
    return (
        Sample.objects.filter(order__project__client_id=user.client_id)
        .select_related("order__project")
        .annotate(
            tests_total=count_subquery(tests, "sample"),
            tests_approved=count_subquery(approved_tests(tests), "sample"),
            tests_started=count_subquery(started_tests(tests), "sample"),
            tests_reported=count_subquery(
                reported_tests(tests, client_id=user.client_id), "sample"
            ),
            report_id=Subquery(reported.order_by("-released_at").values("report_id")[:1]),
        )
        .annotate(
            status=Case(
                When(disposition="reject", then=Value("rejected")),
                When(disposition="hold", then=Value("on_hold")),
                When(tests_total__gt=0, tests_reported=F("tests_total"), then=Value("reported")),
                When(tests_total__gt=0, tests_approved=F("tests_total"), then=Value("reporting")),
                When(tests_started__gt=0, then=Value("in_analysis")),
                default=Value("received"),
                output_field=CharField(),
            )
        )
    )


def _with_status(samples):
    for sample in samples:
        sample.status_label, sample.status_tone = STATUS_LABELS[sample.status]
    return samples


def client_report_rows(user):
    """The client's issued reports as the report list and the home page read them: each with its
    project, the release time of its newest version (`released_at`) and of its first."""
    return (
        client_reports(user)
        .select_related("project")
        .annotate(
            released_at=Max("versions__released_at"),
            first_released_at=Max("versions__released_at", filter=Q(versions__number=1)),
        )
    )


@client_required
def home(request):
    from .portal_home import home_context

    return render(
        request,
        "reporting/portal/home.html",
        _context(request, "Home", **home_context(request.user)),
    )


@client_required
def project_list(request):
    projects = client_projects(request.user).annotate(
        sample_count=Count("orders__samples", distinct=True),
        report_count=Count("reports", distinct=True, filter=Q(reports__latest_version__gt=0)),
        last_received=Max("orders__samples__received_at"),
        last_received_order=Coalesce(Max("orders__samples__received_at"), Value(NEVER)),
    )

    def apply(queryset, data):
        if data["q"]:
            queryset = queryset.filter(
                Q(name__icontains=data["q"]) | Q(program__icontains=data["q"])
            )
        return queryset

    return _render_grid(
        request,
        queryset=projects,
        columns=PROJECT_COLUMNS,
        default_sort="name",
        form=PortalFilterForm(_with_query(request), user=request.user),
        apply=apply,
        template="reporting/portal/project_list.html",
        title="Projects",
        noun="projects",
    )


def confirm_portal_lab(request):
    """A link can name a laboratory. Only the client's confirmation may switch it."""
    target = request.GET.get("laboratory")
    if target is None or (request.lab and str(request.lab.pk) == target):
        return None
    destination = next((lab for lab in request.lab_choices if str(lab.pk) == target), None)
    if destination is None:
        raise Http404
    if request.method == "POST":
        if request.POST.get("switch_to") != target:
            raise PermissionDenied
        select_lab(request, destination.pk)
        return redirect(request.get_full_path())
    return render(
        request,
        "reporting/portal/lab_switch.html",
        _context(request, "Switch laboratory", destination=destination),
    )


@client_required
def sample_list(request):
    if confirmation := confirm_portal_lab(request):
        return confirmation

    def apply(queryset, data):
        if data["q"]:
            queryset = queryset.filter(
                Q(lab_id__icontains=data["q"]) | Q(client_sample_id__icontains=data["q"])
            )
        if data["project"]:
            queryset = queryset.filter(order__project=data["project"])
        if data["status"] == "open":
            queryset = queryset.filter(open_samples_q(request.user))
        elif data["status"] == "attention":
            queryset = queryset.filter(status__in=ATTENTION_STATUSES)
        elif data["status"]:
            queryset = queryset.filter(status=data["status"])
        if data["deadline"] == "overdue":
            queryset = queryset.filter(order__due_at__lt=timezone.now())
        if data["coc"]:
            queryset = queryset.filter(order__coc_reference=data["coc"])
        if data["order"]:
            queryset = queryset.filter(order=data["order"])
        if data["collected_from"]:
            queryset = queryset.filter(collected_at__date__gte=data["collected_from"])
        if data["collected_to"]:
            queryset = queryset.filter(collected_at__date__lte=data["collected_to"])
        return queryset

    return _render_grid(
        request,
        queryset=client_samples(request.user),
        columns=SAMPLE_COLUMNS,
        default_sort="-collected_at",
        form=PortalSampleFilterForm(_with_query(request), user=request.user),
        apply=apply,
        template="reporting/portal/sample_list.html",
        title="Samples",
        noun="samples",
        decorate=_with_status,
        inline=("project", "status"),
        more=("deadline", "coc", "order", "collected_from", "collected_to"),
        extra={"statuses": SAMPLE_STATUSES},
    )


@client_required
def report_list(request):
    reports = client_report_rows(request.user)

    def apply(queryset, data):
        if data["q"]:
            match = Q(title__icontains=data["q"]) | Q(project__name__icontains=data["q"])
            if number := report_number(data["q"]):
                match |= Q(pk=number)
            queryset = queryset.filter(match)
        if data["project"]:
            queryset = queryset.filter(project=data["project"])
        if data["amended"] == "recent":
            queryset = recently_amended(queryset, timezone.now())
        return queryset

    return _render_grid(
        request,
        queryset=reports,
        columns=REPORT_COLUMNS,
        default_sort="-released",
        form=PortalReportFilterForm(_with_query(request), user=request.user),
        apply=apply,
        template="reporting/portal/report_list.html",
        title="Reports",
        noun="reports",
        inline=("project", "amended"),
    )


def recently_amended(reports, now):
    """Reports (annotated with `released_at`, the newest version's release) whose newest version is
    an amendment released in the last 30 days. One definition for the portal's Amendments filter
    and the home page figure."""
    return reports.filter(latest_version__gt=1, released_at__gte=now - timedelta(days=30))


def _with_query(request):
    data = request.GET.copy()
    data["q"] = data.get("q", "").strip()
    return data


def _render_grid(
    request,
    *,
    queryset,
    columns,
    default_sort,
    form,
    apply,
    template,
    title,
    noun,
    decorate=None,
    inline=(),
    more=(),
    extra=None,
):
    """Parse q/sort/page/per_page (core.grids), validate filters, then filter, order and page the
    already client-scoped queryset. Bad page size -> 400; invalid filters -> errors, no rows."""
    try:
        grid = GridRequest.parse(request.GET, columns, default_sort)
    except ValueError as exc:
        return HttpResponseBadRequest(str(exc))
    if form.is_valid():
        queryset = apply(queryset, form.cleaned_data)
        chips = active_filters(request, form)
    else:
        queryset, chips = queryset.none(), []
    page = grid.page(queryset, columns)
    if decorate:
        decorate(page)
    context = _context(
        request,
        title,
        page_obj=page,
        filter_form=form,
        q=grid.query,
        sort=grid.sort,
        per_page=grid.per_page,
        active_filters=chips,
        filtered=bool(chips) or not form.is_valid(),
        noun=noun,
        **toolbar_fields(form, inline, more),
        **(extra or {}),
    )
    return render(request, template, context)


@client_required
@require_GET
def location_history(request, pk, number, position, result_position=None):
    if position < 1 or (result_position is not None and result_position < 1):
        raise Http404
    sample = f"file__snapshot__content__samples__{position - 1}"
    fields = ["report__project_id", "report__project__name", f"{sample}__collection_location"]
    if result_position is not None:
        fields.extend([f"{sample}__results__{result_position - 1}", f"{sample}__matrix"])
    project_id, project_name, location, *anchor = get_object_or_404(
        client_versions(request.user).filter(file__isnull=False).values_list(*fields),
        report_id=pk,
        number=number,
    )
    if not isinstance(location, str) or not location.strip():
        raise Http404

    comparison = None
    if anchor:
        result, matrix = anchor
        comparison = comparison_context(result, matrix)
        if comparison is None:
            raise Http404
        form = LocationLimitForm(request.GET)
        form.fields["upper_limit"].widget.attrs["unit"] = comparison["unit"]
    else:
        form = LocationHistoryFilterForm(request.GET)

    try:
        grid = GridRequest.parse(request.GET, LOCATION_HISTORY_COLUMNS, "-collected_at")
    except ValueError as exc:
        return HttpResponseBadRequest(str(exc))
    clear_url = reverse(
        request.resolver_match.view_name,
        kwargs=request.resolver_match.kwargs,
        query={"sort": grid.sort, "per_page": grid.per_page},
    )
    page = []
    chips = []
    if form.is_valid():
        page = issued_location_history(
            client_id=request.user.client_id,
            project_id=project_id,
            location=location,
            comparison=comparison,
            page=grid.page_number,
            descending=grid.sort.startswith("-"),
            per_page=grid.per_page,
            **form.cleaned_data,
        )
        if comparison and form.cleaned_data["upper_limit"] is not None:
            display = f"{form['upper_limit'].value().strip()} {comparison['unit']}"
            chips.append({"label": "Upper limit", "value": display, "remove_url": clear_url})
        elif analyte := form.cleaned_data.get("analyte"):
            chips.append({"label": "Analyte", "value": analyte, "remove_url": clear_url})

    return render(
        request,
        "reporting/portal/location_history.html",
        _context(
            request,
            "Compare with limit" if comparison else "Location history",
            project_name=project_name,
            location=location,
            comparison=comparison,
            history_url=reverse("portal:location-history", args=[pk, number, position]),
            grid_key="portal.location-comparison" if comparison else "portal.location-history",
            empty_title="No matching issued results"
            if comparison
            else "No issued results at this location",
            empty_body=(
                "No current issue at this location matches the analyte, unit, matrix and basis."
                if comparison
                else "Results appear when a current issue for this project includes this location."
            ),
            page_obj=page,
            filter_form=form,
            sort=grid.sort,
            per_page=grid.per_page,
            active_filters=chips,
            filtered=bool(chips) and comparison is None,
            clear_url=clear_url,
            **toolbar_fields(form, form.fields),
        ),
    )


@client_required
def report_detail(request, pk):
    if confirmation := confirm_portal_lab(request):
        return confirmation

    report = get_object_or_404(client_reports(request.user).select_related("project"), pk=pk)
    versions = list(
        report.versions.select_related("released_by", "amends")
        .prefetch_related(Prefetch("edd_exports", to_attr="portal_exports"))
        .order_by("-number")
    )
    current = versions[0]
    snapshot = ReportFile.objects.defer("pdf").get(version=current).snapshot
    for position, version in enumerate(versions):  # newest first
        version.history_title = f"Version {version.number}" + (
            " (current)" if position == 0 else " (superseded)"
        )
        version.history_detail = (
            f"Amendment of version {version.amends.number}" if version.amends else "Original issue"
        )
    content = snapshot["content"]
    toc = [
        (f"sample-{n}", s["client_sample_id"]) for n, s in enumerate(content["samples"], start=1)
    ] + [("versions-heading", "Version history")]
    return render(
        request,
        "reporting/portal/report_detail.html",
        _context(
            request,
            report.number,
            report=report,
            versions=versions,
            current=current,
            c=content,
            toc=toc if len(toc) >= 4 else [],
        ),
    )


def _issued_result(user, pk, number, position, result_position):
    if position < 1 or result_position < 1:
        raise Http404
    version = get_object_or_404(
        client_versions(user)
        .filter(file__isnull=False)
        .select_related("report", "file")
        .only("number", "report__project_id", "report__latest_version", "file__snapshot"),
        report_id=pk,
        number=number,
    )
    try:
        content = version.file.snapshot["content"]
        sample = content["samples"][position - 1]
        result = sample["results"][result_position - 1]
    except IndexError, KeyError, TypeError:
        raise Http404 from None
    if not isinstance(result, dict):
        raise Http404
    return version, content, sample, result


@client_required
@require_http_methods(["GET", "POST"])
@never_cache
def daily_load(request, pk, number, position, result_position):
    version, content, sample, result = _issued_result(
        request.user, pk, number, position, result_position
    )
    current = number == version.report.latest_version
    concentration, reason = None, ""
    form, load = None, None
    if current:
        concentration, reason = daily_load_input(content, sample, result)
        if concentration is not None:
            form = DailyLoadForm(request.POST if request.method == "POST" else None)
            if form.is_bound and form.is_valid():
                load = calculate_daily_load(concentration, form.cleaned_data["flow_mgd"])

    return render(
        request,
        "reporting/portal/daily_load.html",
        _context(
            request,
            "Daily load",
            version=version,
            current=current,
            sample=sample,
            result=result,
            form=form,
            reason=reason,
            concentration=format(concentration, "f") if concentration is not None else None,
            load=format(load, "f") if load is not None else None,
            synthetic_notice=content.get("synthetic_notice") is True or synthetic_notice(),
        ),
    )


@client_required
@require_http_methods(["GET", "POST"])
@never_cache
def monthly_concentrations(request, pk, number, position, result_position):
    version, content, sample, result = _issued_result(
        request.user, pk, number, position, result_position
    )
    location = sample.get("collection_location")
    analyte, matrix = result.get("analyte"), sample.get("matrix")
    if not daily_load_supported(matrix, result.get("unit")) or not all(
        isinstance(value, str) and value.strip() for value in (location, analyte)
    ):
        raise Http404

    collected = issued_collection_date(sample.get("collected_at"))
    period = collected.replace(day=1) if collected else None
    project = content.get("project")
    project_name = project.get("name") if isinstance(project, dict) else None
    current = number == version.report.latest_version
    summary, reason = None, ""
    form, series_changed = None, False
    submitted = request.method == "POST"
    if current and period:
        summary = issued_monthly_concentrations(
            client_id=request.user.client_id,
            project_id=version.report.project_id,
            location=location,
            analyte=analyte,
            matrix=matrix,
            month=period,
        )
        # An amendment can commit between the anchor read and the series read.
        latest = get_object_or_404(
            client_reports(request.user).values_list("latest_version", flat=True), pk=pk
        )
        current = number == latest
        if not current:
            summary = None
        else:
            flow_keys, token = summary["flow_keys"], summary["series_token"]
            series_changed = submitted and (
                not flow_keys or not token or request.POST.getlist("series_token") != [token]
            )
            if series_changed:
                summary = summary | {"mean": None, "maximum": None}
            if flow_keys:
                form = GrabFlowForm(
                    flow_keys,
                    token,
                    data=request.POST if submitted and not series_changed else None,
                )
                if form.is_bound and form.is_valid():
                    summary = apply_grab_flows(
                        summary, {key: form.cleaned_data[key] for key in flow_keys}
                    )
            else:
                reason = summary["reason"]
    elif current:
        reason = "The issued sample has no usable collection date for selecting a calendar month."
        series_changed = submitted

    return render(
        request,
        "reporting/portal/monthly_concentrations.html",
        _context(
            request,
            "Monthly concentrations",
            version=version,
            current=current,
            project_name=project_name,
            location=location,
            analyte=analyte,
            matrix=matrix,
            period=period,
            summary=summary,
            form=form,
            series_changed=series_changed,
            reason=reason,
            synthetic_notice=(
                content.get("synthetic_notice") is True
                or bool(summary and summary["synthetic_notice"])
                or synthetic_notice()
            ),
        ),
    )


@client_required
def report_pdf(request, pk, number):
    version = get_object_or_404(
        client_versions(request.user).select_related("report"), report_id=pk, number=number
    )
    return pdf_response(version)


@client_required
@require_GET
def report_package(request, pk, number):
    version = get_object_or_404(
        client_versions(request.user)
        .filter(file__isnull=False)
        .select_related("report", "file")
        .defer("file__pdf"),
        report_id=pk,
        number=number,
    )
    pdf = pdf_response(version)
    if pdf.status_code != 200:
        return pdf
    return _download(
        export_report_package(version.file.snapshot, pdf.content),
        f"{version.report.number}-v{version.number}-package.zip",
        content_type="application/zip",
    )


@client_required
@require_GET
def report_results_download(request, pk, number, output_format):
    snapshot = get_object_or_404(
        client_versions(request.user)
        .filter(file__isnull=False)
        .values_list("file__snapshot", flat=True),
        report_id=pk,
        number=number,
    )
    try:
        return _results_download(snapshot, output_format)
    except ValidationError as exc:
        messages.error(request, f"Version {number}. {' '.join(exc.messages)}")
        return redirect("portal:report-detail", pk=pk)


def _results_download(snapshot, output_format, *, columns=None):
    number = snapshot["content"]["report"]["number"]
    version = snapshot["release"]["version"]
    suffix = "custom-results" if columns is not None else "results"
    filename = f"{number}-v{version}-{suffix}.{output_format}"
    if output_format == "xlsx":
        return _download(
            export_results_xlsx(snapshot, columns=columns),
            filename,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    return _download(export_results_csv(snapshot, columns=columns), filename)


def _download(content, filename, *, content_type="text/csv; charset=utf-8"):
    response = HttpResponse(content, content_type=content_type)
    response["Content-Disposition"] = content_disposition_header(True, filename)
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@client_required
@require_GET
def result_template_example(request):
    return _download(example_csv_template(), "results-template.csv")


@client_required
@require_http_methods(["GET", "POST"])
def report_csv_template(request, pk, number):
    version = get_object_or_404(
        client_versions(request.user)
        .filter(file__isnull=False)
        .select_related("report")
        .only("number", "report__latest_version"),
        report_id=pk,
        number=number,
    )
    if request.method == "POST":
        form = ResultCSVTemplateForm(request.POST, request.FILES)
        if form.is_valid():
            snapshot = ReportFile.objects.values_list("snapshot", flat=True).get(version=version)
            try:
                return _results_download(
                    snapshot,
                    form.cleaned_data["output_format"],
                    columns=form.cleaned_data["template_file"],
                )
            except ValidationError as exc:
                form.add_error("output_format", exc)
    else:
        form = ResultCSVTemplateForm()
    return render(
        request,
        "reporting/portal/csv_template.html",
        _context(request, "Use CSV template", form=form, version=version),
    )
