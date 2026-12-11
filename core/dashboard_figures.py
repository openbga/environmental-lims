"""The figures of the role dashboards (docs/product.md, "Next: role dashboards").

Each function takes the dashboards.Context and returns one queue: a label that links to an
existing list with the filter that produces the figure, the count of exactly that list, and its
oldest item, parts and note. A queue is built from the queryset the linked list builds for the
same filter, so the figure and the list cannot disagree, and it costs one aggregate query.
Nothing here decides who may see a figure: the page registration does, and the list still
authorizes every request.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from urllib.parse import urlencode

from django.db.models import Count, Min, OuterRef, Q, Subquery
from django.http import QueryDict
from django.urls import reverse
from django.utils import timezone
from django.utils.timesince import timesince, timeuntil

from analytical import mdl_services
from analytical import selectors as analytical
from analytical.models import ResultRevision
from commercial.models import Quote, Submission
from commercial.selectors import expected_shipments, quotes_with_latest, submissions_with_counts
from core import lab_profile, performance
from core.models import LabCertificate
from core.months import last_complete
from laboratory import training as training_service
from laboratory.models import TrainingRecord
from laboratory.selectors import (
    equipment_due,
    equipment_with_due,
    lots_with_state,
    nonconformances_with_state,
)
from receipt.models import Sample
from receipt.scheduling import STAGES, deadline_condition, never_issued, scheduled_tests
from receipt.storage import retention_elapsed
from receipt.subcontracts import (
    filter_subcontracts_by_state,
    subcontracts_with_decision,
)
from reporting.queries import report_deadline_condition, staff_reports

# The words of a queue's status pill while work is waiting, by tone.
STATUS = {
    "hold": "Needs a decision",
    "info": "Waiting",
    "progress": "In review",
    "warning": "Needs attention",
    "danger": "Overdue",
}
HOLDING_STATES = ("not_batched", "awaiting", "returned")  # the clocks that are still running


@dataclass(frozen=True)
class Part:
    """A part of a queue's count with its own link: `condition` selects it from the queue's
    rows, and the list it opens is the queue's list with `params` added."""

    label: str
    condition: Q
    params: dict


def _link(url, params):
    return f"{reverse(url)}?{urlencode(params)}" if params else reverse(url)


def _figure(label, count, url, params, *, oldest=None, tone="info", note="", status="", parts=()):
    return {
        "label": label,
        "count": count,
        "url": _link(url, params),
        "oldest_at": oldest,
        "tone": tone,
        "note": note,
        "status": status or STATUS[tone],
        "parts": list(parts),
        "counts": {},
    }


def queue(
    label,
    rows,
    url,
    params,
    *,
    oldest=None,
    tone="info",
    note="",
    status="",
    parts=(),
    counts=None,
    where=None,
):
    """One queue. `rows` is the queryset the list at `url` builds for `params`. One aggregate
    query gives the count, the oldest item (the earliest `oldest` field), each part and each
    entry of `counts` ({name: Q}, counted in the same query and returned as `figure["counts"]`
    for a note that has no list of its own). `where` narrows the figure itself (count, oldest and
    parts) to rows matching it while `counts` still see every row: one query for the figure and
    the count of what it leaves out."""
    totals = {"count": Count("pk", filter=where, distinct=True)}
    if oldest:
        totals["oldest"] = Min(oldest, filter=where)
    for index, part in enumerate(parts):
        condition = part.condition & where if where is not None else part.condition
        totals[f"part{index}"] = Count("pk", filter=condition, distinct=True)
    for name, condition in (counts or {}).items():
        totals[f"count_{name}"] = Count("pk", filter=condition, distinct=True)
    found = rows.aggregate(**totals)
    figure = _figure(
        label,
        found["count"],
        url,
        params,
        oldest=_as_moment(found.get("oldest")),
        tone=tone,
        note=note,
        status=status,
        parts=[
            {
                "label": part.label,
                "count": found[f"part{index}"],
                "url": _link(url, {**params, **part.params}),
            }
            for index, part in enumerate(parts)
        ],
    )
    figure["counts"] = {name: found[f"count_{name}"] for name in counts or {}}
    return figure


