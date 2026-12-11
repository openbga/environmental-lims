"""Read queries for the worklist, batch pages and review queue (pages only; no writes)."""

import re
from dataclasses import dataclass

from django.db.models import (
    Case,
    CharField,
    Count,
    DateTimeField,
    DurationField,
    Exists,
    ExpressionWrapper,
    F,
    Max,
    Min,
    OuterRef,
    Q,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Cast
from django.utils import timezone

from accounts.roles import has_role
from core.models import AuditEvent
from core.sql import InSet
from receipt.models import RequestedTest, Subcontract
from receipt.scheduling import deadline_condition

from . import mdl
from .holding import for_analyte
from .independence import own_work_q
from .models import (
    Batch,
    BatchEquipmentCheck,
    HoldingTimeRule,
    ImportProfile,
    MDLCalculation,
    MDLStudy,
    QCCorrectiveAction,
    QCLimit,
    QCMeasure,
    QCMeasurement,
    Result,
    ResultRevision,
)
from .qc import (
    APPLICABLE_MEASURES,
    FAIL,
    NOT_EVALUATED,
    PASS,
    evaluate_stored,
    measurement_issue_key,
)

EQUIPMENT_CHECKS_SHOWN = 50


def equipment_check_context(batch):
    """Template context for the batch's equipment use checks: the newest evidence rows, their
    total and whether the laboratory's setting is on now. Staff pages only."""
    from laboratory.models import EquipmentSetting

    checks = BatchEquipmentCheck.objects.filter(batch=batch)
    return {
        "equipment_checks": list(checks.select_related("checked_by")[:EQUIPMENT_CHECKS_SHOWN]),
        "equipment_check_count": checks.count(),
        "use_checks_on": EquipmentSetting.current().use_checks,
    }


def batch_import_history(batch):
    """One metadata row per confirmed import, including imports that predate file storage."""
    return (
        AuditEvent.objects.filter(
            object_type=batch._meta.label_lower,
            object_id=str(batch.pk),
            action="batch.results_imported",
        )
        .order_by("-occurred_at", "-pk")
        .values(
            "occurred_at",
            filename=F("after__filename"),
            worksheet=F("after__worksheet"),
            imported_by=F("actor__username"),
            size=F("after__file_bytes"),
            source_pk=F("import_source_file__pk"),
            stored=F("after__source_file_stored"),
        )
    )


# "B-000123", "B123" or "123"; batch numbers start at 1.
BATCH_NUMBER = re.compile(r"^(?:B-?)?0*(\d+)$", re.IGNORECASE)

WORK_STATUS_LABELS = {
    "external": "Sent to an external laboratory",
    "not_batched": "Not in a batch",
    "awaiting": "Awaiting entry",
    "draft": "Entered",
    "submitted": "Awaiting review",
    "returned": "Returned",
    "approved": "Approved",
}
# "hold" is reserved for samples held at receipt; awaiting review is progress.
WORK_STATUS_TONES = {
    "external": "neutral",
    "not_batched": "neutral",
    "awaiting": "neutral",
    "draft": "info",
    "submitted": "progress",
    "returned": "warning",
    "approved": "success",
}
# Sort whitelists: stable key -> ORM fields (a "-" prefix on the key sorts descending).
WORKLIST_SORTS = {
    "deadline": ("hold_deadline", "sample__lab_id"),
    "lab_id": ("sample__lab_id", "definition__analyte__name"),
    "received": ("sample__received_at",),
    "analyte": ("definition__analyte__name", "sample__lab_id"),
    "returned": ("returned_at",),
}


def ordering(sorts, sort):
    """ORM ordering for a whitelisted sort key, nulls last, with a stable primary-key tie-break."""
    fields = sorts[sort.removeprefix("-")]
    descending = sort.startswith("-")
    return [
        (F(f).desc(nulls_last=True) if descending else F(f).asc(nulls_last=True)) for f in fields
    ] + ["pk"]


def with_holding_deadline(qs):
    """Annotate requested tests with the collection-based hold limit, warning and deadline: the
    shortest active collection-start rule that applies to the test's method, matrix and analyte
    (holding.for_analyte decides which rules apply)."""
    rules = for_analyte(
        HoldingTimeRule.objects.filter(
            method=OuterRef("definition__method"),
            matrix=OuterRef("definition__matrix"),
            start_event="collection",
        ),
        OuterRef("definition__analyte"),
    ).order_by("duration", "pk")
    return qs.annotate(
        hold_limit=Subquery(rules.values("duration")[:1], output_field=DurationField()),
        hold_warning=Subquery(rules.values("warning_window")[:1], output_field=DurationField()),
    ).annotate(
        hold_deadline=ExpressionWrapper(
            F("sample__collected_at") + F("hold_limit"), output_field=DateTimeField()
        )
    )


def worklist_queryset(
    *,
    q="",
    method=None,
    matrix="",
    status="",
    holding="",
    deadline="",
    client=None,
    batch_id=None,
    received_from=None,
    received_to=None,
):
    """Requested tests with derived work status and the collection-based holding deadline.

    `deadline` is a delivery-schedule value (overdue, today, week, unscheduled) read against the
    order's delivery target. Tests not in a batch leave out rejected samples: nothing can be
    done with them at the bench.

    Preparation-based clocks are evaluated once a batch records preparation."""
    now = timezone.now()
    qs = with_holding_deadline(
        RequestedTest.objects.select_related(
            "sample__order__project__client",
            "definition__analyte",
            "definition__method",
            "result__batch",
        )
        .annotate(external=_on_active_subcontract())
        .annotate(
            work_status=Case(
                When(external=True, then=Value("external")),
                When(result__isnull=True, then=Value("not_batched")),
                When(
                    result__status="awaiting", result__batch__isnull=True, then=Value("not_batched")
                ),
                default=F("result__status"),
                output_field=CharField(),
            )
        )
    )
    if q:
        qs = qs.filter(
            Q(sample__lab_id__icontains=q)
            | Q(sample__client_sample_id__icontains=q)
            | Q(sample__order__project__client__name__icontains=q)
            | Q(sample__order__project__name__icontains=q)
            | Q(sample__order__coc_reference__icontains=q)
            | Q(definition__analyte__name__icontains=q)
        )
    if client:
        qs = qs.filter(sample__order__project__client=client)
    if batch_id:
        qs = qs.filter(result__batch_id=batch_id)
    if received_from:
        qs = qs.filter(sample__received_at__date__gte=received_from)
    if received_to:
        qs = qs.filter(sample__received_at__date__lte=received_to)
    if method:
        qs = qs.filter(definition__method=method)
    if matrix:
        qs = qs.filter(definition__matrix=matrix)
    if status in WORK_STATUS_LABELS:
        qs = qs.filter(work_status=status)
        if status == "not_batched":
            qs = qs.exclude(sample__disposition="reject")
    elif status != "all":
        qs = qs.exclude(work_status="approved")
    if condition := deadline_condition(deadline, now):
        qs = qs.filter(condition)
    if holding in ("expired", "at_risk"):
        running = qs.filter(
            work_status__in=["not_batched", "awaiting", "returned"], hold_deadline__isnull=False
        )
        expired = Q(hold_deadline__lt=now)
        at_risk = Q(
            hold_deadline__gte=now,
            hold_warning__isnull=False,
            hold_deadline__lte=now + F("hold_warning"),
        )
        qs = running.filter(expired if holding == "expired" else expired | at_risk)
    return qs


def with_returned_at(qs):
    """Age of the current return, shared by the dashboard and worklist ordering."""
    current_return = (
        ResultRevision.objects.filter(
            result_id=OuterRef("result__pk"),
            number=OuterRef("result__latest_number"),
            status=ResultRevision.Status.RETURNED,
        )
        .order_by()
        .values("reviewed_at")
    )
    return qs.annotate(
        returned_at=Case(When(work_status="returned", then=Subquery(current_return[:1])))
    )


def attach_worklist_returns(tests):
    """Load return details in one query for the returned rows on this page."""
    returned = {rt.result.pk: rt for rt in tests if rt.work_status == "returned"}
    if returned:
        revisions = (
            ResultRevision.objects.filter(
                result_id__in=returned,
                number=F("result__latest_number"),
                status=ResultRevision.Status.RETURNED,
            )
            .order_by()
            .select_related("reviewed_by")
            .only("result_id", "number", "reviewed_at", "review_note", "reviewed_by__username")
        )
        for revision in revisions:
            rt = returned[revision.result_id]
            if revision.number == rt.result.latest_number:
                rt.returned_revision = revision


def clock_state(deadline, warning, now=None):
    """('expired'|'at_risk'|'within', remaining timedelta) for a running collection clock."""
    now = now or timezone.now()
    remaining = deadline - now
    if remaining.total_seconds() < 0:
        return "expired", remaining
    if warning is not None and remaining <= warning:
        return "at_risk", remaining
    return "within", remaining


def _on_active_subcontract():
    """True for requested tests currently sent to an external laboratory."""
    return Exists(
        Subcontract.objects.filter(requested_test=OuterRef("pk"), cancelled_at__isnull=True)
    )


def eligible_tests_for_batch(batch):
    """Requested tests that can be added to the batch now."""
    return with_holding_deadline(
        RequestedTest.objects.filter(
            definition__method_id=batch.method_id,
            definition__matrix=batch.matrix,
            definition__is_active=True,
            sample__matrix=batch.matrix,
        )
        .exclude(sample__disposition__in=["hold", "reject"])
        .exclude(sample__storage_record__disposed_at__isnull=False)
        .exclude(_on_active_subcontract())
        .exclude(result__batch=batch)
        .exclude(result__status__in=["draft", "submitted"])
        .select_related("sample__order__project__client", "definition__analyte", "result__batch")
    ).order_by("sample__collected_at", "sample__lab_id", "definition__analyte__name")


def attach_latest(results):
    """Attach each Result's latest revision as `.latest` (None when nothing is entered)."""
    results = list(results)
    latest = {
        r.result_id: r
        for r in ResultRevision.objects.filter(
            result__in=results, number=F("result__latest_number")
        ).select_related(
            "entered_by", "submitted_by", "reviewed_by", "batch", "prepared_aliquot__batch"
        )
    }
    for r in results:
        r.latest = latest.get(r.pk)
    return results


def _verification_entry_events():
    return AuditEvent.objects.filter(
        object_type=QCMeasurement._meta.label_lower,
        action__in=("qc.measured", "qc.measurement_corrected"),
    )


def with_failed_verification_recovery(revisions):
    """Filter revisions by the assessment recorded for their exact linked observation."""
    failures = _verification_entry_events().filter(
        object_id=Cast(OuterRef("calibration_verification_id"), output_field=CharField()),
        after__evaluation__measures__contains=[{"measure": QCMeasure.RECOVERY, "status": FAIL}],
    )
    return revisions.filter(Exists(failures))


def recorded_verification_recoveries(revisions):
    """Recovery evaluated at each explicitly linked observation's entry, including corrections."""
    ids = {str(r.calibration_verification_id) for r in revisions if r.calibration_verification_id}
    events = (
        _verification_entry_events()
        .filter(object_id__in=ids)
        .values_list("object_id", "after__evaluation__measures")
    )
    recoveries = {}
    for observation_id, measures in events:
        for measure in measures or ():
            if measure.get("measure") == QCMeasure.RECOVERY and measure.get("status") in (
                PASS,
                FAIL,
                NOT_EVALUATED,
            ):
                recoveries[int(observation_id)] = measure
                break
    return recoveries


def batch_results_queryset(batch):
    """Results assigned to the batch, ordered by sample and analyte, with the latest
    revision's holding status annotated so it can be filtered in SQL."""
    latest_holding = ResultRevision.objects.filter(
        result=OuterRef("pk"), number=OuterRef("latest_number")
    ).values("holding_status")[:1]
    return (
        Result.objects.filter(batch=batch)
        .select_related(
            "requested_test__sample__order__project__client", "requested_test__definition__analyte"
        )
        .annotate(latest_holding=Subquery(latest_holding))
        .order_by(
            "requested_test__sample__lab_id", "requested_test__definition__analyte__name", "pk"
        )
    )


def filter_batch_results(qs, *, q="", status="", holding="", qc="", blocked_definitions=()):
    """Filter a batch's results over the whole batch (not just the visible page)."""
    if q:
        qs = qs.filter(
            Q(requested_test__sample__lab_id__icontains=q)
            | Q(requested_test__sample__client_sample_id__icontains=q)
            | Q(requested_test__definition__analyte__name__icontains=q)
        )
    if status == "enterable":
        qs = qs.filter(status__in=["awaiting", "draft", "returned"])
    elif status:
        qs = qs.filter(status=status)
    if holding == "none":
        qs = qs.filter(latest_holding__isnull=True)
    elif holding:
        qs = qs.filter(latest_holding=holding)
    if qc == "held":
        qs = qs.filter(requested_test__definition_id__in=list(blocked_definitions))
    elif qc == "clear":
        qs = qs.exclude(requested_test__definition_id__in=list(blocked_definitions))
    return qs


def batch_results(batch):
    """All results assigned to the batch with their latest revision attached as `.latest`."""
    return attach_latest(batch_results_queryset(batch))


@dataclass(frozen=True)
class QCFindings:
    """QC findings of batches, each {batch id: (kind, created_at, status)}: `failing` has a current
    measurement outside its configured limits with no corrective action recorded for that
    finding; `unconfigured` has a current measurement that could not be evaluated because an
    applicable measure has no active limit (and no failing one). The two can share a batch."""

    failing: dict
    unconfigured: dict
    # (batch id, test definition id) of each failing measurement with no disposition: what holds
    # the results of that test in that batch.
    failing_targets: frozenset = frozenset()


def qc_findings(kind=None, *, status=None, batch_ids=None, scope=None):
    """The QC findings for batches of one kind (or both) and, when given, one batch status.

    Evaluated with the evaluator the batch page and review use (analytical.qc), in three queries
    however many batches there are: the current measurements, the active limits they use and
    the recorded dispositions. A shortfall or a missing measurement is neither.
    """
    measurements = QCMeasurement.objects.filter(is_current=True).select_related("qc_sample__batch")
    if kind:
        measurements = measurements.filter(qc_sample__batch__kind=kind)
    if status:
        measurements = measurements.filter(qc_sample__batch__status=status)
    if batch_ids is not None:
        measurements = measurements.filter(qc_sample__batch_id__in=list(batch_ids))
    if scope is not None:  # any other batch scope, as a Q on QCMeasurement
        measurements = measurements.filter(scope)
    measurements = list(measurements)
    definitions = {m.definition_id for m in measurements}
    limits = {}
    for limit in QCLimit.objects.filter(definition_id__in=definitions, is_active=True).order_by():
        key = (limit.definition_id, limit.qc_type, limit.phase)
        limits.setdefault(key, {})[limit.measure] = (limit.lower, limit.upper)
    for m in measurements:  # a combination with no limits is known to have none: no query
        phase = "preparation" if m.qc_sample.batch.kind == "preparation" else "analysis"
        limits.setdefault((m.definition_id, m.qc_sample.qc_type, phase), {})
    recorded = set(
        QCCorrectiveAction.objects.filter(
            batch__in={m.qc_sample.batch_id for m in measurements}
        ).values_list("batch_id", "target_key")
    )
    failing, unconfigured, targets = {}, {}, set()
    for m in measurements:
        batch = m.qc_sample.batch
        evaluation = evaluate_stored(m, limits)
        if evaluation.status == FAIL:
            if (batch.pk, measurement_issue_key(m, evaluation)) not in recorded:
                failing[batch.pk] = (batch.kind, batch.created_at, batch.status)
                targets.add((batch.pk, m.definition_id))
        elif evaluation.status == NOT_EVALUATED:
            phase = "preparation" if batch.kind == "preparation" else "analysis"
            configured = limits[(m.definition_id, m.qc_sample.qc_type, phase)]
            if set(APPLICABLE_MEASURES[m.qc_sample.qc_type]) - set(configured):
                unconfigured[batch.pk] = (batch.kind, batch.created_at, batch.status)
    return QCFindings(failing, unconfigured, frozenset(targets))


def qc_failure_batches(kind=None, *, status=None):
    """{batch id: (kind, created_at, status)} of the batches the QC filter of the batch lists
    keeps."""
    return qc_findings(kind, status=status).failing


BAD_HOLDING = ("exceeded", "not_evaluable")


def batch_decision_summaries(batches, statuses=("draft", "submitted")):
    """Display-only decision columns for the batches on one page (computed for the page only,
    so they are not sortable): open QC findings and entered or submitted results whose holding
    time is exceeded or not evaluable."""
    from .qc import BatchQC

    batches = list(batches)
    holding = {
        row["batch_id"]: row["n"]
        for row in ResultRevision.objects.filter(
            batch__in=batches,
            status__in=list(statuses),
            number=F("result__latest_number"),
            holding_status__in=BAD_HOLDING,
        )
        .values("batch_id")
        .annotate(n=Count("pk"))
    }
    for b in batches:
        b.open_qc = sum(1 for i in BatchQC.load(b).all_issues() if i.blocking)
        b.holding_issues = holding.get(b.pk, 0)
    return batches


def review_queue_queryset(
    user,
    *,
    method=None,
    matrix="",
    actionable=False,
    state="",
    deadline="",
    now=None,
    can_review=None,
):
    """Batches with submitted results: awaiting count, how many the user may review, and the
    oldest submission. All of it is computed in SQL, so every column can sort.

    `actionable` keeps the batches with at least one result this user may review (not their own
    work); a user without the reviewer role has none (`can_review` passes a role already
    known). `state="held"` keeps the batches a reviewer cannot yet approve
    (review_held_batch_ids). `deadline` (due, overdue, today, unscheduled) keeps the batches with
    a submitted result whose order's delivery target reads that way (receipt.scheduling)."""
    submitted = Q(revisions__status="submitted")
    mine = submitted & own_work_q(user, "revisions__")
    qs = (
        Batch.objects.select_related("method")
        .annotate(
            awaiting=Count("revisions", filter=submitted, distinct=True),
            own_count=Count("revisions", filter=mine, distinct=True),
            oldest_submitted=Min("revisions__submitted_at", filter=submitted),
        )
        .filter(awaiting__gt=0)
        .annotate(reviewable=F("awaiting") - F("own_count"))
    )
    if method:
        qs = qs.filter(method=method)
    if matrix:
        qs = qs.filter(matrix=matrix)
    if actionable:
        # Only a reviewer may act on a batch (the review page and decisions refuse other roles).
        if can_review is None:
            can_review = has_role(user, "reviewer")
        qs = qs.filter(reviewable__gt=0) if can_review else qs.none()
    # An actionable view tests deadline and holding on the same revisions the person may review.
    scope = user if actionable else None
    if exists := review_deadline_exists(deadline, now or timezone.now(), scope):
        qs = qs.filter(exists)
    if state == "held":
        ids = list(qs.values_list("pk", flat=True))
        qs = qs.filter(pk__in=review_held_batch_ids(ids, scope))
    return qs


def _not_own_work(revisions, user):
    """Leave out the revisions `user` may not review (analytical.independence)."""
    own = ResultRevision.objects.filter(pk=OuterRef("pk")).filter(own_work_q(user))
    return revisions.exclude(Exists(own))


def review_deadline_exists(deadline, now, user=None):
    """An Exists on a batch: a submitted result whose order's delivery target reads `deadline`
    (receipt.scheduling.deadline_condition). With `user`, only results that user may review
    count. None for no deadline."""
    condition = deadline_condition(deadline, now, "result__requested_test__sample__order__due_at")
    if condition is None:
        return None
    revisions = ResultRevision.objects.filter(
        batch=OuterRef("pk"), status="submitted", number=F("result__latest_number")
    ).filter(condition)
    return Exists(_not_own_work(revisions, user) if user is not None else revisions)


def review_held_batch_ids(batch_ids, user=None, findings=None):
    """The batches among `batch_ids` held for a reviewer: a QC failure with no disposition (the
    dashboard and the batch lists' QC reading) or a submitted result whose holding time was
    exceeded or could not be evaluated. A bounded number of queries however many batches. The
    batch page also holds approval for QC shortfalls and missing measurements; those need the
    batch's own evaluation and are not part of this reading.

    With `user`, only what holds a result that user may review holds the batch for them: the
    holding-time branch reads their reviewable current revisions, and a QC failure counts when it
    is on a test definition that has such a revision in the batch (the failure holds that test's
    results). Without `user`, any QC failure of the batch and any submitted result counts."""
    batch_ids = list(batch_ids)
    findings = findings or qc_findings(batch_ids=batch_ids)
    submitted = ResultRevision.objects.filter(
        batch_id__in=batch_ids, status="submitted", number=F("result__latest_number")
    )
    if user is not None:
        submitted = _not_own_work(submitted, user)
    rows = list(submitted.values_list("batch_id", "definition_id", "holding_status"))
    held = {batch for batch, _, status in rows if status in BAD_HOLDING}
    if user is None:
        return held | set(findings.failing)
    reviewable = {(batch, definition) for batch, definition, _ in rows}
    return held | {
        batch for batch, definition in findings.failing_targets if (batch, definition) in reviewable
    }


REVIEW_SORTS = {
    "oldest": ("oldest_submitted",),
    "batch": ("pk",),
    "awaiting": ("awaiting",),
}
REVIEWED_SORTS = {
    "reviewed": ("reviewed_at",),
    "sample": ("result__requested_test__sample__lab_id",),
    "method": ("method_code",),
}
BATCH_SORTS = {
    "created": ("created_at",),
    "number": ("pk",),
    "awaiting": ("review_count",),
}


def preparation_rules_missing(batch):
    """Active holding rules that start or end at preparation and apply to a test in the batch
    (the method-wide rules while the batch is empty), while the batch has no preparation
    time: results entered now cannot have their holding time evaluated."""
    if batch.prepared_at is not None:
        return []
    analytes = set(
        Result.objects.filter(batch=batch).values_list(
            "requested_test__definition__analyte_id", flat=True
        )
    )
    rules = list(
        HoldingTimeRule.objects.filter(method=batch.method, matrix=batch.matrix, is_active=True)
        .filter(Q(start_event="preparation") | Q(end_event="preparation"))
        .filter(Q(analyte__isnull=True) | Q(analyte__in=analytes))
    )
    # As for_analyte: an analyte's own rule replaces the method-wide rule of the same
    # clock, so a method-wide rule counts only while some analyte in the batch still uses it.
    own = {(r.analyte_id, r.start_event, r.end_event) for r in rules if r.analyte_id}
    return [
        r
        for r in rules
        if r.analyte_id
        or not analytes
        or any((a, r.start_event, r.end_event) not in own for a in analytes)
    ]


# ------------------------------------------------------------ MDL studies and control charts

MDL_SORTS = {
    "analyte": ("definition__analyte__name", "definition__method__code"),
    "method": ("definition__method__code", "definition__analyte__name"),
    "created": ("created_at",),
    "current": ("current_mdl",),
    "reviewed": ("current_reviewed_at",),
}
CHART_SORTS = {
    "analyte": ("definition__analyte__name",),
    "method": ("definition__method__code",),
    "n": ("n",),
    "latest": ("latest",),
}


def mdl_study_queryset():
    """Studies with data counts, the last calculation's state and the test's current MDL."""
    latest = MDLCalculation.objects.filter(study=OuterRef("pk")).order_by("-number")
    current = MDLCalculation.objects.filter(
        study__definition=OuterRef("definition"), decision__in=["adopted", "retained"]
    ).order_by("-reviewed_at", "-pk")
    return MDLStudy.objects.select_related(
        "definition__analyte", "definition__method", "created_by"
    ).annotate(
        spike_count=Count(
            "observations",
            filter=Q(observations__kind="spike", observations__excluded=False),
            distinct=True,
        ),
        blank_count=Count(
            "observations",
            filter=Q(observations__kind="blank", observations__excluded=False),
            distinct=True,
        ),
        latest_status=Subquery(latest.values("status")[:1]),
        latest_decision=Subquery(latest.values("decision")[:1]),
        latest_number=Subquery(latest.values("number")[:1]),
        current_mdl=Subquery(current.values("adopted_mdl")[:1]),
        current_reviewed_at=Subquery(current.values("reviewed_at")[:1]),
    )


def filter_mdl_studies(
    qs, *, q="", method=None, matrix="", kind="", state="", due="", status="", overdue_before=None
):
    if q:
        number = re.match(r"^(?:MDL-?)?0*(\d+)$", q, re.IGNORECASE)
        match = Q(definition__analyte__name__icontains=q) | Q(definition__method__code__icontains=q)
        if number:
            match |= Q(pk=int(number.group(1)))
        qs = qs.filter(match)
    if method:
        qs = qs.filter(definition__method=method)
    if matrix:
        qs = qs.filter(definition__matrix=matrix)
    if kind:
        qs = qs.filter(kind=kind)
    if status:
        qs = qs.filter(status=status)
    if state == "no_calculation":
        qs = qs.filter(latest_status__isnull=True)
    elif state == "not_evaluated":
        qs = qs.filter(latest_status="not_evaluated")
    elif state == "pending_review":
        qs = qs.filter(latest_status="calculated", latest_decision="")
    elif state == "rejected":
        qs = qs.filter(latest_decision="rejected")
    elif state == "approved":
        qs = qs.filter(latest_decision__in=["adopted", "retained"])
    if due == "overdue" and overdue_before is not None:
        qs = qs.filter(current_reviewed_at__lt=overdue_before)
    return qs


def chart_index_rows(*, q="", method=None, matrix="", qc_type=""):
    """One row per test and QC type that has current QC measurements."""
    qs = QCMeasurement.objects.filter(is_current=True)
    if q:
        qs = qs.filter(
            Q(definition__analyte__name__icontains=q) | Q(definition__method__code__icontains=q)
        )
    if method:
        qs = qs.filter(definition__method=method)
    if matrix:
        qs = qs.filter(definition__matrix=matrix)
    if qc_type:
        qs = qs.filter(qc_sample__qc_type=qc_type)
    return qs.values(
        "definition_id",
        "definition__analyte__name",
        "definition__method__code",
        "definition__method__version",
        "definition__matrix",
        "qc_sample__qc_type",
    ).annotate(n=Count("pk"), latest=Max("analysis_started_at"))


IMPORT_PROFILE_SORTS = {
    "name": ("name",),
    "layout": ("layout", "name"),
    "updated": ("updated_at",),
    "created": ("created_at",),
}


def import_profile_queryset():
    return ImportProfile.objects.select_related("created_by", "updated_by")


def filter_import_profiles(qs, *, q="", layout="", state=""):
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(notes__icontains=q))
    if layout:
        qs = qs.filter(layout=layout)
    if state:
        qs = qs.filter(is_active=state == "active")
    return qs


