"""List queries for reporting grids: scope -> filters -> sort. Callers apply role or client scope
first; these functions never widen it. Pagination stays with the caller (or a shared grid helper).
"""

from datetime import UTC, datetime

from django import forms
from django.db.models import (
    BooleanField,
    Count,
    Exists,
    F,
    IntegerField,
    OuterRef,
    Q,
    Subquery,
    Value,
)
from django.db.models.functions import Coalesce
from django.utils import timezone

from accounts.roles import can_authorize_release
from analytical.independence import own_work_q
from analytical.models import Result, ResultRevision
from core.grids import GridRequest
from core.lookups import RemoteSelect
from core.project_scope import MANAGER_CHOICES, apply_manager
from core.record_ids import record_id
from receipt.models import Client, Order, Project, RequestedTest, Sample
from receipt.reporting_limits import active_requirements, compare, result_notes
from receipt.subcontract_models import Subcontract, SubcontractResult

from .content import gate_blocked_reports
from .models import Report, ReportVersion

PER_PAGE = (25, 50, 100)
_LINKS = ReportVersion.result_revisions.through
_EXTERNAL_LINKS = ReportVersion.external_result_revisions.through


def active_subcontract(test=None):
    """Active (non-cancelled) subcontract of the outer requested test."""
    return Exists(
        Subcontract.objects.filter(requested_test=test or OuterRef("pk"), cancelled_at__isnull=True)
    )


def accepted_external(test=None):
    """The outer requested test's active subcontract has its latest source result accepted."""
    return Exists(
        SubcontractResult.objects.filter(
            subcontract__requested_test=test or OuterRef("pk"),
            subcontract__cancelled_at__isnull=True,
            number=F("subcontract__latest_number"),
            review_decision=SubcontractResult.Decision.ACCEPTED,
        )
    )


def approved_tests(tests):
    """Requested tests with an approved internal result or an accepted external source."""
    return tests.filter(
        (~active_subcontract() & Q(result__status=Result.Status.APPROVED)) | accepted_external()
    )


def reported_tests(tests, *, client_id):
    """Tests whose current approved/accepted revision appears in an owned issued report."""
    internal = _LINKS.objects.filter(
        resultrevision__result__requested_test=OuterRef("pk"),
        resultrevision__result__status=Result.Status.APPROVED,
        resultrevision__number=F("resultrevision__result__latest_number"),
        reportversion__report__project__client_id=client_id,
    )
    external = _EXTERNAL_LINKS.objects.filter(
        subcontractresult__subcontract__requested_test=OuterRef("pk"),
        subcontractresult__subcontract__cancelled_at__isnull=True,
        subcontractresult__review_decision=SubcontractResult.Decision.ACCEPTED,
        subcontractresult__number=F("subcontractresult__subcontract__latest_number"),
        reportversion__report__project__client_id=client_id,
    )
    return tests.filter(
        (~active_subcontract() & Exists(internal)) | (active_subcontract() & Exists(external))
    )


def cited_tests_q(client_id):
    """A Q on a requested test: its current approved or accepted revision appears in an issued
    report version of this client (the meaning of `reported_tests`, read as sets of test ids that
    are computed once instead of a subquery for every test)."""
    active = Subcontract.objects.filter(cancelled_at__isnull=True).values("requested_test_id")
    internal = _LINKS.objects.filter(
        resultrevision__result__status=Result.Status.APPROVED,
        resultrevision__number=F("resultrevision__result__latest_number"),
        reportversion__report__project__client_id=client_id,
    ).values("resultrevision__result__requested_test_id")
    external = _EXTERNAL_LINKS.objects.filter(
        subcontractresult__subcontract__cancelled_at__isnull=True,
        subcontractresult__review_decision=SubcontractResult.Decision.ACCEPTED,
        subcontractresult__number=F("subcontractresult__subcontract__latest_number"),
        reportversion__report__project__client_id=client_id,
    ).values("subcontractresult__subcontract__requested_test_id")
    return (~Q(pk__in=active) & Q(pk__in=internal)) | (Q(pk__in=active) & Q(pk__in=external))


def started_tests(tests):
    """Requested tests with an entered internal result or an active subcontract."""
    return tests.filter(Q(result__latest_number__gt=0) | active_subcontract())


def reported_versions(sample_ref, **scope):
    """Issued versions linking an internal or external result of the outer sample."""
    return ReportVersion.objects.filter(
        Q(result_revisions__result__requested_test__sample=sample_ref)
        | Q(external_result_revisions__subcontract__requested_test__sample=sample_ref),
        **scope,
    )


def per_page(value):
    try:
        number = int(value)
    except TypeError, ValueError:
        return PER_PAGE[0]
    return number if number in PER_PAGE else PER_PAGE[0]


