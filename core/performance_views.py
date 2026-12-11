"""Laboratory performance: the monthly report page beside Laboratory (administrators).

The figures are computed in core.performance; this module arranges them for the page (summary
table with the month and the month before, twelve-month trend table and line, and the detail of
each figure) and builds the links that open the records behind every number, each a list the
figure's own definition filters (core.performance), so a count equals its list.
"""

from urllib.parse import urlencode

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone

from receipt.forms import StyledForm
from receipt.models import Order

from . import dashboards, performance
from .months import Month, last_complete

CHOICE_MONTHS = 36  # the months the selector offers, the current one included

# What each figure counts, for the sentence "18 of 20 orders".
UNITS = {
    "on_time": "orders",
    "turnaround": "orders",
    "holding": "results",
    "rework": "batches",
    "returned": "revisions",
    "receipt": "samples",
    "amendments": "versions",
}
TITLES = dict(performance.FIGURES)


def _url(name, **params):
    return f"{reverse(name)}?{urlencode(params)}"


def _orders(month, delivery="", priority=""):
    params = {"delivered": month.key}
    if delivery:
        params["delivery"] = delivery
    if priority:  # the order's turnaround choice as it stands now (see "by current priority")
        params["priority"] = priority
    return _url("receipt:order-list", **params)


# For each figure: where its numerator and its denominator open, for a month.
def _links(figure, month):
    key = month.key
    match figure:
        case "on_time":
            return _orders(month, "on_time"), _orders(month, "with_target")
        case "turnaround":
            return _orders(month, "with_target"), _orders(month, "with_target")
        case "holding":
            base = {"reviewed": key, "approval": "first"}
            return (
                _url("analytical:reviewed-list", **base, holding="exceeded"),
                _url("analytical:reviewed-list", **base, holding="evaluated"),
            )
        case "rework":
            return (
                _url("analytical:batch-list", closed=key, rework="yes"),
                _url("analytical:batch-list", closed=key),
            )
        case "returned":
            return (
                _url("analytical:reviewed-list", reviewed=key, decision="returned"),
                _url("analytical:reviewed-list", reviewed=key),
            )
        case "receipt":
            return (
                _url("receipt:sample-list", received_month=key, at_receipt="exception"),
                _url("receipt:sample-list", received_month=key, at_receipt="recorded"),
            )
        case "amendments":
            return (
                _url("reporting:version-list", released=key, kind="amendment"),
                _url("reporting:version-list", released=key),
            )
    raise KeyError(figure)


def share_text(value):
    return "No records" if value is None else f"{value}%"


def days_text(value):
    return "No orders" if value is None else f"{value} days"


def _signed(value, unit):
    if value is None:
        return "Not available"
    return f"{format(value, '+.1f')} {unit}" if value else f"0.0 {unit}"


signed = _signed  # the Clients and projects page formats its changes the same way


def _cell(report, figure, month):
    """A number of the page: its text, counts and the lists behind it, for one month."""
    cell = report.cell(figure, month)
    numerator_url, denominator_url = _links(figure, month)
    return {
        "month": month,
        "share": cell.share,
        "text": share_text(cell.share),
        "numerator": cell.numerator,
        "denominator": cell.denominator,
        "unit": UNITS[figure],
        "numerator_url": numerator_url,
        "denominator_url": denominator_url,
        "extra": cell.extra,
    }


def _summary(report):
    month, previous = report.month, report.previous
    rows = []
    for figure, title in performance.FIGURES:
        if figure == "turnaround":
            continue
        now, before = _cell(report, figure, month), _cell(report, figure, previous)
        rows.append(
            {
                "key": figure,
                "title": title,
                "current": now,
                "previous": before,
                "change": _signed(performance.change(now["share"], before["share"]), "points"),
            }
        )
        if figure == "on_time":
            rows.append(_turnaround(report))
    return rows


def _turnaround(report):
    month, previous = report.month, report.previous
    now, before = _cell(report, "turnaround", month), _cell(report, "turnaround", previous)
    extra, was = now["extra"], before["extra"]
    return {
        "key": "turnaround",
        "title": "Turnaround",
        "turnaround": True,
        "current": now,
        "previous": before,
        "median": days_text(extra.get("median_days")),
        "p90": days_text(extra.get("p90_days")),
        "previous_median": days_text(was.get("median_days")),
        "previous_p90": days_text(was.get("p90_days")),
        "change_median": _signed(
            performance.change(extra.get("median_days"), was.get("median_days")), "days"
        ),
        "change_p90": _signed(
            performance.change(extra.get("p90_days"), was.get("p90_days")), "days"
        ),
    }


def _trend(report):
    """One row per month, newest first: every figure's share with its counts and its list."""
    rows = []
    for month in reversed(report.months):
        row = {"month": month, "current": month == report.month, "cells": {}}
        for figure, _ in performance.FIGURES:
            if figure == "turnaround":
                extra = report.cell("turnaround", month).extra
                row["median"] = days_text(extra.get("median_days"))
                row["p90"] = days_text(extra.get("p90_days"))
                continue
            row["cells"][figure] = _cell(report, figure, month)
        rows.append(row)
    return rows


def _chart(report):
    """The payload of the two charts. Values are the exact strings of the table beside them; the
    script only gives them positions."""
    months = report.months

    def series(figure):
        return [
            None if (value := report.cell(figure, month).share) is None else str(value)
            for month in months
        ]

    def days(name):
        values = []
        for month in months:
            value = report.cell("turnaround", month).extra.get(name)
            values.append(None if value is None else str(value))
        return values

    return {
        "labels": [month.label for month in months],
        "shares": [
            {"key": figure, "label": TITLES[figure], "values": series(figure)}
            for figure in ("on_time", "holding", "rework", "returned", "receipt", "amendments")
        ],
        "days": [
            {"key": "median", "label": "Median turnaround", "values": days("median_days")},
            {"key": "p90", "label": "90th percentile turnaround", "values": days("p90_days")},
        ],
    }


