"""Delivery: when a requested test and an order were delivered, and whether that was on time.

The product document ("On-time and turnaround") defines it, and this module is the one place that
reads it, for the Clients and projects figure and the Orders list it opens:

- A requested test is **delivered** when the first issued report version that cites its result (any
  revision) or its accepted external result is released. A later amendment does not move it.
- An order is **delivered** when every requested test on its non-rejected samples is delivered;
  its delivery time is the latest of those. A cancelled order, and an order with no such test,
  is never delivered.
- The **target in effect** is the order's delivery target as it stood at that moment: the order's
  reschedule events (`order.rescheduled`, each with the target before and after) give it, and a
  change made after delivery does not count. An order delivered with no target at that moment is
  counted apart, never as on time or late.
- **On time** is delivered at or before the target (a release exactly at the target is on time).

Everything is read from stored times and recorded events; nothing is inferred from current state
where an event exists.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db.models import Exists, Min, OuterRef, Q
from django.utils.dateparse import parse_datetime

from analytical.models import ResultRevision
from core.models import AuditEvent
from receipt.models import RequestedTest
from receipt.subcontract_models import SubcontractResult

RESCHEDULED = "order.rescheduled"

# Calendar-free periods counted back from the moment of reading, as (days back to its start,
# days back to its end): the last 30 days, and the 30 days before them.
PERIODS = {"last30": (30, 0), "prior30": (60, 30)}
OUTCOMES = {"on_time": "On time", "late": "Late", "no_target": "No delivery target"}


def window(period, now):
    """(start, end) of a named period: delivered after `start` and at or before `end`."""
    back, forward = PERIODS[period]
    return now - timedelta(days=back), now - timedelta(days=forward)


# ----------------------------------------------------------------------------------- SQL form


def test_delivered(test=None):
    """An Exists on a requested test (the outer one by default): an issued report version cites a
    revision of its result or its accepted external result."""
    test = test or OuterRef("pk")
    internal = ResultRevision.objects.filter(
        result__requested_test=test, report_versions__isnull=False
    )
    external = SubcontractResult.objects.filter(
        subcontract__requested_test=test, report_versions__isnull=False
    )
    return Exists(internal) | Exists(external)


def _reportable_tests():
    """The requested tests of the outer order that count toward its delivery: those on samples
    not rejected at receipt."""
    return RequestedTest.objects.filter(sample__order=OuterRef("pk")).exclude(
        sample__disposition="reject"
    )


def fully_delivered(orders):
    """Orders (not cancelled) with at least one reportable test and every one of them delivered."""
    tests = _reportable_tests()
    return orders.filter(
        Exists(tests), ~Exists(tests.exclude(test_delivered())), cancelled_at__isnull=True
    )


def reported_uninvoiced(orders):
    """Delivered orders with no invoice draft other than a cancelled one."""
    from commercial.models import InvoiceDraft

    live = InvoiceDraft.objects.filter(order=OuterRef("pk")).exclude(
        status=InvoiceDraft.Status.CANCELLED
    )
    return fully_delivered(orders).exclude(Exists(live))


# ------------------------------------------------------------------------------ Python form


@dataclass(frozen=True)
class Delivery:
    """One delivered order: when, against which target (None: it had none) and whether on time
    (None when there was no target)."""

    order_id: object  # the order's primary key
    delivered_at: datetime
    target: datetime | None
    on_time: bool | None

    @property
    def outcome(self):
        if self.on_time is None:
            return "no_target"
        return "on_time" if self.on_time else "late"


def _target_at(moment, current, events):
    """The target in effect at `moment`: the target before the first change made after it, or the
    order's current target when it was not changed since."""
    for occurred_at, before in events:
        if occurred_at > moment:
            return before
    return current


def _parse(text):
    return parse_datetime(text) if text else None


def deliveries(orders, since, until):
    """The orders among `orders` (a queryset, scope already applied) delivered after `since` and at
    or before `until`, each with the target in effect at delivery. A bounded number of queries
    however many orders: candidates, their tests, first releases (internal, external) and the
    reschedule events."""
    cancelled_out = orders.filter(cancelled_at__isnull=True)
    # Some test of a delivered order was first released in the period, so some link to a version
    # released after `since` exists: a superset of the candidates, narrowed below.
    internal = ResultRevision.objects.filter(report_versions__released_at__gt=since).values(
        "result__requested_test__sample__order"
    )
    external = SubcontractResult.objects.filter(report_versions__released_at__gt=since).values(
        "subcontract__requested_test__sample__order"
    )
    candidates = dict(
        cancelled_out.filter(Q(pk__in=internal) | Q(pk__in=external)).values_list("pk", "due_at")
    )
    if not candidates:
        return []
    tests = list(
        RequestedTest.objects.filter(sample__order__in=candidates)
        .exclude(sample__disposition="reject")
        .values_list("pk", "sample__order_id")
    )
    test_ids = [test for test, _ in tests]
    first = {}
    for rows in (
        ResultRevision.objects.filter(
            result__requested_test__in=test_ids, report_versions__isnull=False
        )
        .order_by()
        .values("result__requested_test")
        .annotate(first=Min("report_versions__released_at"))
        .values_list("result__requested_test", "first"),
        SubcontractResult.objects.filter(
            subcontract__requested_test__in=test_ids, report_versions__isnull=False
        )
        .order_by()
        .values("subcontract__requested_test")
        .annotate(first=Min("report_versions__released_at"))
        .values_list("subcontract__requested_test", "first"),
    ):
        for test, released in rows:
            first[test] = min(released, first.get(test, released))
    by_order = {}
    for test, order in tests:
        by_order.setdefault(order, []).append(first.get(test))
    delivered = {
        order: max(times)
        for order, times in by_order.items()
        if times and None not in times and since < max(times) <= until
    }
    if not delivered:
        return []
    history = {}
    events = AuditEvent.objects.filter(
        object_type="receipt.order", action=RESCHEDULED, object_id__in=[str(o) for o in delivered]
    ).order_by("occurred_at", "pk")
    for event in events:
        history.setdefault(event.object_id, []).append(
            (event.occurred_at, _parse(event.before.get("due_at")))
        )
    found = []
    for order, moment in sorted(delivered.items()):
        target = _target_at(moment, candidates[order], history.get(str(order), ()))
        found.append(Delivery(order, moment, target, None if target is None else moment <= target))
    return found


def delivered_order_ids(orders, now, period, outcome=""):
    """Ids of the orders delivered in a named period (and, when given, with that outcome):
    what the Orders list's `delivered` and `outcome` filters keep."""
    since, until = window(period, now)
    return [
        d.order_id for d in deliveries(orders, since, until) if not outcome or d.outcome == outcome
    ]


@dataclass(frozen=True)
class Tally:
    """Orders delivered in one period: on time, late and those delivered with no target."""

    on_time: int = 0
    late: int = 0
    no_target: int = 0

    @property
    def with_target(self):
        return self.on_time + self.late

    @property
    def percent(self):
        """On time as a whole-number share of the orders that had a target, None with none."""
        return round(100 * self.on_time / self.with_target) if self.with_target else None


def tally(found, since, until):
    counts = {"on_time": 0, "late": 0, "no_target": 0}
    for d in found:
        if since < d.delivered_at <= until:
            counts[d.outcome] += 1
    return Tally(**counts)