def count_subquery(queryset, group):
    """Correlated COUNT(*) subquery, so several counts never multiply each other's joins."""
    counted = queryset.order_by().values(group).annotate(n=Count("pk")).values("n")[:1]
    return Coalesce(Subquery(counted, output_field=IntegerField()), Value(0))


def report_rows(reports):
    """Annotate reports for the staff grid.

    `tests_total` / `tests_approved`: requested tests of the scoped samples and how many have an
    approved current internal result or an accepted external source (a count, not readiness).
    `results_changed`: an issued report whose scope now differs from its latest version at result
    level: a scoped sample's test has no current approved revision (internal) or latest accepted
    source (subcontracted) linked to that version, or a sample linked in that version is no
    longer in scope. It does not detect QC, narrative or
    catalog changes; the preview's fingerprint comparison is the precise check.
    """
    scoped_tests = RequestedTest.objects.filter(sample__reports=OuterRef("pk"))
    current_link = _LINKS.objects.filter(
        reportversion__report=OuterRef(OuterRef("pk")),
        reportversion__number=OuterRef(OuterRef("latest_version")),
        resultrevision__result__requested_test=OuterRef("pk"),
        resultrevision__result__status=Result.Status.APPROVED,
        resultrevision__number=F("resultrevision__result__latest_number"),
    )
    current_external = _EXTERNAL_LINKS.objects.filter(
        reportversion__report=OuterRef(OuterRef("pk")),
        reportversion__number=OuterRef(OuterRef("latest_version")),
        subcontractresult__subcontract__requested_test=OuterRef("pk"),
        subcontractresult__subcontract__cancelled_at__isnull=True,
        subcontractresult__review_decision=SubcontractResult.Decision.ACCEPTED,
        subcontractresult__number=F("subcontractresult__subcontract__latest_number"),
    )
    stale_test = scoped_tests.filter(
        (~active_subcontract() & ~Exists(current_link))
        | (active_subcontract() & ~Exists(current_external))
    )
    removed_external = _EXTERNAL_LINKS.objects.filter(
        reportversion__report=OuterRef("pk"),
        reportversion__number=OuterRef("latest_version"),
    ).exclude(
        Exists(
            Report.samples.through.objects.filter(
                report_id=OuterRef(OuterRef("pk")),
                sample_id=OuterRef("subcontractresult__subcontract__requested_test__sample_id"),
            )
        )
    )
    removed_sample = _LINKS.objects.filter(
        reportversion__report=OuterRef("pk"),
        reportversion__number=OuterRef("latest_version"),
    ).exclude(
        Exists(
            Report.samples.through.objects.filter(
                report_id=OuterRef(OuterRef("pk")),
                sample_id=OuterRef("resultrevision__result__requested_test__sample_id"),
            )
        )
    )
    latest = ReportVersion.objects.filter(report=OuterRef("pk"), number=OuterRef("latest_version"))
    return reports.select_related("project__client").annotate(
        sample_count=count_subquery(
            Report.samples.through.objects.filter(report=OuterRef("pk")), "report"
        ),
        tests_total=count_subquery(scoped_tests, "sample__reports"),
        tests_approved=count_subquery(approved_tests(scoped_tests), "sample__reports"),
        released_at=Subquery(latest.values("released_at")[:1]),
        results_changed=Q(latest_version__gt=0)
        & (Exists(stale_test) | Exists(removed_sample) | Exists(removed_external)),
    )


REPORT_COLUMNS = {
    "number": "pk",
    "title": "title",
    "client": "project__client__name",
    "project": "project__name",
    "status": "latest_version",
    "samples": "sample_count",
    "released": "released_order",
    "created": "created_at",
}
NEVER = datetime(1, 1, 1, tzinfo=UTC)  # sorts unreleased drafts after every release when descending


