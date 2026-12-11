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

from django.db.models import CharField, Count, Min, Q
from django.db.models.functions import Cast, TruncMonth
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from analytical import selectors as analytical
from analytical.models import Batch, ResultRevision
from receipt.models import Order, RequestedTest, Sample
from reporting.models import ReportVersion

from .models import AuditEvent
from .months import Month
from .sql import InSet

TREND_MONTHS = 12
PERCENT = Decimal("0.1")
RESCHEDULED = "order.rescheduled"
RECEIVED = "sample.received"
MATRIX_CORRECTED = "sample.matrix_corrected"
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
    def turnaround_microseconds(self):
        """Elapsed time in whole microseconds, from the timedelta's integer fields (no float)."""
        if self.first_received is None:
            return None
        elapsed = self.delivered_at - self.first_received
        return max(0, (elapsed.days * 86400 + elapsed.seconds) * 1_000_000 + elapsed.microseconds)


def _first_release(path, end):
    """First release time among the versions released before `end` that cite a requested test
    through `path` (a join, aggregated per requested test: no per-row subquery)."""
    return Min(path, filter=Q(**{f"{path}__lt": end}))


def delivery_records(start, end, orders=None, *, receipts=True):
    """The orders delivered in [start, end), with the target in effect at delivery.

    A requested test is delivered when the first report version citing its result (or its accepted
    external result) is released. A test is requested when its sample was received, or, for one
    added to a received sample later, at the `sample.tests_changed` event that added it. An order
    is delivered at the first release time T at which every test requested at or before T on its
    non-rejected samples has been delivered at or before T, with at least one such test (see
    `_delivery_time`): work requested after T, including a sample received on the order after T,
    is new work that neither reopens nor moves the delivery. Cancelled orders are excluded. The
    target in effect is read from the order's `order.rescheduled` audit events: the last change at
    or before delivery, else the target the first change replaced, else (never rescheduled) the
    order's target. A change after delivery does not count.

    `orders`, when given, is a queryset of Order that narrows the records to those orders (the
    Clients and projects page reads its own projects' orders; nothing else changes). With
    `receipts=False` the first receipt of each order (only turnaround needs it) is not read and
    `first_received` is None.

    Set-based, so its cost is linear in the records whatever the planner knows: the orders cited
    by versions released in the window (an uncorrelated set, from the frozen citations only, never
    from a report draft's editable scope), each such order's tests with their first release (one
    grouped join over the citation tables), the recorded changes of those orders (tests added,
    targets rescheduled: one query) and the first receipt per delivered order. Three queries
    (two without the receipts).
    """
    cited = ReportVersion.objects.filter(released_at__gte=start, released_at__lt=end)
    scope = {} if orders is None else {"sample__order__in": orders.values("pk")}
    internal = cited.values("result_revisions__result__requested_test__sample__order_id")
    external = cited.values(
        "external_result_revisions__subcontract__requested_test__sample__order_id"
    )
    tests = (
        RequestedTest.objects.filter(
            InSet("sample__order_id", internal) | InSet("sample__order_id", external),
            sample__order__cancelled_at__isnull=True,
            **scope,
        )
        .exclude(sample__disposition=Sample.Disposition.REJECT)
        .values(
            "pk",
            "sample_id",
            "sample__received_at",
            "definition_id",
            "sample__order_id",
            "sample__order__priority",
            "sample__order__due_at",
        )
        .annotate(
            first_internal=_first_release("result__revisions__report_versions__released_at", end),
            first_external=_first_release(
                "subcontracts__results__report_versions__released_at", end
            ),
        )
        .order_by()
    )
    orders = {}
    for row in tests:
        order = orders.setdefault(
            row["sample__order_id"],
            {
                "priority": row["sample__order__priority"],
                "due_at": row["sample__order__due_at"],
                "tests": [],
            },
        )
        moments = [m for m in (row["first_internal"], row["first_external"]) if m is not None]
        order["tests"].append(
            {
                "sample": str(row["sample_id"]),
                "received": row["sample__received_at"],
                "definition": row["definition_id"],
                "first": min(moments) if moments else None,
            }
        )
    if not orders:
        return []
    # Recorded changes to what was requested, and to delivery targets, of these orders: one query.
    changes = defaultdict(list)
    replays = defaultdict(list)
    samples = {test["sample"] for order in orders.values() for test in order["tests"]}
    for event in (
        AuditEvent.objects.filter(
            # Any recorded change of a sample's requested tests carries `definition_ids`.
            Q(
                object_type="receipt.sample",
                object_id__in=samples,
                after__has_key="definition_ids",
            )
            | Q(
                action=RESCHEDULED,
                object_type="receipt.order",
                object_id__in=[str(pk) for pk in orders],
            )
        )
        .order_by("occurred_at", "id")
        .values("action", "object_id", "occurred_at", "before", "after")
    ):
        if event["action"] == RESCHEDULED:
            changes[event["object_id"]].append(event)
        else:
            replays[event["object_id"]].append(event)
    delivered = {}
    request_times = {}
    for order_id, order in orders.items():
        for test in order["tests"]:
            if test["sample"] not in request_times:
                request_times[test["sample"]] = _request_times(replays.get(test["sample"], []))
            test["requested"] = request_times[test["sample"]].get(
                test["definition"], test["received"]
            )
        moment = _delivery_time(order["tests"])
        if moment is not None and start <= moment < end:
            delivered[order_id] = moment
    if not delivered:
        return []
    received = (
        dict(
            Sample.objects.filter(order_id__in=delivered)
            .values_list("order_id")
            .annotate(first=Min("received_at"))
            .order_by()
        )
        if receipts
        else {}
    )
    found = []
    for order_id, delivered_at in sorted(delivered.items(), key=lambda item: (item[1], item[0])):
        order = orders[order_id]
        found.append(
            Delivery(
                order_id=order_id,
                delivered_at=delivered_at,
                priority=order["priority"],
                target=_target_in_effect(
                    changes.get(str(order_id), []), delivered_at, order["due_at"]
                ),
                first_received=received.get(order_id),
            )
        )
    return found


