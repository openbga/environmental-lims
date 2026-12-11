# ruff: noqa: F811
"""The Clients and projects page asks the shared delivery definition (core.performance) about a
manager's orders over rolling periods: the edges of the last 30 days and the 30 days before, the
scope, and the delivered orders that have no invoice. What counts as delivered, the target in
effect and on time are tested with Laboratory performance."""

from datetime import timedelta

import pytest
from django.urls import reverse

from commercial.models import InvoiceDraft, PriceList
from core import performance
from core.months import window_of
from receipt.models import Order
from reporting import delivery
from tests.test_laboratory_performance import (  # noqa: F401
    lab,
    local,
    plain_static_storage,
)

pytestmark = pytest.mark.django_db

NOW = local(2026, 12, 1, 12)


def in_period(period, kind=""):
    start, end = window_of(period, NOW)
    return set(performance.delivery_order_ids_between(start, end, kind))


def test_the_periods_are_counted_back_from_now_and_include_their_start_not_their_end(lab):
    start, end = window_of("last30", NOW)
    assert (start, end) == (NOW - timedelta(days=30), NOW)
    assert window_of("prior30", NOW) == (NOW - timedelta(days=60), NOW - timedelta(days=30))
    edge = NOW - timedelta(days=30)
    cases = {
        "at the start of the last 30 days": lab.deliver(edge - timedelta(days=2), edge)[0],
        "a moment before it": lab.deliver(
            edge - timedelta(days=2), edge - timedelta(microseconds=1)
        )[0],
        "at the end": lab.deliver(NOW - timedelta(days=2), NOW)[0],
        "at the start of the 30 days before": lab.deliver(
            edge - timedelta(days=33), NOW - timedelta(days=60)
        )[0],
        "a moment before the 30 days before": lab.deliver(
            edge - timedelta(days=33), NOW - timedelta(days=60, microseconds=1)
        )[0],
    }
    orders = {name: sample.order_id for name, sample in cases.items()}
    last, prior = in_period("last30"), in_period("prior30")
    assert orders["at the start of the last 30 days"] in last
    assert orders["a moment before it"] in prior and orders["a moment before it"] not in last
    assert orders["at the end"] not in last | prior
    assert orders["at the start of the 30 days before"] in prior
    assert orders["a moment before the 30 days before"] not in last | prior


def test_the_outcome_filter_reads_the_target_in_effect_at_delivery(lab):
    released = NOW - timedelta(days=5)
    on_time, _ = lab.deliver(released - timedelta(days=2), released, due=released)
    late, _ = lab.deliver(
        released - timedelta(days=2), released, due=released - timedelta(microseconds=1)
    )
    no_target, _ = lab.deliver(released - timedelta(days=2), released, due=None)
    assert in_period("last30", "on_time") == {on_time.order_id}
    assert in_period("last30", "late") == {late.order_id}
    assert in_period("last30", "no_target") == {no_target.order_id}
    assert in_period("last30", "with_target") == {on_time.order_id, late.order_id}
    assert len(in_period("last30", "")) == 3


def test_the_orders_to_read_are_the_scope_given(lab):
    released = NOW - timedelta(days=5)
    mine, _ = lab.deliver(released - timedelta(days=2), released)
    other, _ = lab.deliver(released - timedelta(days=2), released)
    start, end = window_of("last30", NOW)
    scoped = performance.delivery_records(start, end, Order.objects.filter(pk=mine.order_id))
    assert [record.order_id for record in scoped] == [mine.order_id]
    both = performance.delivery_records(start, end)
    assert {record.order_id for record in both} == {mine.order_id, other.order_id}


def test_reported_orders_without_an_invoice_ignore_a_cancelled_draft_only(lab):
    released = NOW - timedelta(days=5)
    sample, _ = lab.deliver(released - timedelta(days=2), released)
    order = sample.order
    lab.at(NOW)
    assert list(delivery.reported_uninvoiced(Order.objects.all())) == [order]
    draft = InvoiceDraft.objects.create(
        number="INV-D1",
        order=order,
        price_list=PriceList.objects.create(name="Synthetic price list"),
        price_list_revision=1,
        status=InvoiceDraft.Status.CANCELLED,
        order_reference=order.coc_reference,
        project_name="Test Creek Outfall 001",
        client_name="Example Utilities",
        total=0,
        created_by=lab.custodian,
        cancelled_at=NOW,
        cancelled_by=lab.custodian,
        cancel_reason="Synthetic",
    )
    assert list(delivery.reported_uninvoiced(Order.objects.all())) == [order]
    InvoiceDraft.objects.filter(pk=draft.pk).update(
        status=InvoiceDraft.Status.DRAFT, cancelled_at=None, cancelled_by=None, cancel_reason=""
    )
    assert not delivery.reported_uninvoiced(Order.objects.all()).exists()


def test_an_order_not_yet_delivered_is_not_in_the_backlog(lab):
    sample = lab.sample(NOW - timedelta(days=3))
    lab.at(NOW)
    assert sample.order_id not in set(
        delivery.reported_uninvoiced(Order.objects.all()).values_list("pk", flat=True)
    )


def test_a_test_added_after_delivery_does_not_put_the_order_back_in_the_backlog(lab):
    released = NOW - timedelta(days=5)
    sample, _ = lab.deliver(released - timedelta(days=2), released)
    extra = lab.definition("Added later")
    lab.change_tests(sample, released + timedelta(days=1), add=[extra])
    lab.at(NOW)
    assert list(delivery.reported_uninvoiced(Order.objects.all())) == [sample.order]


def test_the_orders_list_opens_the_same_orders_for_a_rolling_period(lab, client):
    released = NOW - timedelta(days=5)
    on_time, _ = lab.deliver(released - timedelta(days=2), released, due=released)
    lab.deliver(released - timedelta(days=2), released, due=None)
    lab.at(NOW)
    client.force_login(lab.admin)
    lab.at(NOW)
    listing = client.get(
        reverse("receipt:order-list"), {"delivered": "last30", "delivery": "on_time"}
    )
    assert [order.pk for order in listing.context["page_obj"]] == [on_time.order_id]
    for params in ({"delivered": "last90"}, {"delivery": "late"}):
        bad = client.get(reverse("receipt:order-list"), params)
        assert bad.context["filter_form"].errors and bad.context["page_obj"].paginator.count == 0