def _as_moment(value):
    """A date (a retention or expected-arrival date) as the start of that laboratory day, so a
    figure's "Oldest" reads the same whether the item has a date or a time."""
    if isinstance(value, date) and not isinstance(value, datetime):
        return timezone.make_aware(datetime.combine(value, time.min))
    return value


# ------------------------------------------------------------------------------- Bench

WORKLIST = "analytical:batch-worklist"


def _delivery_parts(ctx):
    """Overdue, due today and no delivery target, read against the order's delivery target the
    way the lists read the `deadline` filter (receipt.scheduling.deadline_condition)."""
    return [
        Part(label, deadline_condition(value, ctx.now), {"deadline": value})
        for label, value in (
            ("overdue", "overdue"),
            ("due today", "today"),
            ("with no delivery target", "unscheduled"),
        )
    ]


def not_batched(ctx):
    found = queue(
        "Tests not yet in a batch",
        analytical.worklist_queryset(status="not_batched"),
        WORKLIST,
        {"status": "not_batched"},
        oldest="sample__received_at",
        parts=_delivery_parts(ctx),
    )
    overdue = found["parts"][0]["count"]
    if overdue:
        found.update(tone="danger", status="Overdue")
    return found


def awaiting_entry(ctx):
    return queue(
        "In a batch, awaiting entry",
        analytical.worklist_queryset(status="awaiting"),
        WORKLIST,
        {"status": "awaiting"},
        oldest="sample__received_at",
    )


def entered_not_submitted(ctx):
    return queue(
        "Entered, not submitted",
        analytical.worklist_queryset(status="draft"),
        WORKLIST,
        {"status": "draft"},
        oldest="sample__received_at",
        status="Entered",
    )


def returned_for_correction(ctx):
    return queue(
        "Results returned for correction",
        analytical.with_returned_at(analytical.worklist_queryset(status="returned")),
        WORKLIST,
        {"status": "returned"},
        oldest="returned_at",
        tone="warning",
        status="Returned",
    )


def _holding_rows(ctx, status=""):
    return analytical.worklist_queryset(status=status, holding="at_risk")


def holding_at_risk(ctx, status="", label="Holding time at risk or expired"):
    """Holding time at risk or expired, with the expired part (the list's own `expired` filter).
    `status="not_batched"` limits it to tests not yet in a batch (Receipt)."""
    scope = {"status": status} if status else {}
    found = queue(
        label,
        _holding_rows(ctx, status),
        WORKLIST,
        {**scope, "holding": "at_risk"},
        status="At risk",
        tone="danger",
        parts=[Part("expired", Q(hold_deadline__lt=ctx.now), {"holding": "expired"})],
    )
    # A figure whose inputs the laboratory has not configured says so, rather than showing 0.
    if not found["count"]:
        running = analytical.worklist_queryset(status=status).filter(
            work_status__in=[status] if status else HOLDING_STATES
        )
        totals = running.aggregate(
            tests=Count("pk"), with_rule=Count("pk", filter=Q(hold_deadline__isnull=False))
        )
        if totals["tests"] and not totals["with_rule"]:
            found["note"] = "No holding-time rules apply to these tests."
    return found


