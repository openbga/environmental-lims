"""Operational delivery targets; analytical holding-time rules remain independent."""

from datetime import timedelta

from django import forms
from django.db.models import (
    BooleanField,
    Case,
    CharField,
    ExpressionWrapper,
    F,
    Q,
    Value,
    When,
)
from django.http import HttpResponseBadRequest
from django.shortcuts import render
from django.utils import timezone

from analytical.models import ResultRevision
from catalog.models import Method
from core.grids import GridRequest, active_filters
from core.lookups import RemoteSelect
from core.project_scope import MANAGER_CHOICES, apply_manager

from .filters import SearchFilter
from .forms import StyledForm
from .lists import toolbar_context
from .models import Client, RequestedTest, Sample, Subcontract, SubcontractResult

STAGES = [
    ("open", "Outstanding work"),
    ("all", "All work"),
    ("unbatched", "Not batched"),
    ("awaiting", "Awaiting entry"),
    ("draft", "Entered"),
    ("returned", "Returned for correction"),
    ("submitted", "Awaiting review"),
    ("approved", "Approved, awaiting report"),
    ("external_sent", "External laboratory: awaiting source"),
    ("external_entered", "External source: awaiting review"),
    ("external_rejected", "External source: correction needed"),
    ("external_accepted", "External source accepted, awaiting report"),
    ("reported", "Reported"),
]
COLUMNS = {
    "due_at": "sample__order__due_at",
    "lab_id": "sample__lab_id",
    "client": "sample__order__project__client__name",
    "project": "sample__order__project__name",
    "method": "definition__method__code",
    "analyte": "definition__analyte__name",
    "matrix": "sample__matrix",
    "disposition": "sample__disposition",
    "stage": "stage",
    "received_at": "sample__received_at",
}


DEADLINES = [
    ("", "All delivery targets"),
    ("overdue", "Overdue"),
    ("today", "Due today"),
    ("week", "Next seven days"),
    ("unscheduled", "No delivery target"),
]


def deadline_condition(deadline, now, field="sample__order__due_at"):
    """The Q on a delivery target (`field`, by default a requested test's order) for a `deadline`
    filter value, or None for no filter. Shared by the delivery schedule, the worklist and the
    review list so all read a value the same way: today is the laboratory-time calendar day
    (TIME_ZONE), and an earlier target that day that has passed is both overdue and due today.
    `due` (used by the review list) is overdue or due today."""
    today = timezone.localdate(now)
    match deadline:
        case "overdue":
            return Q(**{f"{field}__lt": now})
        case "today":
            return Q(**{f"{field}__date": today})
        case "due":
            return Q(**{f"{field}__lt": now}) | Q(**{f"{field}__date": today})
        case "week":
            return Q(**{f"{field}__gte": now, f"{field}__lte": now + timedelta(days=7)})
        case "unscheduled":
            return Q(**{f"{field}__isnull": True})
    return None


class ScheduleFilter(SearchFilter):
    client = forms.ModelChoiceField(
        queryset=Client.objects.all(),
        required=False,
        empty_label="Any client",
        widget=RemoteSelect("clients"),
    )
    method = forms.ModelChoiceField(
        queryset=Method.objects.all(), required=False, empty_label="Any method"
    )
    matrix = forms.ChoiceField(
        required=False, choices=[("", "All matrices"), *Sample.Matrix.choices]
    )
    disposition = forms.ChoiceField(
        required=False, choices=[("", "All dispositions"), *Sample.Disposition.choices]
    )
    stage = forms.ChoiceField(required=False, choices=STAGES)
    deadline = forms.ChoiceField(required=False, choices=DEADLINES)
    manager = forms.ChoiceField(label="Project manager", required=False, choices=MANAGER_CHOICES)
    issued = forms.ChoiceField(
        label="Report history",
        required=False,
        choices=[("", "Any"), ("never", "Never in an issued report version")],
    )


class RescheduleForm(StyledForm, forms.Form):
    expected_revision = forms.IntegerField(widget=forms.HiddenInput)
    due_at = forms.DateTimeField(
        required=False,
        label="Delivery target",
        help_text=(
            "Laboratory time zone. Leave blank to mark unscheduled. Holding times do not change."
        ),
        widget=forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
    )
    reason = forms.CharField(widget=forms.Textarea(attrs={"rows": 3}))


