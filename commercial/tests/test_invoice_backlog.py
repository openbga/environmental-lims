# ruff: noqa: F811
"""The billing backlog names the orders no draft invoice can be created for, as the action does.

`drafting_blockers` reads the whole backlog at once; each case below also runs the draft action on
the same order, so the two cannot disagree.
"""

from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext

from commercial import invoices
from commercial.models import PriceList, QuoteLine
from receipt.models import Order, RequestedTest
from receipt.services import create_order

from .test_invoices import accepted_quote, create, from_quote, received  # noqa: F401

pytestmark = pytest.mark.django_db
# Fixtures imported from test_invoices are used by name as test arguments.


def backlog_row(order_id):
    order = Order.objects.select_related("project").get(pk=order_id)
    definitions = list(
        RequestedTest.objects.filter(sample__order=order).values_list("definition_id", flat=True)
    )
    return (order.pk, order.project_id, order.project.client_id, definitions)


def blockers(*orders):
    return invoices.drafting_blockers(backlog_row(pk) for pk in orders)


def test_an_order_every_test_of_which_a_price_list_prices_is_not_blocked(
    lab,
    received,
    price_list,
):
    assert blockers(received.order_id) == {}
    assert create(lab, received, price_list).total


def test_a_price_list_missing_one_test_blocks_the_order_and_the_action_refuses(
    lab,
    received,
    price_list,
):
    price_list.items.filter(test=lab["tests"]["copper"]).delete()
    assert received.order_id in blockers(received.order_id)
    with pytest.raises(ValidationError, match="no price"):
        create(lab, received, price_list)


def test_no_active_price_list_blocks_the_order_and_the_action_refuses(
    lab,
    received,
    price_list,
):
    PriceList.objects.filter(pk=price_list.pk).update(is_active=False)
    assert received.order_id in blockers(received.order_id)
    with pytest.raises(ValidationError, match="active price list"):
        create(lab, received, price_list)


def test_a_matching_accepted_quote_is_a_source_when_no_price_list_is(
    lab,
    received,
):
    version = accepted_quote(lab)
    assert blockers(received.order_id) == {}
    assert from_quote(lab, received, version).quote_version_id == version.pk


def test_a_quote_that_does_not_match_the_tests_blocks_the_order_and_the_action_refuses(
    lab,
    received,
):
    version = accepted_quote(lab)
    version.lines.filter(kind=QuoteLine.Kind.TEST).last().delete()
    assert received.order_id in blockers(received.order_id)
    with pytest.raises(ValidationError, match="quote"):
        from_quote(lab, received, version)


def test_an_order_without_tests_or_with_too_many_is_blocked(
    lab,
    received,
    price_list,
):
    empty = create_order(actor=lab["pm"], project=lab["a"]["project"], coc_reference="EMPTY")
    found = blockers(empty.pk, received.order_id)
    assert "No tests" in found[empty.pk] and received.order_id not in found
    with patch("commercial.invoices.MAX_LINES", 1):
        assert "more than 1" in blockers(received.order_id)[received.order_id]
        with pytest.raises(ValidationError, match="at most 1"):
            create(lab, received, price_list)


def test_the_backlog_is_read_in_a_fixed_number_of_queries(lab, received, price_list):
    PriceList.objects.filter(pk=price_list.pk).update(is_active=False)
    rows = [backlog_row(received.order_id)] * 1
    with CaptureQueriesContext(connection) as one:
        invoices.drafting_blockers(rows)
    many = [
        (order.pk, order.project_id, order.project.client_id, rows[0][3])
        for order in [
            create_order(actor=lab["pm"], project=lab["a"]["project"], coc_reference=f"EXTRA-{i}")
            for i in range(6)
        ]
    ]
    with CaptureQueriesContext(connection) as seven:
        invoices.drafting_blockers([*rows, *many])
    assert len(seven) == len(one)
