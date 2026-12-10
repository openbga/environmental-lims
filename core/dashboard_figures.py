"""The figures of the role dashboards (docs/product.md, "Next: role dashboards").

Each function takes the dashboards.Context and returns one queue: a label that links to an
existing list with the filter that produces the figure, the count of exactly that list, and its
oldest item, parts and note. A queue is built from the queryset the linked list builds for the
same filter, so the figure and the list cannot disagree, and it costs one aggregate query.
Nothing here decides who may see a figure: the page registration does, and the list still
authorizes every request.
"""

from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlencode

from django.db.models import Count, Min, Q
from django.http import QueryDict
from django.urls import reverse
from django.utils.timesince import timesince, timeuntil

from analytical import selectors as analytical
from commercial.models import Quote, Submission
from commercial.selectors import quotes_with_latest
from laboratory import training as training_service
from laboratory.models import TrainingRecord
from laboratory.selectors import (
    equipment_due,
    equipment_with_due,
    lots_with_state,
    nonconformances_with_state,
)
from receipt.models import Sample
from receipt.scheduling import deadline_condition, scheduled_tests
from receipt.subcontracts import (
    filter_subcontracts_by_state,
    reviewable_by,
    subcontracts_with_decision,
)
from reporting.queries import staff_reports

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
    }


def queue(label, rows, url, params, *, oldest=None, tone="info", note="", status="", parts=()):
    """One queue. `rows` is the queryset the list at `url` builds for `params`. One aggregate
    query gives the count, the oldest item (the earliest `oldest` field) and each part."""
    totals = {"count": Count("pk", distinct=True)}
    if oldest:
        totals["oldest"] = Min(oldest)
    for index, part in enumerate(parts):
        totals[f"part{index}"] = Count("pk", filter=part.condition, distinct=True)
    found = rows.aggregate(**totals)
    return _figure(
        label,
        found["count"],
        url,
        params,
        oldest=found.get("oldest"),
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


def _holding_rows(ctx):
    return analytical.worklist_queryset(holding="at_risk")


def holding_at_risk(ctx):
    """Holding time at risk or expired, with the expired part (the list's own `expired` filter)."""
    rows = _holding_rows(ctx)
    found = queue(
        "Holding time at risk or expired",
        rows,
        WORKLIST,
        {"holding": "at_risk"},
        status="At risk",
        tone="danger",
        parts=[Part("expired", Q(hold_deadline__lt=ctx.now), {"holding": "expired"})],
    )
    # A figure whose inputs the laboratory has not configured says so, rather than showing 0.
    if not found["count"]:
        running = analytical.worklist_queryset().filter(work_status__in=HOLDING_STATES)
        totals = running.aggregate(
            tests=Count("pk"), with_rule=Count("pk", filter=Q(hold_deadline__isnull=False))
        )
        if totals["tests"] and not totals["with_rule"]:
            found["note"] = "No holding-time rules apply to these tests."
    return found


def holding_time(ctx):
    """The holding-time queue and the five tests with the nearest deadline, in the order of the
    list the table links to (worklist, `holding=at_risk`, sorted by holding deadline)."""
    found = holding_at_risk(ctx)
    nearest = _holding_rows(ctx).order_by(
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
    table = {
        "title": "Nearest holding deadlines",
        "url": _link(WORKLIST, {"holding": "at_risk", "sort": "deadline"}),
        "rows": rows,
    }
    return {"queues": [found], "table": table}


def open_qc_findings():
    """The QC findings of open batches, both kinds (analytical.selectors.QCFindings)."""
    return analytical.qc_findings(status="open")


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
        created = [made for batch_kind, made in findings.failing.values() if batch_kind == kind]
        unevaluated = sum(
            1 for batch_kind, _ in findings.unconfigured.values() if batch_kind == kind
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
    """External results this reviewer may review: the list's `actionable` filter. A note counts
    the ones they entered themselves, which the unfiltered list also shows."""
    unreviewed = filter_subcontracts_by_state(subcontracts_with_decision(), "unreviewed")
    found = queue(
        "External source results awaiting review",
        reviewable_by(unreviewed, ctx.user),
        "receipt:subcontract-list",
        {"state": "unreviewed", "actionable": "you"},
        tone="progress",
    )
    own_external = unreviewed.filter(latest_entered_by=ctx.user.pk).count()
    if own_external:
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
