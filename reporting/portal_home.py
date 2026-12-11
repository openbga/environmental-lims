"""The client portal home: the signed-in client's own work on the dashboard frame.

Same frame as the staff pages (`core.dashboards`: a page of sections, each figure the count of the
list it opens), with the client's records only: every queryset starts from the portal's own client
scopes (`portal_views.client_samples`, `client_report_rows`, the client's submissions), so a figure
never counts another client's records and its list, which applies the same scope, shows the same
number. The delivery date is shown only as the date agreed with the laboratory.

Product rules: docs/product.md, "Client portal home".
"""

from collections import Counter

from django.db.models import Count, F, Q
from django.urls import reverse

from commercial.models import Submission
from core import dashboards
from core.dashboard_figures import Part, list_link, queue

from . import portal_views as portal

SUBMISSIONS = "client_commercial:submission-list"
SAMPLES = "portal:sample-list"
REPORTS = "portal:report-list"


def returned_and_drafts(ctx):
    """Submissions the client has to act on: returned for changes, and drafts not yet sent."""
    mine = Submission.objects.filter(client_id=ctx.user.client_id)
    return {
        "queues": [
            queue(
                "Submissions returned for changes",
                mine.filter(status=Submission.Status.RETURNED),
                SUBMISSIONS,
                {"status": "returned"},
                oldest="submitted_at",
                tone="warning",
                status="Needs your changes",
            ),
            queue(
                "Draft submissions not yet sent",
                mine.filter(status=Submission.Status.DRAFT),
                SUBMISSIONS,
                {"status": "draft"},
                oldest="created_at",
                status="Not sent",
            ),
        ]
    }


def samples_in_progress(ctx):
    """Samples received and not yet reported, the part past the order's delivery date, and the five
    orders with the nearest delivery dates (each row opens its samples by chain of custody)."""
    rows = portal.client_sample_rows(ctx.user).filter(portal.open_samples_q(ctx.user))
    found = queue(
        "Samples in progress",
        rows,
        SAMPLES,
        {"status": "open"},
        oldest="received_at",
        tone="progress",
        status="In progress",
        parts=[
            Part("past their delivery date", Q(order__due_at__lt=ctx.now), {"deadline": "overdue"})
        ],
        counts={"undated": Q(order__due_at__isnull=True)},
    )
    if undated := found["counts"]["undated"]:
        found["note"] = (
            f"{undated} sample{'s have' if undated != 1 else ' has'} no delivery date yet; "
            "the laboratory has not agreed one."
        )
    nearest = (
        rows.order_by()
        .values("order_id", "order__coc_reference", "order__project__name", "order__due_at")
        .annotate(samples=Count("pk"))
        .order_by(F("order__due_at").asc(nulls_last=True), "order_id")[:5]
    )
    table_rows = []
    for row in nearest:
        reference = row["order__coc_reference"]
        table_rows.append(
            {
                "reference": reference,
                "project": row["order__project__name"],
                "due_at": row["order__due_at"],
                "samples": row["samples"],
                "overdue": bool(row["order__due_at"] and row["order__due_at"] < ctx.now),
                # Each row opens its own order's samples (by the order's id, which the list
                # validates against the client's own orders): a list with the same count.
                "url": list_link(SAMPLES, {"status": "open", "order": row["order_id"]}),
                "list_params": {"status": "open", "order": str(row["order_id"])},
                "count": row["samples"],
            }
        )
    return {
        "queues": [found],
        "table": {
            "kind": "deliveries",
            "title": "Nearest delivery dates",
            "url": f"{reverse(SAMPLES)}?status=open",
            "link_label": "All samples in progress",
            "empty_title": "No samples are in progress",
            "empty_body": "Samples appear here once the laboratory has received them, nearest "
            "delivery date first.",
            "rows": table_rows,
        },
    }


def held_or_rejected(ctx):
    """Samples on hold or rejected at receipt, as counts, with the five newest."""
    rows = portal.client_samples(ctx.user)
    queues = [
        queue(
            label,
            rows.filter(status=status),
            SAMPLES,
            {"status": status},
            oldest="received_at",
            tone="hold" if status == "on_hold" else "danger",
            status=word,
        )
        for label, status, word in (
            ("Samples on hold", "on_hold", "On hold"),
            ("Samples rejected at receipt", "rejected", "Rejected"),
        )
    ]
    newest = rows.filter(status__in=portal.ATTENTION_STATUSES).order_by("-received_at", "pk")[:5]
    return {
        "queues": queues,
        "table": {
            "kind": "samples",
            "title": "Newest held or rejected samples",
            "url": f"{reverse(SAMPLES)}?status=attention&sort=-received_at",
            "link_label": "All held or rejected samples",
            "empty_title": "No sample is held or rejected",
            "empty_body": "Samples the laboratory holds or rejects at receipt appear here. "
            "Contact the laboratory about them.",
            "rows": [
                {"pk": sample.pk, "sample": sample} for sample in portal._with_status(list(newest))
            ],
        },
    }


def reports(ctx):
    """Reports amended in the last 30 days, and the five latest reports."""
    rows = portal.client_report_rows(ctx.user)
    found = queue(
        "Reports amended in the last 30 days",
        portal.recently_amended(rows, ctx.now),
        REPORTS,
        {"amended": "recent"},
        oldest="released_at",
        tone="info",
        status="Amended",
    )
    latest = rows.order_by("-released_at", "pk")[:5]
    return {
        "queues": [found],
        "table": {
            "kind": "reports",
            "title": "Latest reports",
            "url": reverse(REPORTS),
            "link_label": "All reports",
            "empty_title": "No reports issued yet",
            "empty_body": "Reports appear here as soon as the laboratory releases them.",
            "rows": [
                {
                    "pk": report.pk,
                    "report": report,
                    "url": reverse("portal:report-detail", args=[report.pk]),
                    "pdf_url": reverse(
                        "portal:report-pdf", args=[report.pk, report.latest_version]
                    ),
                }
                for report in latest
            ],
        },
    }


HOME = dashboards.Page(
    "portal-home",
    "Home",
    "What the laboratory needs from you, when your results will arrive and what is new.",
    lambda ctx: True,
    (
        dashboards.Section("submissions", "Submissions", "work", "intake", returned_and_drafts),
        dashboards.Section(
            "progress", "Samples in progress", "work", "bench", samples_in_progress, table=True
        ),
        dashboards.Section(
            "attention", "Held or rejected samples", "risk", "intake", held_or_rejected, table=True
        ),
        dashboards.Section("reports", "Reports", "recent", "release", reports, table=True),
    ),
    assigned=False,
)
# The staff tiers' names do not fit a client: these say what each is for on the portal.
TIER_NAMES = {"work": "Your work with the laboratory", "risk": "Needs your attention"}


def home_context(user):
    """The context of the portal home: the frame's sections and figures, the samples by status and
    the counts of the page's meta line. A handful of queries however much the client has."""
    ctx = dashboards.Context(user)
    sections = dashboards.calculate(HOME, ctx)
    counts = Counter(portal.client_samples(user).values_list("status", flat=True))
    return {
        "dashboard": HOME,
        "sections": sections,
        "tiers": dashboards.tiers(sections, TIER_NAMES),
        "figures": dashboards.flat_figures(sections),
        "calculated_at": ctx.now,
        "project_count": portal.client_projects(user).count(),
        "status_counts": [(k, label, tone, counts[k]) for k, label, tone in portal.SAMPLE_STATUSES],
        "open_count": sum(counts[k] for k in portal.OPEN_STATUSES),
    }