def holding_time(ctx, status="", label="Holding time at risk or expired"):
    """The holding-time queue and the five tests with the nearest deadline, in the order of the
    list the table links to (worklist, `holding=at_risk`, sorted by holding deadline)."""
    found = holding_at_risk(ctx, status, label)
    nearest = _holding_rows(ctx, status).order_by(
        *analytical.ordering(analytical.WORKLIST_SORTS, "deadline")
    )[:5]
    rows = []
    for test in nearest:
        state, remaining = analytical.clock_state(test.hold_deadline, test.hold_warning, ctx.now)
        if state == "expired":
            when = f"Expired {timesince(test.hold_deadline, ctx.now)} ago"
        else:
            when = f"{timeuntil(test.hold_deadline, ctx.now)} left"
        rows.append(
            {
                "pk": test.pk,
                "sample": test.sample,
                "method": test.definition.method.code,
                "analyte": test.definition.analyte.name,
                "matrix": test.sample.matrix,
                "deadline": test.hold_deadline,
                "state": "Expired" if state == "expired" else "At risk",
                "tone": "danger" if state == "expired" else "warning",
                "when": when,
            }
        )
    scope = {"status": status} if status else {}
    table = {
        "title": "Nearest holding deadlines",
        "url": _link(WORKLIST, {**scope, "holding": "at_risk", "sort": "deadline"}),
        "rows": rows,
    }
    return {"queues": [found], "table": table}


NOT_BATCHED_HOLDING = "Holding time at risk or expired, not yet in a batch"


def holding_not_batched(ctx):
    """Receipt: the holding-time figure limited to tests not yet in a batch, with the five
    nearest (the Bench figure's own reading, narrowed by the list's `status=not_batched`)."""
    return holding_time(ctx, "not_batched", NOT_BATCHED_HOLDING)


def page_qc_findings():
    """The QC findings of the open batches (the QC figures) and of the batches with a submitted
    result (what holds a batch in review), both kinds, evaluated once for the page: each finding
    carries its batch's status (analytical.selectors.QCFindings)."""
    submitted = ResultRevision.objects.filter(status="submitted").values("batch_id")
    return analytical.qc_findings(
        scope=Q(qc_sample__batch__status="open") | Q(qc_sample__batch__in=submitted)
    )


def qc_failure_queues(ctx):
    """One queue per batch kind. A batch whose measurements could not be evaluated because a
    measure has no active limit is not a failure and stays out of the count; the queue says how
    many such batches there are, so a plain 0 is never mistaken for "checked and passing"."""
    findings = ctx.qc_findings
    queues = []
    for kind, label, url in (
        ("analytical", "Open analytical batches with a QC failure", "analytical:batch-list"),
        ("preparation", "Open preparation batches with a QC failure", "analytical:prep-list"),
    ):
        created = [
            made
            for batch_kind, made, status in findings.failing.values()
            if batch_kind == kind and status == "open"
        ]
        unevaluated = sum(
            1
            for batch_kind, _, status in findings.unconfigured.values()
            if batch_kind == kind and status == "open"
        )
        note = ""
        if unevaluated:
            note = (
                f"{unevaluated} batch{'es' if unevaluated != 1 else ''} could not be checked: "
                "QC limits are not configured."
            )
        queues.append(
            _figure(
                label,
                len(created),
                url,
                {"status": "open", "qc": "failed"},
                oldest=min(created, default=None),
                tone="warning",
                status="Needs a disposition",
                note=note,
            )
        )
    return {"queues": queues}


def equipment_overdue(ctx):
    return queue(
        "Equipment calibration or maintenance overdue",
        equipment_due(equipment_with_due(), "overdue", ctx.today, 30),
        "laboratory:equipment-list",
        {"due": "overdue"},
        tone="danger",
    )


def lots_expired(ctx):
    return queue(
        "Standards and reagents expired but still on hand",
        lots_with_state(today=ctx.today).filter(
            status="active", expires_on__lt=ctx.today, quantity_on_hand__gt=0
        ),
        "laboratory:lot-list",
        {"state": "expired"},
        tone="danger",
    )


# ------------------------------------------------------------------------------- Receipt


