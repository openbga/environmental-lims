"""Laboratory performance: the monthly figures of docs/product.md, "Laboratory performance".

Every figure is a share with its numerator and denominator, for each of twelve calendar months
(laboratory time zone, calendar time) in a fixed number of queries whatever the number of months or
records. Each figure is defined once, by the queryset or record function of its records; the page
reads the counts from it and the list the figure opens filters with the same function, so a figure
cannot differ from the list it opens.

Figures come from stored times and recorded events only: report version release times,
`order.rescheduled` and `sample.received` audit events, result revision review times and the
holding status stored on each revision. Nothing here says whether the laboratory meets a
requirement, and no figure is stored or cached.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_EVEN, Decimal
from fractions import Fraction

from django.db.models import CharField, Count, Exists, Max, Min, OuterRef, Q, Subquery
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Least, TruncMonth
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from analytical import selectors as analytical
from analytical.models import Batch, ResultRevision
from receipt.models import Order, RequestedTest, Sample
from reporting.models import ReportVersion

from .models import AuditEvent
from .months import Month

TREND_MONTHS = 12
ONE_DAY = Decimal(86400)
PERCENT = Decimal("0.1")
RESCHEDULED = "order.rescheduled"
RECEIVED = "sample.received"
HOLDING_EVALUATED = (
    ResultRevision.HoldingStatus.MET,
    ResultRevision.HoldingStatus.EXCEEDED,
)
EXCEPTION_DISPOSITIONS = ("hold", "qualify", "reject")


def share(numerator, denominator):
    """Percent to one decimal (half to even), or None when nothing could have counted."""
    if not denominator:
        return None
    return (Decimal(numerator) * 100 / Decimal(denominator)).quantize(PERCENT, ROUND_HALF_EVEN)


def change(current, previous):
    """Percentage points from the previous month, or None when either month has no figure."""
    if current is None or previous is None:
        return None
    return current - previous


@dataclass
class Cell:
    """One month of one share: the records counted (numerator) of the records considered
    (denominator). `extra` holds the counts a figure shows beside the share."""

    numerator: int = 0
    denominator: int = 0
    extra: dict = field(default_factory=dict)

    @property
    def share(self):
        return share(self.numerator, self.denominator)


def _month_key(moment):
    return Month.of(moment).key


def _window(months):
    return months[0].start, months[-1].end


def _by_month(queryset, field_name, *values, **annotations):
    """Rows of `queryset` counted by laboratory-time month of `field_name` and by `values`:
    [{month, <values>, n}] in one query."""
    return list(
        queryset.annotate(
            month=TruncMonth(field_name, tzinfo=timezone.get_default_timezone()), **annotations
        )
        .values("month", *values, *annotations)
        .annotate(n=Count("pk"))
        .order_by()
    )


def _key(row):
    return _month_key(row["month"])


# ------------------------------------------------------------------ delivery: on time, turnaround


@dataclass
class Delivery:
    """An order that was delivered: its delivery time, the target in effect then (or None), and
    the first receipt on it."""

    order_id: object
    delivered_at: datetime
    priority: str
    target: datetime | None
    first_received: datetime | None

    @property
    def on_time(self):
        if self.target is None:
            return None
        return self.delivered_at <= self.target

    @property
    def turnaround_seconds(self):
        if self.first_received is None:
            return None
        return max(Decimal(0), Decimal((self.delivered_at - self.first_received).total_seconds()))


def _released_first(link):
    """The earliest release among the report versions that cite a requested test through `link`."""
    return Subquery(
        ReportVersion.objects.filter(**{link: OuterRef("pk")})
        .order_by("released_at", "pk")
        .values("released_at")[:1]
    )


def delivery_records(start, end):
    """The orders delivered in [start, end), with the target in effect at delivery.

    A requested test is delivered when the first report version citing its result (or its accepted
    external result) is released. An order is delivered when every requested test on its
    non-rejected samples is delivered; its delivery time is the latest of those. Cancelled orders
    are excluded, as is an order with no such test. The target in effect is read from the order's
    `order.rescheduled` audit events: the last change at or before delivery, else the target the
    first change replaced, else (never rescheduled) the order's target. A change after delivery
    does not count. Three queries.
    """
    tests = (
        RequestedTest.objects.filter(sample__order__cancelled_at__isnull=True)
        .exclude(sample__disposition=Sample.Disposition.REJECT)
        .filter(
            Exists(
                ReportVersion.objects.filter(
                    report__samples__order_id=OuterRef("sample__order_id"),
                    released_at__gte=start,
                    released_at__lt=end,
                )
            )
        )
        .annotate(
            delivered_at=Least(
                _released_first("result_revisions__result__requested_test_id"),
                _released_first("external_result_revisions__subcontract__requested_test_id"),
            )
        )
    )
    rows = list(
        tests.values("sample__order_id", "sample__order__priority", "sample__order__due_at")
        .annotate(
            total=Count("pk"),
            open=Count("pk", filter=Q(delivered_at__isnull=True)),
            delivered=Max("delivered_at"),
        )
        .filter(open=0, total__gt=0, delivered__gte=start, delivered__lt=end)
        .order_by("delivered", "sample__order_id")
    )
    if not rows:
        return []
    ids = [row["sample__order_id"] for row in rows]
    changes = defaultdict(list)
    for event in (
        AuditEvent.objects.filter(
            action=RESCHEDULED,
            object_type="receipt.order",
            object_id__in=[str(pk) for pk in ids],
        )
        .order_by("occurred_at", "id")
        .values("object_id", "occurred_at", "before", "after")
    ):
        changes[event["object_id"]].append(event)
    received = dict(
        Sample.objects.filter(order_id__in=ids)
        .values_list("order_id")
        .annotate(first=Min("received_at"))
        .order_by()
    )
    found = []
    for row in rows:
        order_id = row["sample__order_id"]
        delivered_at = row["delivered"]
        target = _target_in_effect(
            changes.get(str(order_id), []), delivered_at, row["sample__order__due_at"]
        )
        found.append(
            Delivery(
                order_id=order_id,
                delivered_at=delivered_at,
                priority=row["sample__order__priority"],
                target=target,
                first_received=received.get(order_id),
            )
        )
    return found


def _target_in_effect(events, delivered_at, current):
    """The delivery target on `delivered_at` from the order's reschedule events, oldest first."""
    if not events:
        return current
    before = None
    for event in events:
        if event["occurred_at"] <= delivered_at:
            before = event
        else:
            break
    if before is not None:
        return _parse_target(before["after"].get("due_at"))
    return _parse_target(events[0]["before"].get("due_at"))