def recalculation_due(performed_at):
    """The latest date to recalculate an MDL: thirteen calendar months after the calculation
    was performed, on the laboratory's calendar (40 CFR 136 Appendix B II.4(a)). Review does not
    restart it."""
    return mdl.months_after(timezone.localtime(performed_at), mdl.RECALCULATE_MONTHS)


def calculations_for(definition_ref, **conditions):
    return MDLCalculation.objects.filter(
        study__definition=definition_ref, status="calculated", **conditions
    ).order_by("-calculated_at", "-pk")


def mdl_studies_with_basis(queryset=None):
    """MDL studies annotated with when the calculation behind the test's adopted or retained MDL
    was actually performed, and any newer calculation still awaiting independent review."""
    accepted = calculations_for(OuterRef("definition"), decision__in=["adopted", "retained"])
    waiting = calculations_for(OuterRef("definition"), decision="")
    return (mdl_study_queryset() if queryset is None else queryset).annotate(
        basis_calculated_at=Subquery(accepted.values("calculated_at")[:1]),
        pending_calculated_at=Subquery(waiting.values("calculated_at")[:1]),
    )


def past_recalculation(studies, now):
    """The annotated studies (mdl_studies_with_basis) whose recalculation date has passed: the
    same due date the rows and the detail page show, so the MDL list filter and the Review
    dashboard figure agree."""
    return studies.filter(
        pk__in=[
            pk
            for pk, basis in studies.values_list("pk", "basis_calculated_at")
            if basis and recalculation_due(basis) < now
        ]
    )


REWORK = (QCCorrectiveAction.Disposition.REANALYZE, QCCorrectiveAction.Disposition.REJECT_DATA)


def needing_rework():
    """Condition on Batch: at least one QC target's latest corrective action (the highest id for
    the batch and target, as actions are append-only) is reanalysis required or reject affected
    data. Two uncorrelated sets, each read once, instead of a lookup for every batch."""
    latest = (
        QCCorrectiveAction.objects.values("batch_id", "target_key")
        .annotate(last=Max("pk"))
        .values("last")
    )
    return InSet(
        "pk",
        QCCorrectiveAction.objects.filter(pk__in=latest, disposition__in=REWORK).values("batch_id"),
    )