def expected_shipments_due(ctx):
    """Accepted submissions with planned samples not yet received whose expected arrival is today
    or earlier; the late part is before today. The submission list's `arrival` filter."""
    rows = expected_shipments(
        submissions_with_counts(Submission.objects.exclude(status=Submission.Status.DRAFT)),
        "due",
        ctx.today,
    )
    found = queue(
        "Expected shipments",
        rows,
        "commercial:submission-list",
        {"arrival": "due"},
        oldest="expected_arrival",
        parts=[Part("late", Q(expected_arrival__lt=ctx.today), {"arrival": "late"})],
        note="Accepted, with samples not yet received.",
        status="Expected",
    )
    # A shipment with no expected arrival cannot be placed in time: say so in words.
    undated = (
        submissions_with_counts(Submission.objects.filter(status=Submission.Status.ACCEPTED))
        .filter(pending_count__gt=0, expected_arrival__isnull=True)
        .count()
    )
    if undated:
        found["note"] += (
            f" {undated} accepted submission{'s have' if undated != 1 else ' has'} "
            "no expected arrival."
        )
    return found


def retention_elapsed_samples(ctx):
    """Stored samples whose retention date has passed and that have no disposal hold: the
    sample storage list's `elapsed` state."""
    return queue(
        "Samples past their retention date awaiting disposal",
        retention_elapsed(Sample.objects.all(), ctx.today),
        "receipt:storage-list",
        {"state": "elapsed"},
        oldest="storage_record__retention_until",
        tone="warning",
        status="Retention elapsed",
    )


# -------------------------------------------------------------------------------- Review


def _review_rows(ctx, **filters):
    return analytical.review_queue_queryset(
        ctx.user, actionable=True, now=ctx.now, can_review=ctx.has("reviewer"), **filters
    )


def review_batches(ctx):
    """Batches with a result this reviewer may review, and the part held by QC or holding time
    (the review list's `actionable` and `state=held`). A note counts the batches holding only
    the reviewer's own results, which the unfiltered list also shows: one query counts both."""
    everyone = analytical.review_queue_queryset(ctx.user, can_review=ctx.has("reviewer"))
    actionable = Q(reviewable__gt=0) if ctx.has("reviewer") else Q(pk__isnull=True)
    held = analytical.review_held_batch_ids(
        list(everyone.filter(actionable).values_list("pk", flat=True)),
        ctx.user,
        findings=ctx.qc_findings,
    )
    found = queue(
        "Batches awaiting technical review",
        everyone,
        "analytical:review-list",
        {"actionable": "you"},
        oldest="oldest_submitted",
        tone="progress",
        where=actionable,
        counts={"own": Q(reviewable__lte=0)},
        # (an empty IN inside an aggregate filter would empty the whole count)
        parts=[
            Part(
                "held by QC or holding time",
                Q(pk__in=held) if held else Q(pk__isnull=True),
                {"state": "held"},
            )
        ],
    )
    if own_only := found["counts"]["own"]:
        found["note"] = (
            f"{own_only} more hold only results you entered; another reviewer must review them."
        )
    return found


def review_due(ctx):
    """Batches awaiting this reviewer with a result they may review whose order is overdue or
    due today (the review list's `actionable` and `deadline` filters, tested on the same current
    results the person may review); the parts split the two. The deadline readings are annotated
    on the actionable rows first (a correlated Exists cannot be counted inside the aggregate),
    which also gives, in the same query, the batches whose results have no delivery target."""
    rows = _review_rows(ctx).annotate(
        is_overdue=analytical.review_deadline_exists("overdue", ctx.now, ctx.user),
        is_due_today=analytical.review_deadline_exists("today", ctx.now, ctx.user),
        is_unscheduled=analytical.review_deadline_exists("unscheduled", ctx.now, ctx.user),
    )
    found = queue(
        "Awaiting review and due today or overdue",
        rows,
        "analytical:review-list",
        {"actionable": "you", "deadline": "due"},
        oldest="oldest_submitted",
        tone="danger",
        status="Due",
        where=Q(is_overdue=True) | Q(is_due_today=True),
        counts={"unscheduled": Q(is_unscheduled=True)},
        parts=[
            Part("overdue", Q(is_overdue=True), {"deadline": "overdue"}),
            Part("due today", Q(is_due_today=True), {"deadline": "today"}),
        ],
    )
    # Results whose order has no delivery target cannot be counted as due: say so.
    if unscheduled := found["counts"]["unscheduled"]:
        found["note"] = (
            f"{unscheduled} batch{'es' if unscheduled != 1 else ''} awaiting you "
            f"ha{'ve' if unscheduled != 1 else 's'} results with no delivery target."
        )
    return found