def _parse_target(text):
    return parse_datetime(text) if text else None


def delivery_order_ids(month, kind=""):
    """The orders the Orders list shows for `delivered=<month>` and a `delivery` kind: ``on_time``,
    ``late``, ``no_target``, ``with_target`` (on time or late) or "" for every delivered order."""
    wanted = {
        "": lambda record: True,
        "on_time": lambda record: record.on_time is True,
        "late": lambda record: record.on_time is False,
        "no_target": lambda record: record.target is None,
        "with_target": lambda record: record.target is not None,
    }[kind]
    return [
        record.order_id for record in delivery_records(month.start, month.end) if wanted(record)
    ]


def percentile(seconds, fraction):
    """The `fraction` quantile of a sorted list by linear interpolation between neighbouring
    values (the continuous definition), exactly, as days to one decimal."""
    position = Fraction(fraction) * (len(seconds) - 1)
    lower = int(position)
    upper = min(lower + 1, len(seconds) - 1)
    weight = position - lower
    value = (
        Fraction(seconds[lower]) + (Fraction(seconds[upper]) - Fraction(seconds[lower])) * weight
    )
    return (Decimal(value.numerator) / Decimal(value.denominator) / ONE_DAY).quantize(
        PERCENT, ROUND_HALF_EVEN
    )


