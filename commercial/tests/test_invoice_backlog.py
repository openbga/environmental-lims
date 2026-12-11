# ruff: noqa: F811
"""The billing backlog names the orders no draft invoice can be created for, as the action does.

`drafting_blockers` plans a draft for every order of the backlog with the same function the draft
action uses (`plan_draft`); each case below also runs the action on the same order, so the two
cannot disagree.
"""

from decimal import Decimal
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from commercial import invoices
from commercial.models import PriceList, QuoteLine
from receipt.models import Order, Project
from receipt.services import create_order, receive_order_sample

from .test_invoices import accepted_quote, create, from_quote, received  # noqa: F401

pytestmark = pytest.mark.django_db


def blockers(*order_ids):
    orders = Order.objects.filter(pk__in=order_ids).select_related("project__client")
    return invoices.drafting_blockers(orders)


def second_lead_sample(lab, received):
    """A second sample of the same order with the same test (lead) as the first one has."""
    order = Order.objects.get(pk=received.order_id)
    return receive_order_sample(
        actor=lab["pm"],
        order_id=order.pk,
        expected_revision=order.revision,
        tests=[lab["tests"]["lead"]],
        containers=[{"description": "250 mL HDPE", "condition": "Intact"}],
        relinquished_by="Synthetic Courier",
        client_sample_id="SYN-FIELD-2",
        matrix=received.matrix,
        collected_at=received.collected_at,
        received_at=received.received_at,
        collection_type="grab",
        collector_name="Synthetic Sampler",
        collection_location="Synthetic outfall",
        cooler_temperature=Decimal("4.125"),
        seal_condition="Intact",
        preservation_check="Checked",
        disposition="proceed",
        current_location="Bench",
    )


def test_an_order_every_test_of_which_a_price_list_prices_is_not_blocked(lab, received, price_list):
    assert blockers(received.order_id) == {}
    assert create(lab, received, price_list).total


def test_a_price_list_missing_one_test_blocks_the_order_and_the_action_refuses(
    lab, received, price_list
):
    price_list.items.filter(test=lab["tests"]["copper"]).delete()
    assert "no price" in blockers(received.order_id)[received.order_id]
    with pytest.raises(ValidationError, match="no price"):
        create(lab, received, price_list)


def test_no_active_price_list_blocks_the_order_and_the_action_refuses(lab, received, price_list):
    PriceList.objects.filter(pk=price_list.pk).update(is_active=False)
    assert received.order_id in blockers(received.order_id)
    with pytest.raises(ValidationError, match="active price list"):
        create(lab, received, price_list)


def test_a_matching_accepted_quote_is_a_source_when_no_price_list_is(lab, received):
    version = accepted_quote(lab)
    assert blockers(received.order_id) == {}
    assert from_quote(lab, received, version).quote_version_id == version.pk


def test_a_quote_that_does_not_match_the_tests_blocks_the_order_and_the_action_refuses(
    lab, received
):
    version = accepted_quote(lab)
    version.lines.filter(kind=QuoteLine.Kind.TEST).last().delete()
    assert received.order_id in blockers(received.order_id)
    with pytest.raises(ValidationError, match="quote"):
        from_quote(lab, received, version)


def test_an_order_without_tests_or_with_too_many_is_blocked(lab, received, price_list):
    empty = create_order(actor=lab["pm"], project=lab["a"]["project"], coc_reference="EMPTY")
    found = blockers(empty.pk, received.order_id)
    assert "Receive samples" in found[empty.pk] and received.order_id not in found
    with patch("commercial.invoices.MAX_LINES", 1):
        assert "at most 1" in blockers(received.order_id)[received.order_id]
        with pytest.raises(ValidationError, match="at most 1"):
            create(lab, received, price_list)


def test_two_samples_with_one_definition_are_two_tests_for_the_backlog_and_the_action(
    lab, received
):
    """A quote line for lead with quantity two matches an order whose two samples both have lead
    (and refuses when the quote says one): the backlog reads one row per requested test, as the
    action does."""
    second_lead_sample(lab, received)
    version = accepted_quote(lab)
    tests = invoices.tests_of([received.order_id])[received.order_id]
    assert len(tests) == 3 and [t.definition.analyte.name for t in tests].count("Lead") == 2
    # One lead line and one copper line: the order has two leads, so the quote does not match.
    assert received.order_id in blockers(received.order_id)
    with pytest.raises(ValidationError, match="quantity"):
        from_quote(lab, received, version)
    # Quantity two for lead matches the two samples.
    line = version.lines.get(test=lab["tests"]["lead"])
    QuoteLine.objects.filter(pk=line.pk).update(quantity=2, amount=line.unit_price * 2)
    assert blockers(received.order_id) == {}
    assert from_quote(lab, received, version).lines.count() == 3


def test_a_total_the_action_refuses_blocks_the_order(lab, received, price_list):
    with patch("commercial.invoices.MAX_AMOUNT", Decimal("50.00")):
        assert "too large" in blockers(received.order_id)[received.order_id]
        with pytest.raises(ValidationError, match="too large"):
            create(lab, received, price_list)
    assert blockers(received.order_id) == {}


def test_the_backlog_is_read_in_a_fixed_number_of_queries(lab, received, price_list):
    PriceList.objects.filter(pk=price_list.pk).update(is_active=False)
    few = Order.objects.filter(pk=received.order_id).select_related("project__client")
    with CaptureQueriesContext(connection) as one:
        invoices.drafting_blockers(few)
    extra = [
        create_order(actor=lab["pm"], project=lab["a"]["project"], coc_reference=f"EXTRA-{i}").pk
        for i in range(6)
    ]
    many = Order.objects.filter(pk__in=[received.order_id, *extra]).select_related(
        "project__client"
    )
    with CaptureQueriesContext(connection) as seven:
        invoices.drafting_blockers(many)
    assert len(seven) == len(one)


def test_the_figure_the_list_and_the_action_agree_on_what_cannot_be_invoiced(
    lab, received, client, monkeypatch
):
    """The dashboard part and the Orders list `billing=unbillable` name the same orders, and the
    action refuses exactly those."""
    from reporting import delivery

    # The shared delivery function decides which orders are delivered; here every order is.
    monkeypatch.setattr(
        delivery, "reported_uninvoiced", lambda orders: orders.filter(cancelled_at__isnull=True)
    )
    second_lead_sample(lab, received)
    version = accepted_quote(lab)
    Project.objects.filter(pk=lab["a"]["project"].pk).update(project_manager=lab["pm"])
    client.force_login(lab["pm"])

    def seen():
        page = client.get(reverse("dashboard-page", args=["projects"]))
        figure = next(
            f
            for f in page.context["figures"]
            if f["label"] == "Reported orders without an invoice: cannot be invoiced yet"
        )
        listing = client.get(figure["url"])
        assert listing.context["page_obj"].paginator.count == figure["count"]
        return figure["count"]

    assert seen() == 1  # lead twice, the quote says once: no source matches
    with pytest.raises(ValidationError):
        from_quote(lab, received, version)
    line = version.lines.get(test=lab["tests"]["lead"])
    QuoteLine.objects.filter(pk=line.pk).update(quantity=2, amount=line.unit_price * 2)
    assert seen() == 0
    assert from_quote(lab, received, version).pk
