"""Which orders are delivered, for the Clients and projects page and the lists it opens.

There is one definition of delivery, in `core.performance` (docs/product.md, "On-time and
turnaround"): an order is delivered at the first release at which every test requested by then on
its non-rejected samples is delivered, a test added later is new work, and the delivery target is
the one in effect at that moment. This module only asks that function about the orders of a
scope: the orders delivered in a period with their outcome, and the orders delivered at any time
that have no invoice.
"""

from datetime import UTC, datetime, timedelta

from django.utils import timezone

from commercial.models import InvoiceDraft
from core import performance

BEGINNING = datetime(2000, 1, 1, tzinfo=UTC)


def records(orders, start, end):
    """The delivery records (`core.performance.Delivery`) of the orders among `orders` delivered
    in [start, end)."""
    return performance.delivery_records(start, end, orders, receipts=False)


def reported_uninvoiced(orders):
    """The delivered orders among `orders` (never cancelled) with no invoice draft other than a
    cancelled one. The orders without an invoice are one set, and delivery is read for those
    orders only."""
    live = InvoiceDraft.objects.exclude(status=InvoiceDraft.Status.CANCELLED).values("order_id")
    candidates = orders.filter(cancelled_at__isnull=True).exclude(pk__in=live)
    end = timezone.now() + timedelta(days=1)
    delivered = {record.order_id for record in records(candidates, BEGINNING, end)}
    return orders.filter(pk__in=delivered)
