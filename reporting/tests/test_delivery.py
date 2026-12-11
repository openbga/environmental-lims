"""On-time delivery arithmetic (reporting.delivery): the definitions of docs/product.md, "On-time
and turnaround", at their boundaries: the first version that cites a result, the target in effect
at that moment, released exactly at the target, no target, rejected samples and amendments."""

from datetime import timedelta

import pytest
from django.utils import timezone

from commercial.models import InvoiceDraft, PriceList
from receipt.models import Order
from receipt.services import reschedule_order
from reporting import delivery, services
from reporting.models import ReportVersion

from .conftest import approve, make_sample
from .test_portal import release

pytestmark = pytest.mark.django_db

EVERYTHING = (timezone.now() - timedelta(days=3650), timezone.now() + timedelta(days=1))


def run(orders=None):
    return {
        d.order_id: d
        for d in delivery.deliveries(Order.objects.all() if orders is None else orders, *EVERYTHING)
    }


def issue(world, people, report=None):
    report = report or world["report_a"]
    release(report, people["approver"])
    return ReportVersion.objects.get(report=report, number=1)


def order_of(world):
    return world["sample_a"].order


def test_released_before_the_target_is_on_time_and_after_it_is_late(world, people):
    order = order_of(world)
    Order.objects.filter(pk=order.pk).update(due_at=timezone.now() + timedelta(days=2))
    issue(world, people)
    found = run()[order.pk]
    assert found.on_time is True and found.outcome == "on_time"

    # A second order whose target had already passed when its report was released.
    other = make_sample(world["project_a"], "VR-A2", [world["definition"]], people["custodian"])
    approve(other, people)
    report = services.create_report(
        actor=people["pm"], project=world["project_a"], title="Late report", samples=[other]
    )
    Order.objects.filter(pk=other.order_id).update(due_at=timezone.now() - timedelta(hours=1))
    issue(world, people, report)
    assert run()[other.order_id].outcome == "late"


def test_released_exactly_at_the_target_is_on_time_and_a_moment_after_is_late(world, people):
    order = order_of(world)
    version = issue(world, people)
    Order.objects.filter(pk=order.pk).update(due_at=version.released_at)
    assert run()[order.pk].on_time is True
    Order.objects.filter(pk=order.pk).update(due_at=version.released_at - timedelta(microseconds=1))
    assert run()[order.pk].on_time is False


def test_an_order_with_no_target_is_counted_apart_never_on_time_or_late(world, people):
    order = order_of(world)
    assert order.due_at is None
    issue(world, people)
    found = run()[order.pk]
    assert found.target is None and found.on_time is None and found.outcome == "no_target"
    tally = delivery.tally(list(run().values()), *EVERYTHING)
    assert (tally.on_time, tally.late, tally.no_target) == (0, 0, 1)
    assert tally.with_target == 0 and tally.percent is None


def test_a_target_changed_after_release_does_not_count(world, people):
    order = order_of(world)
    soon = timezone.now() + timedelta(days=1)
    Order.objects.filter(pk=order.pk).update(due_at=soon)
    order.refresh_from_db()
    issue(world, people)
    # Moved to the past after delivery: the delivery was on time against the target at the time.
    reschedule_order(
        actor=people["pm"],
        order_id=order.pk,
        expected_revision=order.revision,
        due_at=timezone.now() - timedelta(days=5),
        reason="Client asked for an earlier date after delivery",
    )
    found = run()[order.pk]
    assert found.target == soon and found.on_time is True
    # Cleared after delivery: still measured against the target it had at delivery.
    order.refresh_from_db()
    reschedule_order(
        actor=people["pm"],
        order_id=order.pk,
        expected_revision=order.revision,
        due_at=None,
        reason="Target removed later",
    )
    assert run()[order.pk].target == soon


def test_a_target_changed_before_release_uses_the_target_in_effect_then(world, people):
    order = order_of(world)
    Order.objects.filter(pk=order.pk).update(due_at=timezone.now() - timedelta(days=1))
    order.refresh_from_db()
    later = timezone.now() + timedelta(days=3)
    reschedule_order(
        actor=people["pm"],
        order_id=order.pk,
        expected_revision=order.revision,
        due_at=later,
        reason="Extended with the client's agreement before release",
    )
    issue(world, people)
    found = run()[order.pk]
    assert found.target == later and found.on_time is True


def test_an_amendment_does_not_move_the_delivery_time(world, people):
    order = order_of(world)
    first = issue(world, people)
    report = world["report_a"]
    report.refresh_from_db()
    report = services.update_report(
        actor=people["pm"],
        report_id=report.pk,
        expected_revision=report.revision,
        title="Outfall report, corrected title",
        samples=[world["sample_a"]],
        narrative="Corrected narrative",
    )
    release(report, people["approver"], reason="Corrected the narrative")
    assert ReportVersion.objects.filter(report=report).count() == 2
    assert run()[order.pk].delivered_at == first.released_at


def test_an_order_is_delivered_only_when_every_test_on_a_reportable_sample_is(world, people):
    order = order_of(world)
    second = make_sample(world["project_a"], "VR-A3", [world["definition"]], people["custodian"])
    # A second sample of the same chain of custody, approved but not reported yet.
    Sample = type(second)
    Sample.objects.filter(pk=second.pk).update(order=order)
    approve(second, people)
    issue(world, people)  # the report holds only the first sample
    assert order.pk not in run()
    # A sample rejected at receipt does not count toward the delivery of the order.
    Sample.objects.filter(pk=second.pk).update(disposition="reject")
    assert order.pk in run()


def test_the_period_is_after_its_start_and_up_to_its_end(world, people):
    order = order_of(world)
    version = issue(world, people)
    at = version.released_at
    orders = Order.objects.all()
    assert [d.order_id for d in delivery.deliveries(orders, at - timedelta(seconds=1), at)] == [
        order.pk
    ]
    assert delivery.deliveries(orders, at, at + timedelta(days=1)) == []  # start excluded
    assert delivery.deliveries(orders, at - timedelta(days=1), at - timedelta(seconds=1)) == []


def test_orders_are_scoped_by_the_queryset_given(world, people):
    order = order_of(world)
    issue(world, people)
    assert run(Order.objects.filter(project__project_manager=people["pm"])) == {}
    world["project_a"].project_manager = people["pm"]
    world["project_a"].save()
    assert order.pk in run(Order.objects.filter(project__project_manager=people["pm"]))


def test_reported_orders_without_an_invoice_ignore_a_cancelled_draft_only(world, people):
    order = order_of(world)
    assert not delivery.reported_uninvoiced(Order.objects.all()).exists()  # nothing reported yet
    issue(world, people)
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
        created_by=people["pm"],
        cancelled_at=timezone.now(),
        cancelled_by=people["pm"],
        cancel_reason="Synthetic",
    )
    assert list(delivery.reported_uninvoiced(Order.objects.all())) == [order]
    InvoiceDraft.objects.filter(pk=draft.pk).update(
        status=InvoiceDraft.Status.DRAFT, cancelled_at=None, cancelled_by=None, cancel_reason=""
    )
    assert not delivery.reported_uninvoiced(Order.objects.all()).exists()
