"""The Chains of custody list's work and delivery filters, shared with the Clients and projects
dashboard so a figure and the list it opens read the same rows."""

from django.db.models import Count

from core import performance
from core.months import window_of
from core.project_scope import apply_manager
from reporting import delivery

from .models import Order
from .scheduling import order_has_outstanding_tests


def order_rows():
    """The orders of the list: each with its client and project and a count of its samples."""
    return Order.objects.select_related("project__client").annotate(sample_count=Count("samples"))


def with_outstanding_tests(orders):
    """Orders with at least one test the schedule lists as outstanding work (not reported, not on a
    sample rejected at receipt)."""
    return orders.filter(order_has_outstanding_tests())


def without_target(orders):
    """Orders with received samples and no delivery target: they cannot be counted as on time.
    Needs the `sample_count` annotation of order_rows."""
    return orders.filter(due_at__isnull=True, cancelled_at__isnull=True, sample_count__gt=0)


def invoicing_backlog(orders):
    """The fully reported orders without an invoice among `orders`, read once with their project
    and client (what the draft invoice action plans from): a list of Order."""
    return list(delivery.reported_uninvoiced(orders).select_related("project__client"))


def blocked_orders(backlog):
    """{order id: what stops it} for the orders of `invoicing_backlog` that no draft invoice can
    be created for now: `commercial.invoices.drafting_blockers`, the draft action's own checks."""
    from commercial.invoices import drafting_blockers

    return drafting_blockers(backlog)


def cannot_be_invoiced(orders):
    """The orders of the backlog among `orders` for which no draft invoice can be created."""
    return orders.filter(pk__in=list(blocked_orders(invoicing_backlog(orders))))


def refine_orders(queryset, cleaned, *, user, now):
    """Apply the filters of the Chains of custody list that need more than one lookup."""
    queryset = apply_manager(queryset, cleaned.get("manager", ""), user)
    if cleaned.get("work") == "outstanding":
        queryset = with_outstanding_tests(queryset)
    if cleaned.get("billing") == "uninvoiced":
        queryset = delivery.reported_uninvoiced(queryset)
    elif cleaned.get("billing") == "unbillable":
        queryset = cannot_be_invoiced(queryset)
    if cleaned.get("deadline") == "unscheduled":
        queryset = without_target(queryset)
    if period := cleaned.get("delivered"):
        # The orders Laboratory performance counts as delivered in the period, of these orders.
        start, end = window_of(period, now)
        ids = performance.delivery_order_ids_between(
            start, end, cleaned.get("delivery", ""), queryset
        )
        queryset = queryset.filter(pk__in=ids)
    return queryset