class ReportFilterForm(forms.Form):
    STATUS = [
        ("", "Any status"),
        ("draft", "Draft (never issued)"),
        ("issued", "Issued, v1"),
        ("amended", "Amended"),
    ]
    ACTIONABLE = [("", "Any"), ("you", "Draft reports you could release")]
    ATTENTION = [
        ("", "Any"),
        ("changed", "Results or samples changed since issue"),
        ("unapproved", "Draft with unapproved tests"),
        ("ready", "Draft with every test approved"),
    ]
    DEADLINES = [
        ("", "Any"),
        ("overdue", "Overdue"),
        ("today", "Due today"),
        ("unscheduled", "No delivery target"),
    ]

    q = forms.CharField(required=False, label="Search")
    status = forms.ChoiceField(required=False, choices=STATUS)
    client = forms.ModelChoiceField(
        Client.objects.all(),
        required=False,
        empty_label="Any client",
        widget=RemoteSelect("clients"),
    )
    project = forms.ModelChoiceField(
        Project.objects.select_related("client"),
        required=False,
        empty_label="Any project",
        widget=RemoteSelect("projects"),
    )
    attention = forms.ChoiceField(required=False, choices=ATTENTION, label="Needs attention")
    deadline = forms.ChoiceField(
        required=False, choices=DEADLINES, label="Earliest delivery target"
    )
    actionable = forms.ChoiceField(required=False, choices=ACTIONABLE, label="Release")
    manager = forms.ChoiceField(required=False, choices=MANAGER_CHOICES, label="Project manager")
    released_from = forms.DateField(
        required=False, label="Released from", widget=forms.DateInput(attrs={"type": "date"})
    )
    released_to = forms.DateField(
        required=False, label="Released to", widget=forms.DateInput(attrs={"type": "date"})
    )

    def clean(self):
        data = super().clean()
        client, project = data.get("client"), data.get("project")
        if client and project and project.client_id != client.pk:
            raise forms.ValidationError("That project belongs to another client.")
        return data


def report_number(text):
    """The report number a search text names ("17", "RPT-000017"), or None when the text is
    anything else (it is then only title and project text): `core.record_ids.record_id` of the
    digits after an optional `RPT-` and leading zeros, so no printed report number is hidden."""
    return record_id(text.strip().upper().removeprefix("RPT-").lstrip("0"))


def ready_reports(reports):
    """Draft reports never issued whose tests are all approved or accepted from an external
    source (and that have at least one test). Shared by the report list's `ready` attention and
    the Release dashboard figure."""
    return reports.filter(latest_version=0, tests_total__gt=0, tests_approved=F("tests_total"))


def releasable_reports(reports, actor, authorized=None):
    """The ready drafts `actor` could release: ready_reports narrowed by exactly what the release
    service refuses, so the queue and the release agree.

    Release authority is the explicit permission (accounts.roles.can_authorize_release), as the
    release POST checks it. What depends on the person is read here in SQL from the predicates
    assemble() uses (analytical.independence): no current approved result they entered, submitted
    or recorded calibration evidence for, no accepted external source they entered. Everything
    else is content.gate_blocked_reports, which runs the release eligibility gate itself over the
    candidates' tests at once (receipt dispositions, QC findings and shortfalls, holding time,
    preservation, calibration, preparation, external sources, size limits)."""
    if not (can_authorize_release(actor) if authorized is None else authorized):
        return reports.none()
    current = ResultRevision.objects.filter(
        result__requested_test__sample__reports=OuterRef("pk"),
        status=ResultRevision.Status.APPROVED,
        number=F("result__latest_number"),
    )
    own_external = SubcontractResult.objects.filter(
        subcontract__requested_test__sample__reports=OuterRef("pk"),
        subcontract__cancelled_at__isnull=True,
        review_decision=SubcontractResult.Decision.ACCEPTED,
        number=F("subcontract__latest_number"),
        entered_by=actor,
    )
    reports = (
        ready_reports(reports)
        .exclude(Exists(current.filter(own_work_q(actor))))
        .exclude(Exists(own_external))
    )
    # The candidates are read once and the gate runs over exactly those, so a draft committed
    # after that read is not listed unchecked: the queue is the accepted ids, nothing else.
    candidates = dict(reports.values_list("pk", "project_id"))
    blocked = gate_blocked_reports(candidates) if candidates else set()
    return reports.filter(pk__in=[pk for pk in candidates if pk not in blocked])


def report_deadline_condition(deadline, now):
    """Q on `earliest_due_at`, the earliest delivery target among the orders of a report's
    samples: `overdue` (already passed) or `today` (on today's date in the laboratory time
    zone, an earlier time today that has passed included) or `unscheduled` (none of its orders
    has a target). None for no filter."""
    if deadline == "overdue":
        return Q(earliest_due_at__lt=now)
    if deadline == "today":
        return Q(earliest_due_at__date=timezone.localdate(now))
    if deadline == "unscheduled":
        return Q(earliest_due_at__isnull=True)
    return None


