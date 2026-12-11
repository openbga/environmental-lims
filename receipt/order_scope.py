"""The Chains of custody list's work and delivery filters, shared with the Clients and projects
dashboard so a figure and the list it opens read the same rows."""

from django.db.models import Count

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


def refine_orders(queryset, cleaned, *, user, now):
    """Apply the filters of the Chains of custody list that need more than one lookup."""
    queryset = apply_manager(queryset, cleaned.get("manager", ""), user)
    if cleaned.get("work") == "outstanding":
        queryset = with_outstanding_tests(queryset)
    if cleaned.get("billing") == "uninvoiced":
        queryset = delivery.reported_uninvoiced(queryset)
    if cleaned.get("deadline") == "unscheduled":
        queryset = without_target(queryset)
    if period := cleaned.get("delivered"):
        ids = delivery.delivered_order_ids(queryset, now, period, cleaned.get("outcome", ""))
        queryset = queryset.filter(pk__in=ids)
    return queryset