def delivery_months(months):
    """On-time delivery and turnaround for each month: {key: Cell} for on time (numerator on
    time, denominator delivered with a target), with the counts it shows beside it in `extra`:
    delivered, late, without a target, the split by standard and rush, and the median and 90th
    percentile turnaround in days (over the orders with a target)."""
    start, end = _window(months)
    grouped = defaultdict(list)
    for record in delivery_records(start, end):
        grouped[_month_key(record.delivered_at)].append(record)
    result = {}
    for month in months:
        records = grouped.get(month.key, [])
        with_target = [record for record in records if record.target is not None]
        on_time = [record for record in with_target if record.on_time]
        priorities = {}
        for priority in Order.Priority.values:
            of_kind = [record for record in with_target if record.priority == priority]
            priorities[priority] = Cell(
                sum(1 for record in of_kind if record.on_time), len(of_kind)
            )
        seconds = sorted(
            record.turnaround_seconds
            for record in with_target
            if record.turnaround_seconds is not None
        )
        result[month.key] = Cell(
            len(on_time),
            len(with_target),
            {
                "delivered": len(records),
                "late": len(with_target) - len(on_time),
                "no_target": len(records) - len(with_target),
                "priorities": priorities,
                "median_days": percentile(seconds, Fraction(1, 2)) if seconds else None,
                "p90_days": percentile(seconds, Fraction(9, 10)) if seconds else None,
                "turnaround_orders": len(seconds),
            },
        )
    return result


# ------------------------------------------------------------- holding-time exceedances


def first_approval():
    """Condition on a result revision: it is the first approval of its result. A correction
    approved later is a further approval, not the first."""
    earlier = ResultRevision.objects.filter(
        result_id=OuterRef("result_id"),
        status=ResultRevision.Status.APPROVED,
        number__lt=OuterRef("number"),
    )
    return ~Exists(earlier)


def first_approvals(start, end):
    """Result revisions that were the first approval of their result in [start, end)."""
    return ResultRevision.objects.filter(
        first_approval(),
        status=ResultRevision.Status.APPROVED,
        reviewed_at__gte=start,
        reviewed_at__lt=end,
    )


def method_breakdown(table, codes, month, numerator, denominator):
    """Per-method cells for one month, ordered by method code."""
    rows = []
    for method, counts in table.get(month.key, {}).items():
        cell = Cell(
            sum(n for flag, n in counts.items() if numerator(flag)),
            sum(n for flag, n in counts.items() if denominator(flag)),
        )
        if cell.denominator or cell.numerator:
            rows.append({"method": method, "code": codes[method], "cell": cell, "counts": counts})
    return sorted(rows, key=lambda row: row["code"])


def holding_months(months):
    """Holding-time exceedances: of the results first approved in the month whose approved
    revision was evaluated against a holding rule (met or exceeded), the share stored as exceeded.
    `extra` counts the results with no rule or not evaluable. One query."""
    start, end = _window(months)
    rows = _by_month(
        first_approvals(start, end),
        "reviewed_at",
        "holding_status",
        "definition__method",
        "definition__method__code",
    )
    cells = {}
    table = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
    codes = {}
    for row in rows:
        month = _key(row)
        status = row["holding_status"]
        cell = cells.setdefault(month, Cell(extra={"not_evaluated": 0, "approved": 0}))
        cell.extra["approved"] += row["n"]
        if status in HOLDING_EVALUATED:
            cell.denominator += row["n"]
            if status == ResultRevision.HoldingStatus.EXCEEDED:
                cell.numerator += row["n"]
        else:
            cell.extra["not_evaluated"] += row["n"]
        method = row["definition__method"]
        codes[method] = row["definition__method__code"]
        table[month][method][status] += row["n"]
    return cells, table, codes


# ------------------------------------------------ batches needing reanalysis or rejection