def staff_reports(params, actor=None, can_release=None):
    """(grid, form, queryset) for the staff report grid. Raises ValueError for a bad page size.
    Invalid filters return the bound form with errors and no rows, never a broader result."""
    grid = GridRequest.parse(params, REPORT_COLUMNS, "-released")
    data = params.copy()
    data["q"] = grid.query
    form = ReportFilterForm(data)
    earliest_target = (
        Order.objects.filter(samples__reports=OuterRef("pk"), due_at__isnull=False)
        .order_by("due_at")
        .values("due_at")[:1]
    )
    reports = report_rows(Report.objects.all()).annotate(
        released_order=Coalesce("released_at", Value(NEVER)),
        earliest_due_at=Subquery(earliest_target),
    )
    if not form.is_valid():
        return grid, form, reports.none()
    data = form.cleaned_data
    if data["q"]:
        match = (
            Q(title__icontains=data["q"])
            | Q(project__name__icontains=data["q"])
            | Q(project__client__name__icontains=data["q"])
        )
        if number := report_number(data["q"]):
            match |= Q(pk=number)
        reports = reports.filter(match)
    status = data["status"]
    if status == "draft":
        reports = reports.filter(latest_version=0)
    elif status == "issued":
        reports = reports.filter(latest_version=1)
    elif status == "amended":
        reports = reports.filter(latest_version__gt=1)
    if data["client"]:
        reports = reports.filter(project__client=data["client"])
    if data["project"]:
        reports = reports.filter(project=data["project"])
    if data["attention"] == "changed":
        reports = reports.filter(results_changed=True)
    elif data["attention"] == "unapproved":
        reports = reports.filter(latest_version=0, tests_approved__lt=F("tests_total"))
    elif data["attention"] == "ready":
        reports = ready_reports(reports)
    if data["manager"] == "me":
        reports = apply_manager(reports, "me", actor, "project") if actor else reports.none()
    if data["actionable"] == "you":
        # With the actionable view: the drafts this person could release (releasable_reports).
        reports = (
            releasable_reports(reports, actor, can_release) if actor is not None else reports.none()
        )
    if condition := report_deadline_condition(data["deadline"], timezone.now()):
        reports = reports.filter(condition)
    if data["released_from"]:
        reports = reports.filter(released_at__date__gte=data["released_from"])
    if data["released_to"]:
        reports = reports.filter(released_at__date__lte=data["released_to"])
    return grid, form, reports


def picker_samples(project, params, selected_ids):
    """Samples of `project` for the report sample picker, with readiness context.

    Filters: `pq` text (lab or client sample ID); `pshow` = all | selected | approved (every
    requested test approved) | unreported (in no issued report version). Selected samples sort
    first, so an edit never hides its current scope by default.
    """
    tests = RequestedTest.objects.filter(sample=OuterRef("pk"))
    issued = reported_versions(OuterRef("pk"))
    samples = Sample.objects.filter(order__project=project).annotate(
        tests_total=count_subquery(tests, "sample"),
        tests_approved=count_subquery(approved_tests(tests), "sample"),
        reported=Exists(issued),
        is_selected=Q(pk__in=list(selected_ids))
        if selected_ids
        else Value(False, output_field=BooleanField()),
    )
    text = (params.get("pq") or "").strip()
    if text:
        samples = samples.filter(Q(lab_id__icontains=text) | Q(client_sample_id__icontains=text))
    show = params.get("pshow", "all")
    if show == "selected":
        samples = samples.filter(is_selected=True)
    elif show == "approved":
        samples = samples.filter(tests_total__gt=0, tests_approved=F("tests_total"))
    elif show == "unreported":
        samples = samples.filter(reported=False)
    else:
        show = "all"
    return samples.order_by("-is_selected", "-received_at", "lab_id"), show


def reports_by_sample(sample_ids):
    """{sample_id: [Report, ...]} for the samples shown on one picker page (one query)."""
    out = {}
    links = Report.samples.through.objects.filter(sample_id__in=sample_ids).select_related("report")
    for link in links.order_by("report_id"):
        out.setdefault(link.sample_id, []).append(link.report)
    return out


def show_reporting_limit_notes(project_id, samples):
    """Add advisory comparisons to staff draft readiness, outside the report assembly."""
    requirements = active_requirements([project_id])
    if not requirements:
        return

    internal, external = {}, {}
    for state in samples:
        if state.sample.order.project_id != project_id:
            continue
        for test in state.tests:
            if test.subcontract_id:
                external[test.subcontract_id] = (state.sample.matrix, test)
            elif test.result_id:
                internal[test.result_id] = test

    for revision in ResultRevision.objects.filter(
        result_id__in=internal, number=F("result__latest_number")
    ).select_related("definition"):
        internal[revision.result_id].limit_notes = result_notes(requirements, project_id, revision)

    external_limits = SubcontractResult.objects.filter(
        subcontract_id__in=external, number=F("subcontract__latest_number")
    ).values_list(
        "subcontract_id",
        "subcontract__requested_test__definition__analyte_id",
        "reporting_limit",
        "unit",
    )
    for subcontract_id, analyte_id, limit, unit in external_limits:
        matrix, test = external[subcontract_id]
        test.limit_notes = compare(
            requirements.get((project_id, analyte_id, matrix), ()), limit, unit, ""
        )