def _method_rows(table, codes, month, numerator, denominator, links):
    """One row per method with its counts; `links(method id)` gives the lists behind the numerator
    and the denominator for that method and month."""
    rows = []
    for row in performance.method_breakdown(table, codes, month, numerator, denominator):
        numerator_url, denominator_url = links(row["method"])
        rows.append(
            {
                "code": row["code"],
                "numerator": row["cell"].numerator,
                "denominator": row["cell"].denominator,
                "text": share_text(row["cell"].share),
                "numerator_url": numerator_url,
                "denominator_url": denominator_url,
            }
        )
    return rows


def _details(report):
    month = report.month
    on_time = report.cell("on_time")
    priorities = [
        {
            "label": dict(Order.Priority.choices)[priority],
            "cell": cell,
            "text": share_text(cell.share),
            "numerator_url": _orders(month, "on_time", priority),
            "denominator_url": _orders(month, "with_target", priority),
        }
        for priority, cell in on_time.extra.get("priorities", {}).items()
    ]
    holding_table, holding_codes = report.holding_methods
    rework_table, rework_codes = report.rework_methods
    returned_table, returned_codes = report.returned_methods
    receipt = report.cell("receipt")
    holding = report.cell("holding")
    key = month.key
    return {
        "on_time": {
            "delivered": on_time.extra.get("delivered", 0),
            "late": on_time.extra.get("late", 0),
            "no_target": on_time.extra.get("no_target", 0),
            "delivered_url": _orders(month),
            "late_url": _orders(month, "late"),
            "no_target_url": _orders(month, "no_target"),
            "priorities": priorities,
            "turnaround_orders": on_time.extra.get("turnaround_orders", 0),
        },
        "holding": {
            "not_evaluated": holding.extra.get("not_evaluated", 0),
            "approved": holding.extra.get("approved", 0),
            "not_evaluated_url": _url(
                "analytical:reviewed-list",
                reviewed=key,
                approval="first",
                holding="unevaluated",
            ),
            "approved_url": _url("analytical:reviewed-list", reviewed=key, approval="first"),
            "methods": _method_rows(
                holding_table,
                holding_codes,
                month,
                lambda status: status == "exceeded",
                lambda status: status in ("met", "exceeded"),
                lambda method: (
                    _url(
                        "analytical:reviewed-list",
                        reviewed=key,
                        approval="first",
                        holding="exceeded",
                        method=method,
                    ),
                    _url(
                        "analytical:reviewed-list",
                        reviewed=key,
                        approval="first",
                        holding="evaluated",
                        method=method,
                    ),
                ),
            ),
        },
        "rework": {
            "methods": _method_rows(
                rework_table,
                rework_codes,
                month,
                lambda flag: bool(flag),
                lambda flag: True,
                lambda method: (
                    _url("analytical:batch-list", closed=key, rework="yes", method=method),
                    _url("analytical:batch-list", closed=key, method=method),
                ),
            )
        },
        "returned": {
            "methods": _method_rows(
                returned_table,
                returned_codes,
                month,
                lambda status: status == "returned",
                lambda status: True,
                lambda method: (
                    _url(
                        "analytical:reviewed-list", reviewed=key, decision="returned", method=method
                    ),
                    _url("analytical:reviewed-list", reviewed=key, method=method),
                ),
            )
        },
        "receipt": {
            "splits": [
                {
                    "label": label,
                    "count": receipt.extra.get(name, 0),
                    "url": _url("receipt:sample-list", received_month=key, at_receipt=name),
                }
                for label, name in (
                    ("Hold", "hold"),
                    ("Qualify", "qualify"),
                    ("Reject", "reject"),
                    ("Discrepancy recorded", "discrepancy"),
                )
            ],
            "not_recorded": receipt.extra.get("not_recorded", 0),
            "not_recorded_url": _url(
                "receipt:sample-list", received_month=key, at_receipt="not_recorded"
            ),
        },
        "amendments": report.latest_amendments,
        "all_amendments_url": _url("reporting:version-list", released=key, kind="amendment"),
    }


class MonthForm(StyledForm, forms.Form):
    month = forms.ChoiceField(
        label="Month",
        help_text="Calendar month in laboratory time. The month in progress is incomplete.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        current = Month.current()
        self.fields["month"].choices = [
            (month.key, month.label + (" (in progress)" if month == current else ""))
            for month in reversed(current.trailing(CHOICE_MONTHS))
        ]


@login_required
def performance_page(request):
    ctx = dashboards.Context(request.user)
    if not ctx.has("admin"):  # a client account holds no role, so it is refused here too
        raise PermissionDenied("Laboratory performance is for administrators.")
    pages = dashboards.pages_for(ctx)
    now = timezone.now()
    default = last_complete(now).key
    form = MonthForm({"month": request.GET.get("month", default)})
    context = {
        "page_title": dashboards.PERFORMANCE_TITLE,
        "page_tabs": dashboards.tabs(pages, ctx, "performance"),
        "form": form,
        "calculated_at": now,
    }
    if form.is_valid():
        report = performance.compute(Month.parse(form.cleaned_data["month"]))
        context.update(
            report=report,
            month=report.month,
            previous=report.previous,
            summary=_summary(report),
            trend=_trend(report),
            chart=_chart(report),
            details=_details(report),
        )
    return render(request, "core/performance.html", context)