def never_issued(tests):
    """Tests whose results no issued report version has ever linked, on samples that can be
    reported. The schedule's `stage` reads the current revision (a corrected test that was issued
    shows as approved again); this reads history, so an issued test whose correction awaits an
    amendment is not "awaiting a report". The Approved stage plus this is the Release dashboard's
    "approved tests awaiting a report".

    The linked tests are computed once as id sets and filtered by membership (no correlated
    subquery per row), so the cost does not depend on the planner's statistics."""
    from reporting.content import UNREPORTABLE_DISPOSITIONS

    linked = ResultRevision.objects.filter(report_versions__isnull=False).values(
        "result__requested_test_id"
    )
    linked_external = SubcontractResult.objects.filter(report_versions__isnull=False).values(
        "subcontract__requested_test_id"
    )
    return (
        tests.exclude(sample__disposition__in=UNREPORTABLE_DISPOSITIONS)
        .exclude(pk__in=linked)
        .exclude(pk__in=linked_external)
    )


def _external_latest():
    """The current result of every test's active external subcontract (one active subcontract
    per test, by constraint)."""
    return SubcontractResult.objects.filter(
        subcontract__cancelled_at__isnull=True, number=F("subcontract__latest_number")
    )


def _narrow(queryset, field, ids):
    queryset = queryset.values(field)
    return queryset.filter(**{f"{field.removesuffix('_id')}__in": ids}) if ids else queryset


def _reported_q(ids=None):
    """A Q on a requested test: its current result, or its current external source, is cited by an
    issued report version (the schedule's Reported stage), as membership in two id sets."""
    issued_latest = _narrow(
        ResultRevision.objects.filter(
            number=F("result__latest_number"), report_versions__isnull=False
        ),
        "result__requested_test_id",
        ids,
    )
    external_reported = _narrow(
        _external_latest().filter(report_versions__isnull=False),
        "subcontract__requested_test_id",
        ids,
    )
    return Q(pk__in=issued_latest) | Q(pk__in=external_reported)


def order_has_outstanding_tests():
    """A Q on an order: it has a test the schedule lists as outstanding work (not reported, not on
    a sample rejected at receipt). The orders are one id set, computed once, not a subquery per
    order."""
    outstanding = (
        RequestedTest.objects.exclude(sample__disposition="reject")
        .exclude(_reported_q())
        .values("sample__order_id")
    )
    return Q(pk__in=outstanding)


def _stage_columns(ids=None):
    """`stage` and `latest_reported`, as expressions. Every fact they read is a set of test ids
    computed once and tested by membership, never a subquery correlated to each row. With `ids`
    each set is narrowed to those tests, for the few rows a page shows.

    PostgreSQL hashes such a set only in a WHERE clause, not in a selected column, where it reads
    the whole set again for every row. So lists, counts and filters use these as `alias`es
    (`scheduled_tests`) and only the rows shown are given the columns (`with_stage`)."""

    external_latest = _external_latest()

    def decided(**filters):
        return Q(
            pk__in=_narrow(external_latest.filter(**filters), "subcontract__requested_test_id", ids)
        )

    active_external = Q(
        pk__in=_narrow(
            Subcontract.objects.filter(cancelled_at__isnull=True), "requested_test_id", ids
        )
    )
    reported = _reported_q(ids)
    return {
        "latest_reported": ExpressionWrapper(reported, output_field=BooleanField()),
        "stage": Case(
            When(reported, then=Value("reported")),
            When(
                active_external & decided(review_decision="accepted"),
                then=Value("external_accepted"),
            ),
            When(
                active_external & decided(review_decision="rejected"),
                then=Value("external_rejected"),
            ),
            When(active_external & decided(review_decision=""), then=Value("external_entered")),
            When(active_external, then=Value("external_sent")),
            When(result__batch__isnull=True, then=Value("unbatched")),
            default=F("result__status"),
            output_field=CharField(),
        ),
    }


def scheduled_tests():
    """Requested tests that can be filtered, counted and sorted by their delivery `stage` and
    `latest_reported`, which are not selected columns (see `_stage_columns`); `with_stage` reads
    them for the rows shown. Nothing is joined for display: the schedule loads what its rows show
    for the page only (`SHOWN`), so the query the planner sees joins only what filters and
    sorting use."""
    return RequestedTest.objects.alias(**_stage_columns())


SHOWN = (
    "sample__order__project__client",
    "definition__method",
    "definition__analyte",
    "result__batch",
)


def shown(tests):
    """The rows of a page, in their order, loaded for display in one query that joins what they
    show and reads their `stage` and `latest_reported` for those tests only. A test withdrawn
    since the page was selected is left out."""
    tests = list(tests)
    ids = [test.pk for test in tests]
    found = {
        row.pk: row
        for row in RequestedTest.objects.filter(pk__in=ids)
        .select_related(*SHOWN)
        .annotate(**_stage_columns(ids))
    }
    return [found[pk] for pk in ids if pk in found]