def mdl_awaiting_review(ctx):
    """MDL studies whose newest calculation this reviewer may review now: the MDL list's
    `actionable` filter, which is mdl_services.reviewable_study_ids, the gate of the review
    service (not the calculator or an input contributor, not stale)."""
    ids = mdl_services.reviewable_study_ids(ctx.user, ctx.has("reviewer"))
    return queue(
        "MDL calculations awaiting review",
        analytical.filter_mdl_studies(
            analytical.mdl_studies_with_basis(), state="pending_review"
        ).filter(pk__in=ids),
        "analytical:mdl-list",
        {"state": "pending_review", "actionable": "you"},
        oldest="pending_calculated_at",
        tone="progress",
        status="In review",
    )


def mdl_past_recalculation(ctx):
    """MDL studies whose adopted or retained calculation is more than thirteen months old."""
    return queue(
        "MDL studies past 13 months",
        analytical.past_recalculation(analytical.mdl_studies_with_basis(), ctx.now),
        "analytical:mdl-list",
        {"due": "overdue"},
        tone="danger",
        status="Past due",
    )


def quality_records(ctx):
    """MDL studies past 13 months and equipment overdue, with a link to Lab overview, which
    counts lots, nonconformances and training."""
    return {
        "queues": [mdl_past_recalculation(ctx), equipment_overdue(ctx)],
        "links": [
            {
                "label": "Lab overview: lots, nonconformances and training",
                "url": reverse("laboratory:overview"),
            }
        ],
    }


# ------------------------------------------------------------------------------- Release


def _report_parts(ctx):
    return [
        Part(label, Q(report_deadline_condition(value, ctx.now)), {"deadline": value})
        for label, value in (
            ("overdue", "overdue"),
            ("due today", "today"),
            ("with no delivery target", "unscheduled"),
        )
    ]


def ready_reports(ctx):
    """Draft reports this person could release now: ready (never issued, every test approved or
    accepted from an external source) and passing the release service's own gate
    (reporting.queries.releasable_reports, shared with the report list's `actionable` filter).
    The parts split overdue, due today and no target by the earliest delivery target among the
    report's orders, and a note counts those for clients with an account-hold notice."""
    found = queue(
        "Draft reports ready to release",
        staff_reports(
            QueryDict("attention=ready&actionable=you"), actor=ctx.user, can_release=ctx.can_release
        )[2],
        "reporting:report-list",
        {"attention": "ready", "actionable": "you"},
        oldest="created_at",
        tone="progress",
        status="Ready",
        parts=_report_parts(ctx),
        counts={"hold": Q(project__client__account_hold=True)},
    )
    if held := found["counts"]["hold"]:
        found["note"] = f"{held} for client{'s' if held != 1 else ''} with an account hold notice."
    return found


def unapproved_reports(ctx):
    return queue(
        "Draft reports with unapproved tests",
        staff_reports(QueryDict("attention=unapproved"))[2],
        "reporting:report-list",
        {"attention": "unapproved"},
        oldest="created_at",
        tone="warning",
        status="Not ready",
    )