def closed_batches(start, end):
    """Analytical batches closed in [start, end)."""
    return Batch.objects.filter(
        kind=Batch.Kind.ANALYTICAL,
        status=Batch.Status.CLOSED,
        closed_at__gte=start,
        closed_at__lt=end,
    )


def rework_months(months):
    """Of the analytical batches closed in each month, the share needing reanalysis or with
    rejected data. One query."""
    start, end = _window(months)
    rows = _by_month(
        closed_batches(start, end),
        "closed_at",
        "method",
        "method__code",
        rework=analytical.needing_rework(),
    )
    cells = {}
    table = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
    codes = {}
    for row in rows:
        cell = cells.setdefault(_key(row), Cell())
        cell.denominator += row["n"]
        if row["rework"]:
            cell.numerator += row["n"]
        codes[row["method"]] = row["method__code"]
        table[_key(row)][row["method"]][row["rework"]] += row["n"]
    return cells, table, codes


# ------------------------------------------------------------------ results returned in review


def reviewed_revisions(start, end):
    """Result revisions approved or returned in review in [start, end)."""
    return ResultRevision.objects.filter(
        status__in=(ResultRevision.Status.APPROVED, ResultRevision.Status.RETURNED),
        reviewed_at__gte=start,
        reviewed_at__lt=end,
    )


def returned_months(months):
    """Of the result revisions reviewed in each month, the share returned. One query."""
    start, end = _window(months)
    rows = _by_month(
        reviewed_revisions(start, end),
        "reviewed_at",
        "status",
        "definition__method",
        "definition__method__code",
    )
    cells = {}
    table = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
    codes = {}
    for row in rows:
        cell = cells.setdefault(_key(row), Cell())
        cell.denominator += row["n"]
        if row["status"] == ResultRevision.Status.RETURNED:
            cell.numerator += row["n"]
        codes[row["definition__method"]] = row["definition__method__code"]
        table[_key(row)][row["definition__method"]][row["status"]] += row["n"]
    return cells, table, codes


# ------------------------------------------------------------------------- receipt exceptions


def received_samples(start, end):
    """Samples received in [start, end), each with what the `sample.received` audit event
    recorded at receipt: `at_receipt` (the disposition), `had_discrepancy` and whether the
    event exists (`has_receipt_event`). The sample's current disposition is not read."""
    event = AuditEvent.objects.filter(
        action=RECEIVED,
        object_type="receipt.sample",
        object_id=Cast(OuterRef("pk"), CharField()),
    ).order_by("occurred_at", "id")
    with_fields = event.annotate(
        disposition_text=KeyTextTransform("disposition", "after"),
        discrepancy_text=KeyTextTransform("discrepancy", "after"),
    )
    return Sample.objects.filter(received_at__gte=start, received_at__lt=end).annotate(
        has_receipt_event=Exists(event),
        at_receipt=Subquery(with_fields.values("disposition_text")[:1]),
        had_discrepancy=Exists(
            with_fields.exclude(discrepancy_text="").exclude(discrepancy_text__isnull=True)
        ),
    )


def receipt_condition(kind):
    """Q on `received_samples` rows for the Samples list's `at_receipt` filter value:
    ``exception`` (hold, qualify or reject at receipt, or a discrepancy recorded), a disposition,
    ``discrepancy``, ``recorded`` (a receipt event exists) or ``not_recorded``."""
    recorded = Q(has_receipt_event=True)
    match kind:
        case "exception":
            return recorded & (Q(at_receipt__in=EXCEPTION_DISPOSITIONS) | Q(had_discrepancy=True))
        case "hold" | "qualify" | "reject":
            return recorded & Q(at_receipt=kind)
        case "discrepancy":
            return recorded & Q(had_discrepancy=True)
        case "recorded":
            return recorded
        case "not_recorded":
            return Q(has_receipt_event=False)
    return Q()