def _request_times(events):
    """When each test of a sample was asked for, from the sample's recorded changes to what was
    requested, oldest first: {definition id: time}. A definition not in the result (a test the
    sample was received with) is requested at the sample's `received_at`.

    A change adds the definitions in its `after` that are not in its `before`, at the event's time,
    and drops those no longer in `after`. A matrix correction replaces the tests rather than
    requesting new ones: every definition in its `after` takes the earliest request time among the
    definitions in its `before`, because that work was owed since then."""
    times = {}
    for event in events:
        before = (event["before"] or {}).get("definition_ids") or []
        after = (event["after"] or {}).get("definition_ids") or []
        if event["action"] == MATRIX_CORRECTED:
            owed = [times[d] for d in before if d in times]
            # A definition with no entry was requested at receipt, the earliest time there is.
            earliest = None if len(owed) < len(before) or not before else min(owed)
            for definition in after:
                if earliest is None:
                    times.pop(definition, None)
                else:
                    times[definition] = earliest
            for definition in set(before) - set(after):
                times.pop(definition, None)
        else:
            for definition in after:
                if definition not in before:
                    times[definition] = event["occurred_at"]
            for definition in set(before) - set(after):
                times.pop(definition, None)
    return times


def _delivery_time(tests):
    """The first release time T at which every test requested at or before T has been delivered at
    or before T (and there is at least one), or None. A test requested after T is later work: it
    neither reopens the delivery nor moves it. A withdrawn test has no row, so it is out of scope
    at every time."""
    for moment in sorted({test["first"] for test in tests if test["first"] is not None}):
        scope = [test for test in tests if test["requested"] <= moment]
        if scope and all(test["first"] is not None and test["first"] <= moment for test in scope):
            return moment
    return None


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


KINDS = {
    "": lambda record: True,
    "on_time": lambda record: record.on_time is True,
    "late": lambda record: record.on_time is False,
    "no_target": lambda record: record.target is None,
    "with_target": lambda record: record.target is not None,
}


def delivery_order_ids_between(start, end, kind="", orders=None):
    """The orders delivered in [start, end) (`orders` narrows them): the Orders list shows these
    for `delivered=<period>` and a `delivery` kind: ``on_time``, ``late``, ``no_target``,
    ``with_target`` (on time or late) or "" for every delivered order."""
    wanted = KINDS[kind]
    return [record.order_id for record in delivery_records(start, end, orders) if wanted(record)]


def delivery_order_ids(month, kind=""):
    """The orders the Orders list shows for `delivered=<month>` and a `delivery` kind."""
    return delivery_order_ids_between(month.start, month.end, kind)


MICROSECONDS_PER_DAY = 86400 * 1_000_000


def percentile(microseconds, fraction):
    """The `fraction` quantile of a sorted list of whole-microsecond durations by linear
    interpolation between neighbouring values, as days to one decimal. Exact rational arithmetic
    throughout and one half-to-even rounding at the end."""
    position = Fraction(fraction) * (len(microseconds) - 1)
    lower = int(position)
    upper = min(lower + 1, len(microseconds) - 1)
    value = Fraction(microseconds[lower]) + (
        Fraction(microseconds[upper]) - Fraction(microseconds[lower])
    ) * (position - lower)
    tenths = round(value / MICROSECONDS_PER_DAY * 10)  # exact; Python rounds halves to even
    return Decimal(tenths).scaleb(-1)  # always one decimal: 2.0, not 2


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
            record.turnaround_microseconds
            for record in with_target
            if record.turnaround_microseconds is not None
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
    approved later is a further approval, not the first. The first approved revision of each
    result is the one created first (revisions are numbered in creation order), found once as a
    grouped set rather than by a lookup for every row."""
    firsts = (
        ResultRevision.objects.filter(status=ResultRevision.Status.APPROVED)
        .values("result_id")
        .annotate(first=Min("pk"))
        .values("first")
    )
    return InSet("pk", firsts)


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
    rejected data. One query; the batches needing it are an uncorrelated grouped set."""
    start, end = _window(months)
    rows = list(
        closed_batches(start, end)
        .annotate(month=TruncMonth("closed_at", tzinfo=timezone.get_default_timezone()))
        .values("month", "method", "method__code")
        .annotate(n=Count("pk"), reworked=Count("pk", filter=analytical.needing_rework()))
        .order_by()
    )
    cells = {}
    table = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
    codes = {}
    for row in rows:
        cell = cells.setdefault(_key(row), Cell())
        cell.denominator += row["n"]
        cell.numerator += row["reworked"]
        codes[row["method"]] = row["method__code"]
        table[_key(row)][row["method"]][True] += row["reworked"]
        table[_key(row)][row["method"]][False] += row["n"] - row["reworked"]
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