def approved_awaiting_report(ctx):
    """Approved tests never linked to any issued report version, on samples that can be reported
    (the delivery schedule's Approved stage with its `issued=never` filter), with the overdue,
    due-today and no-target parts and the oldest approval."""
    approved_at = (
        ResultRevision.objects.filter(
            result_id=OuterRef("result__pk"), number=OuterRef("result__latest_number")
        )
        .order_by()
        .values("reviewed_at")[:1]
    )
    rows = never_issued(scheduled_tests().filter(stage="approved")).annotate(
        approved_at=Subquery(approved_at)
    )
    return queue(
        "Approved tests awaiting a report",
        rows,
        "receipt:schedule",
        {"stage": "approved", "issued": "never"},
        oldest="approved_at",
        parts=[
            Part(label, deadline_condition(value, ctx.now), {"deadline": value})
            for label, value in (
                ("overdue", "overdue"),
                ("due today", "today"),
                ("with no delivery target", "unscheduled"),
            )
        ],
        status="Approved",
    )


# ---------------------------------------------------------------------------- Laboratory

# The delivery schedule's stages of work still in the house: not the filters (outstanding, all)
# and not the work already reported.
IN_HOUSE_STAGES = [(key, label) for key, label in STAGES if key not in ("open", "all", "reported")]


def _in_house():
    """Tests not yet reported on samples that were not rejected: what the delivery schedule lists
    for any one stage (and, as Outstanding work, together)."""
    return scheduled_tests().exclude(stage="reported").exclude(sample__disposition="reject")


def in_house_totals(ctx):
    """Every in-house figure of the Laboratory page from one query: each stage's tests, overdue
    part and oldest receipt, and the tests overdue and due today with their oldest target."""
    overdue = deadline_condition("overdue", ctx.now)
    today = deadline_condition("today", ctx.now)
    totals = {
        "overdue_count": Count("pk", filter=overdue),
        "overdue_oldest": Min("sample__order__due_at", filter=overdue),
        "today_count": Count("pk", filter=today),
        "today_oldest": Min("sample__order__due_at", filter=today),
    }
    for key, _ in IN_HOUSE_STAGES:
        here = Q(stage=key)
        totals[f"{key}_count"] = Count("pk", filter=here)
        totals[f"{key}_overdue"] = Count("pk", filter=here & overdue)
        totals[f"{key}_oldest"] = Min("sample__received_at", filter=here)
    return _in_house().aggregate(**totals)


def work_in_house(ctx):
    """One station per delivery-schedule stage: the tests in it, the overdue part by the order's
    delivery target and the oldest by sample receipt."""
    found = ctx.in_house
    queues = []
    for key, label in IN_HOUSE_STAGES:
        late = found[f"{key}_overdue"]
        figure = _figure(
            label,
            found[f"{key}_count"],
            "receipt:schedule",
            {"stage": key},
            oldest=found[f"{key}_oldest"],
            tone="danger" if late else "info",
            status="Overdue" if late else "In house",
        )
        figure["parts"] = [
            {
                "label": "overdue",
                "count": late,
                "url": _link("receipt:schedule", {"stage": key, "deadline": "overdue"}),
            }
        ]
        queues.append(figure)
    return {"queues": queues}


def deadline_figures(ctx):
    """Tests past their delivery target and tests due today (not reported, not rejected): the
    delivery schedule's `deadline=overdue` and `deadline=today`. A target earlier today that has
    passed is in both."""
    found = ctx.in_house
    return {
        "queues": [
            _figure(
                "Tests past their delivery target",
                found["overdue_count"],
                "receipt:schedule",
                {"deadline": "overdue"},
                oldest=found["overdue_oldest"],
                tone="danger",
            ),
            _figure(
                "Tests due today",
                found["today_count"],
                "receipt:schedule",
                {"deadline": "today"},
                oldest=found["today_oldest"],
                tone="warning",
                status="Due today",
                note="A target earlier today that has passed is also counted as overdue.",
            ),
        ]
    }


def nonconformances_overdue(ctx):
    return queue(
        "Nonconformances overdue",
        nonconformances_with_state(today=ctx.today).filter(is_overdue=True),
        "laboratory:nc-list",
        {"overdue": "yes"},
        oldest="due_on",
        tone="danger",
    )