def receipt_months(months):
    """Of the samples received in each month, the share whose disposition at receipt was hold,
    qualify or reject, or that had a discrepancy recorded. Samples with no receipt event are not
    counted either way and are shown as their own count. One query."""
    start, end = _window(months)
    rows = _by_month(
        received_samples(start, end),
        "received_at",
        "has_receipt_event",
        "at_receipt",
        "had_discrepancy",
    )
    cells = {}
    for row in rows:
        cell = cells.setdefault(
            _key(row),
            Cell(extra={"hold": 0, "qualify": 0, "reject": 0, "discrepancy": 0, "not_recorded": 0}),
        )
        if not row["has_receipt_event"]:
            cell.extra["not_recorded"] += row["n"]
            continue
        cell.denominator += row["n"]
        exception = row["at_receipt"] in EXCEPTION_DISPOSITIONS or row["had_discrepancy"]
        if exception:
            cell.numerator += row["n"]
        if row["at_receipt"] in EXCEPTION_DISPOSITIONS:
            cell.extra[row["at_receipt"]] += row["n"]
        if row["had_discrepancy"]:
            cell.extra["discrepancy"] += row["n"]
    return cells


# ------------------------------------------------------------------------- report amendments


def released_versions(start, end):
    """Report versions released in [start, end)."""
    return ReportVersion.objects.filter(released_at__gte=start, released_at__lt=end)


def amendment_months(months):
    """Of the report versions released in each month, the share that amend an earlier version.
    One query."""
    start, end = _window(months)
    rows = _by_month(
        released_versions(start, end),
        "released_at",
        amends_something=Exists(
            ReportVersion.objects.filter(pk=OuterRef("pk"), amends__isnull=False)
        ),
    )
    cells = {}
    for row in rows:
        cell = cells.setdefault(_key(row), Cell())
        cell.denominator += row["n"]
        if row["amends_something"]:
            cell.numerator += row["n"]
    return cells


def latest_amendments(month, limit=5):
    """The newest amendments of a month with their stated reasons."""
    return list(
        released_versions(month.start, month.end)
        .filter(amends__isnull=False)
        .select_related("report")
        .order_by("-released_at", "-pk")[:limit]
    )


# --------------------------------------------------------------------------------- the report


FIGURES = (
    ("on_time", "On-time delivery"),
    ("turnaround", "Turnaround"),
    ("holding", "Holding-time exceedances"),
    ("rework", "Batches needing reanalysis or rejected data"),
    ("returned", "Results returned in review"),
    ("receipt", "Receipt exceptions"),
    ("amendments", "Report amendments"),
)


@dataclass
class Report:
    """Everything the page shows, for `month` and the eleven months before it."""

    month: Month
    months: list
    on_time: dict
    holding: dict
    holding_methods: tuple
    rework: dict
    rework_methods: tuple
    returned: dict
    returned_methods: tuple
    receipt: dict
    amendments: dict
    latest_amendments: list

    @property
    def previous(self):
        return self.month.previous

    def cell(self, figure, month=None):
        cells = {
            "on_time": self.on_time,
            "turnaround": self.on_time,
            "holding": self.holding,
            "rework": self.rework,
            "returned": self.returned,
            "receipt": self.receipt,
            "amendments": self.amendments,
        }[figure]
        return cells.get(month.key if month else self.month.key, Cell())


def compute(month):
    """The twelve months ending with `month`: about ten queries in all."""
    months = month.trailing(TREND_MONTHS)
    holding, holding_table, holding_codes = holding_months(months)
    rework, rework_table, rework_codes = rework_months(months)
    returned, returned_table, returned_codes = returned_months(months)
    return Report(
        month=month,
        months=months,
        on_time=delivery_months(months),
        holding=holding,
        holding_methods=(holding_table, holding_codes),
        rework=rework,
        rework_methods=(rework_table, rework_codes),
        returned=returned,
        returned_methods=(returned_table, returned_codes),
        receipt=receipt_months(months),
        amendments=amendment_months(months),
        latest_amendments=latest_amendments(month),
    )


def last_month_on_time(month):
    """On-time delivery for one month (the Laboratory page's figure): a Cell. Three queries."""
    return delivery_months([month])[month.key]