@dataclass
class Receipt:
    """A sample received in a window with what its `sample.received` event recorded."""

    sample_id: object
    received_at: datetime
    has_event: bool
    disposition: str
    discrepancy: bool

    def matches(self, kind):
        """The Samples list's `at_receipt` filter value: ``exception`` (hold, qualify or reject at
        receipt, or a discrepancy recorded), a disposition, ``discrepancy``, ``recorded`` (a
        receipt event exists) or ``not_recorded``; "" matches every sample."""
        match kind:
            case "exception":
                return self.has_event and (
                    self.disposition in EXCEPTION_DISPOSITIONS or self.discrepancy
                )
            case "hold" | "qualify" | "reject":
                return self.has_event and self.disposition == kind
            case "discrepancy":
                return self.has_event and self.discrepancy
            case "recorded":
                return self.has_event
            case "not_recorded":
                return not self.has_event
        return True


def receipt_records(start, end):
    """Samples received in [start, end), each with the disposition and discrepancy recorded by its
    `sample.received` audit event (the sample's current disposition is not read). Two queries: the
    samples, and the events of exactly those samples through an uncorrelated set."""
    window = Sample.objects.filter(received_at__gte=start, received_at__lt=end)
    samples = list(window.values_list("pk", "received_at"))
    if not samples:
        return []
    events = {}
    for event in (
        AuditEvent.objects.filter(
            InSet("object_id", window.annotate(text=Cast("pk", CharField())).values("text")),
            action=RECEIVED,
            object_type="receipt.sample",
        )
        .order_by("occurred_at", "id")
        .values("object_id", "after")
    ):
        # A sample has a receipt event when one exists, whatever its payload. Its disposition is
        # the first event's; a discrepancy recorded on any of its receipt events counts.
        after = event["after"] if isinstance(event["after"], dict) else {}
        found = events.setdefault(
            event["object_id"],
            {"disposition": after.get("disposition") or "", "discrepancy": False},
        )
        if after.get("discrepancy") not in (None, ""):
            found["discrepancy"] = True
    records = []
    for pk, received_at in samples:
        found = events.get(str(pk))
        records.append(
            Receipt(
                sample_id=pk,
                received_at=received_at,
                has_event=found is not None,
                disposition=found["disposition"] if found else "",
                discrepancy=found["discrepancy"] if found else False,
            )
        )
    return records


def receipt_sample_ids(month, kind):
    """The samples the Samples list shows for `received_month` and an `at_receipt` kind."""
    return [
        record.sample_id
        for record in receipt_records(month.start, month.end)
        if record.matches(kind)
    ]


def receipt_months(months):
    """Of the samples received in each month, the share whose disposition at receipt was hold,
    qualify or reject, or that had a discrepancy recorded. Samples with no receipt event are not
    counted either way and are shown as their own count. Two queries."""
    start, end = _window(months)
    cells = {}
    for record in receipt_records(start, end):
        cell = cells.setdefault(
            _month_key(record.received_at),
            Cell(extra={"hold": 0, "qualify": 0, "reject": 0, "discrepancy": 0, "not_recorded": 0}),
        )
        if not record.has_event:
            cell.extra["not_recorded"] += 1
            continue
        cell.denominator += 1
        if record.matches("exception"):
            cell.numerator += 1
        if record.disposition in EXCEPTION_DISPOSITIONS:
            cell.extra[record.disposition] += 1
        if record.discrepancy:
            cell.extra["discrepancy"] += 1
    return cells


# ------------------------------------------------------------------------- report amendments


def released_versions(start, end):
    """Report versions released in [start, end)."""
    return ReportVersion.objects.filter(released_at__gte=start, released_at__lt=end)


def amendment_months(months):
    """Of the report versions released in each month, the share that amend an earlier version.
    One query."""
    start, end = _window(months)
    rows = list(
        released_versions(start, end)
        .annotate(month=TruncMonth("released_at", tzinfo=timezone.get_default_timezone()))
        .values("month")
        .annotate(n=Count("pk"), amended=Count("pk", filter=Q(amends__isnull=False)))
        .order_by()
    )
    cells = {}
    for row in rows:
        cells[_key(row)] = Cell(row["amended"], row["n"])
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
    """On-time delivery for one month (the Laboratory page's figure): a Cell. Two queries."""
    return delivery_months([month])[month.key]