def training_attention(ctx):
    """Staff training records expired or expiring within 30 days (the training list's
    `state=attention` for an account that sees every staff member's records)."""
    horizon = ctx.today + timedelta(days=30)
    rows = training_service.with_state(TrainingRecord.objects.all(), today=ctx.today)
    return queue(
        "Staff training records expired or expiring within 30 days",
        rows.filter(is_renewed=False).filter(
            Q(state="expired") | Q(state="current", expires_on__lte=horizon)
        ),
        "laboratory:training-list",
        {"state": "attention"},
        tone="warning",
        status="Due",
    )


def laboratory_records(ctx):
    """Nonconformances, equipment, MDL studies and staff training, with the link to Lab overview
    for the lots and standards that used to be on this page as a figure."""
    return {
        "queues": [
            nonconformances_overdue(ctx),
            equipment_overdue(ctx),
            mdl_past_recalculation(ctx),
            training_attention(ctx),
        ],
        "links": [
            {
                "label": "Lab overview: lots and standards",
                "url": reverse("laboratory:overview"),
            }
        ],
    }


def certificates_attention(ctx):
    """Laboratory certificates expired or ending within 60 days (the laboratory profile's
    `state=attention`). A certificate marked for printing that has expired is left off new
    reports; the note counts those. With no certificates recorded the figure says so."""
    found = queue(
        "Laboratory certificates expired or ending within 60 days",
        LabCertificate.objects.all(),
        "lab-profile",
        {"state": "attention"},
        tone="warning",
        status="Needs attention",
        where=lab_profile.attention_condition(ctx.today),
        counts={
            "all": Q(),
            "left_off": Q(show_on_reports=True, valid_until__lt=ctx.today),
        },
    )
    if not found["counts"]["all"]:
        found["note"] = "No certificates are recorded in the laboratory profile."
    elif left_off := found["counts"]["left_off"]:
        found["note"] = (
            f"{left_off} marked for printing {'is' if left_off == 1 else 'are'} expired "
            "and left off new reports."
        )
    return found


def delivery_last_month(ctx):
    """The Laboratory performance headline: the orders delivered on time in the last complete
    month, which open the Orders list for that month and delivery, with the late and no-target
    counts as parts. The page itself is Laboratory performance."""
    month = last_complete(ctx.now)
    cell = performance.last_month_on_time(month)
    extra = cell.extra
    key = month.key
    figure = _figure(
        f"Orders delivered on time in {month.label}",
        cell.numerator,
        "receipt:order-list",
        {"delivered": key, "delivery": "on_time"},
        status="On time",
        parts=[
            {
                "label": "delivered late",
                "count": extra["late"],
                "url": _link("receipt:order-list", {"delivered": key, "delivery": "late"}),
            },
            {
                "label": "delivered with no target",
                "count": extra["no_target"],
                "url": _link("receipt:order-list", {"delivered": key, "delivery": "no_target"}),
            },
        ],
    )
    if cell.denominator:
        figure["note"] = f"{cell.numerator} of {cell.denominator} delivered with a target"
        figure["note"] += f" ({cell.share}%)." if cell.share is not None else "."
    elif extra["delivered"]:
        figure["note"] = "No delivered order had a delivery target, so there is no share."
    else:
        figure["note"] = f"No order was delivered in {month.label}."
    return {
        "queues": [figure],
        "links": [{"label": "Laboratory performance", "url": reverse("laboratory-performance")}],
    }


# ------------------------------------------------------- queues the other pages carry over


def samples_on_hold(ctx):
    return queue(
        "Samples on hold at receipt",
        Sample.objects.filter(disposition="hold"),
        "receipt:sample-list",
        {"disposition": "hold"},
        oldest="received_at",
        tone="hold",
        note="Each needs a disposition decision.",
    )