def with_stage(tests):
    """Set `stage` and `latest_reported` on each of `tests` (instances), in one query that reads
    only those tests."""
    tests = list(tests)
    if tests:
        found = {
            row["pk"]: row
            for row in RequestedTest.objects.filter(pk__in=[t.pk for t in tests])
            .annotate(**_stage_columns([t.pk for t in tests]))
            .values("pk", "stage", "latest_reported")
        }
        for test in tests:
            test.stage = found[test.pk]["stage"]
            test.latest_reported = found[test.pk]["latest_reported"]
    return tests


def stage_of(test):
    """The delivery stage of one requested test."""
    return with_stage([RequestedTest.objects.get(pk=getattr(test, "pk", test))])[0].stage


def outstanding_tests(tests=None):
    """The schedule's default (Outstanding work) view of `tests` (every scheduled test by
    default): not reported and not on a sample rejected at receipt. The Clients and projects
    figures read it so they count what the schedule lists."""
    return (
        (scheduled_tests() if tests is None else tests)
        .exclude(stage="reported")
        .exclude(sample__disposition="reject")
    )


def schedule_response(request):
    try:
        grid = GridRequest.parse(request.GET, COLUMNS, "due_at")
    except ValueError as exc:
        return HttpResponseBadRequest(str(exc))
    data = request.GET.copy()
    form = ScheduleFilter(data)
    queryset = scheduled_tests()
    now = timezone.now()
    if form.is_valid():
        filters = form.cleaned_data
        if query := filters["q"]:
            queryset = queryset.filter(
                Q(sample__lab_id__icontains=query)
                | Q(sample__client_sample_id__icontains=query)
                | Q(sample__order__coc_reference__icontains=query)
                | Q(sample__order__project__name__icontains=query)
                | Q(sample__order__project__client__name__icontains=query)
                | Q(definition__analyte__name__icontains=query)
                | Q(definition__method__code__icontains=query)
            )
        for name, field in {
            "client": "sample__order__project__client",
            "method": "definition__method",
            "matrix": "sample__matrix",
            "disposition": "sample__disposition",
        }.items():
            if filters[name]:
                queryset = queryset.filter(**{field: filters[name]})
        stage = filters["stage"] or "open"
        if stage == "open":
            queryset = queryset.exclude(stage="reported")
        elif stage != "all":
            queryset = queryset.filter(stage=stage)
        queryset = apply_manager(
            queryset, filters["manager"], request.user, "sample__order__project"
        )
        if stage not in ("all", "reported") and not filters["disposition"]:
            # Work on a rejected sample is not in the house: Outstanding work and each specific
            # stage leave it out unless the disposition is chosen (the Laboratory dashboard counts
            # stages the same way, so its figure equals the list).
            queryset = queryset.exclude(sample__disposition="reject")
        if filters["issued"] == "never":
            queryset = never_issued(queryset)
        if condition := deadline_condition(filters["deadline"], now):
            queryset = queryset.filter(condition)
    else:
        queryset = queryset.none()
    page = grid.page(queryset, COLUMNS)
    chips = active_filters(request, form)
    labels = dict(STAGES)
    rows = shown(page)
    if page and not rows:
        # Every test on the page was withdrawn between the two reads: select the page again so
        # that the count and the empty state describe what is there now.
        page = grid.page(queryset, COLUMNS)
        rows = shown(page)
    page.object_list = rows
    external = dict(
        Subcontract.objects.filter(
            cancelled_at__isnull=True, requested_test_id__in=[item.pk for item in page]
        ).values_list("requested_test_id", "pk")
    )
    for item in page:
        item.external_subcontract_id = external.get(item.pk)
        item.stage_label = labels[item.stage]
        item.overdue = bool(item.sample.order.due_at and item.sample.order.due_at < now)
    return render(
        request,
        "receipt/schedule.html",
        {
            "page_title": "Delivery schedule",
            "page_obj": page,
            "filter_form": form,
            "sort": grid.sort,
            "per_page": grid.per_page,
            "q": grid.query,
            "active_filters": chips,
            **toolbar_context(
                form,
                chips,
                inline=("stage", "deadline", "client"),
                more=("method", "matrix", "disposition", "issued", "manager"),
                placeholder="Lab ID, client sample ID, chain of custody, client, analyte or method",
            ),
            "now": now,
        },
    )