def submissions_to_accept(ctx):
    return queue(
        "Client submissions to accept",
        Submission.objects.filter(status=Submission.Status.SUBMITTED),
        "commercial:submission-list",
        {"status": Submission.Status.SUBMITTED},
        oldest="submitted_at",
    )


def past_target(ctx):
    return queue(
        "Tests past their delivery target",
        scheduled_tests()
        .exclude(stage="reported")
        .exclude(sample__disposition="reject")
        .filter(sample__order__due_at__lt=ctx.now),
        "receipt:schedule",
        {"deadline": "overdue"},
        oldest="sample__order__due_at",
        tone="danger",
    )


def draft_quotes(ctx):
    return queue(
        "Draft quotes",
        quotes_with_latest().filter(status=Quote.Status.DRAFT),
        "commercial:quote-list",
        {"status": Quote.Status.DRAFT},
        oldest="created_at",
    )


def batches_for_review(ctx):
    """Batches with a result this reviewer may review: the list's `actionable` filter. A note
    counts the batches that hold only the reviewer's own results (the unfiltered list shows
    those too); another reviewer must review them."""
    found = queue(
        "Batches awaiting technical review",
        analytical.review_queue_queryset(ctx.user, actionable=True),
        "analytical:review-list",
        {"actionable": "you"},
        oldest="oldest_submitted",
        tone="progress",
    )
    own_only = analytical.review_queue_queryset(ctx.user).filter(reviewable__lte=0).count()
    if own_only:
        found["note"] = (
            f"{own_only} more hold only results you entered; another reviewer must review them."
        )
    return found


def external_for_review(ctx):
    """External results this reviewer may review: the subcontract list's `actionable` filter
    (reviewable_by: the reviewer role, a source still awaiting a decision, not their own entry).
    A note counts the ones they entered, which the unfiltered list also shows; one query counts
    both."""
    unreviewed = filter_subcontracts_by_state(subcontracts_with_decision(), "unreviewed")
    entered = Q(latest_entered_by=ctx.user.pk)
    found = queue(
        "External source results awaiting review",
        unreviewed if ctx.has("reviewer") else unreviewed.none(),
        "receipt:subcontract-list",
        {"state": "unreviewed", "actionable": "you"},
        tone="progress",
        where=~entered,
        counts={"own": entered},
    )
    if own_external := found["counts"]["own"]:
        found["note"] = (
            f"{own_external} more were entered by you; another reviewer must review them."
        )
    return found


def draft_reports(ctx):
    return queue(
        "Draft reports",
        staff_reports(QueryDict("status=draft"))[2],
        "reporting:report-list",
        {"status": "draft"},
        oldest="created_at",
    )


def changed_reports(ctx):
    return queue(
        "Issued reports with changed results",
        staff_reports(QueryDict("attention=changed"))[2],
        "reporting:report-list",
        {"attention": "changed"},
        status="Changed",
        tone="warning",
        note="A change after issue needs an amended version.",
    )


def my_nonconformances(ctx):
    return queue(
        "Nonconformances assigned to me",
        nonconformances_with_state(today=ctx.today).filter(owner=ctx.user).exclude(status="closed"),
        "laboratory:nc-list",
        {"status": "not_closed", "owner": "me"},
        status="Open",
        tone="warning",
    )


def my_training(ctx):
    horizon = ctx.today + timedelta(days=30)
    mine = training_service.with_state(
        TrainingRecord.objects.filter(staff=ctx.user), today=ctx.today
    )
    return queue(
        "My training records expired or expiring within 30 days",
        mine.filter(is_renewed=False).filter(
            Q(state="expired") | Q(state="current", expires_on__lte=horizon)
        ),
        "laboratory:training-list",
        {"state": "attention", "staff": ctx.user.pk},
        tone="warning",
        status="Due",
    )


def recent_samples():
    """The ten newest received samples (Receipt)."""
    return Sample.objects.select_related("order__project__client")[:10]
