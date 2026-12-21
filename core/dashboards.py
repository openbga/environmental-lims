"""Role dashboards: the frame every page is registered in.

A page is one registration in PAGES: a key (also its URL, /dashboard/<key>/), a title, who may
open it and its sections. A section is a function that returns queues (a figure, the link to the
list it counts and its parts) and, where the product document asks for one, a table of the five
nearest items. Pages are checked here for the product's limits (seven items, work before risk).

The frame does the rest for every page: which pages an account holds, which opens first, the
section that fails alone (each section runs in its own savepoint and shows that it could not be
calculated while the others render), and the time of calculation. Nothing is stored or cached
between requests. Figures live in core.dashboard_figures; this module knows no figure.

Product rules: docs/product.md, "Next: role dashboards".
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cached_property

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from accounts.roles import assigned_groups, can_authorize_release, expand_roles

from . import dashboard_figures as figures

logger = logging.getLogger(__name__)

PAGE_PREFERENCE = "dashboard.page"  # the key in core.preferences: the last page chosen
MAX_ITEMS = 7  # items on a rendered page: a queue, or a line of related queues, is one item
# Everything the page renders as its own panel is an item: each declared section, a table panel a
# section renders on its own, and the "Assigned to you" line the frame adds. A page therefore
# declares sections plus table panels totalling at most six.
MAX_SECTIONS = MAX_ITEMS - 1
TIERS = (
    ("work", "Work"),
    ("risk", "Risk"),
    ("performance", "Performance"),
    ("assigned", "Assigned to you"),
    ("recent", "Recently received"),
)
TIER_ORDER = [key for key, _ in TIERS]
PERFORMANCE_TITLE = "Laboratory performance"
# Tiers whose figures are not work waiting for the person: they do not make "waiting" totals.
NOT_WAITING = ("recent", "performance")
COULD_NOT_CALCULATE = "This section could not be calculated. The rest of the page is not affected."


@dataclass
class Context:
    """What a section is calculated for: one account at one moment. Roles and the release
    permission are read once per request, whatever the number of sections."""

    user: object
    now: object = field(default_factory=timezone.now)
    # "mine" (the projects the person manages) or "all", for a page with a scope switch; blank
    # on every other page. The Clients and projects figures read it (`mine`).
    scope: str = ""

    @cached_property
    def groups(self):
        return assigned_groups(self.user)

    @cached_property
    def roles(self):
        return expand_roles(self.groups)

    @cached_property
    def today(self):
        return timezone.localdate(self.now)

    @cached_property
    def can_release(self):
        return can_authorize_release(self.user)

    @property
    def mine(self):
        return self.scope == "mine"

    @cached_property
    def manages_projects(self):
        return self.user.managed_projects.exists()

    def has(self, *roles):
        return bool(self.roles.intersection(roles))

    # Shared by the sections that need it: loaded once, on first use.
    @cached_property
    def qc_findings(self):
        return figures.page_qc_findings()

    @cached_property
    def in_house(self):
        return figures.in_house_totals(self)


@dataclass(frozen=True)
class Section:
    """One item of a page. `build(ctx)` returns a dict with `queues` (a list of figures from
    core.dashboard_figures.queue), optionally `table` (a five-row table), `recent` (rows for
    the recently received list) and `links` ([{label, url}]: a plain link on the line, for a
    list that has no figure here). `family` is the line's accent: a laboratory area."""

    key: str
    title: str
    tier: str
    family: str
    build: Callable
    table: bool = False  # renders a table panel of its own after its line: one more item


@dataclass(frozen=True)
class Page:
    key: str
    title: str
    summary: str
    allowed: Callable  # (Context) -> bool
    sections: tuple
    scoped: bool = False  # offers the My projects / All projects switch (see choose_scope)
    assigned: bool = True  # staff pages end with the Assigned to you line; the portal's does not

    def __post_init__(self):
        if self.own_items > MAX_ITEMS - self.assigned:
            raise ImproperlyConfigured(
                f"{self.key}: {self.own_items} sections and table panels; the page may show "
                f"{MAX_ITEMS} items including its Assigned to you line, so declare at most "
                f"{MAX_ITEMS - self.assigned}"
            )
        tiers = [TIER_ORDER.index(section.tier) for section in self.sections]
        if tiers != sorted(tiers):
            raise ImproperlyConfigured(f"{self.key}: sections out of order, see TIERS")

    @property
    def own_items(self):
        """Panels the page declares: its sections and the table panels they render."""
        return len(self.sections) + sum(section.table for section in self.sections)

    @property
    def rendered_items(self):
        """Items on the rendered page: its own panels and the Assigned to you line."""
        return self.own_items + self.assigned

    @property
    def url(self):
        return reverse("dashboard-page", args=[self.key])


def _lines(*names):
    """A section made of the queue builders of core.dashboard_figures with these names; a
    builder that returns None (not for this account) is left out. Looked up when the section is
    calculated, so a test can replace one."""

    def build(ctx):
        queues = [queue for name in names if (queue := getattr(figures, name)(ctx)) is not None]
        return {"queues": queues}

    return build


def _section_of(name):
    """A section that is one figures function returning its own {"queues", "table"} dict."""
    return lambda ctx: getattr(figures, name)(ctx)


def _recent(ctx):
    return {"queues": [], "recent": list(figures.recent_samples())}


def _bench_work(ctx):
    return {
        "queues": [
            figures.not_batched(ctx),
            figures.awaiting_entry(ctx),
            figures.entered_not_submitted(ctx),
            figures.returned_for_correction(ctx),
        ]
    }


def _is_bench(ctx):
    return ctx.has("analyst")


def _is_receipt(ctx):
    return ctx.has("custodian")


def _is_review(ctx):
    return ctx.has("reviewer")


def _is_release(ctx):
    # Staff (the page needs a laboratory role, as every dashboard page does) that hold explicit
    # release authority, exactly as the release POST checks it: a direct permission grant counts,
    # a role bundle without the permission does not (accounts.roles). An account with no staff
    # role is refused before this is asked.
    return ctx.can_release


def _is_projects(ctx):
    return ctx.has("project_manager")


def _is_laboratory(ctx):
    return ctx.has("admin")


# Order here is the documented order: the first page an account holds opens when it has chosen
# none, except that Laboratory opens first for administrators (default_page).
#
# Bench is built to the product document. The other pages carry over the queues their roles had
# on the single page that preceded these, one registration each, until their own increment
# replaces the sections of one page at a time.
PAGES = (
    Page(
        "bench",
        "Bench",
        "What to pick up next, what will miss its holding time, what came back for correction.",
        _is_bench,
        (
            Section("work", "Bench work", "work", "bench", _bench_work),
            Section(
                "holding", "Holding time", "risk", "bench", _section_of("holding_time"), table=True
            ),
            Section(
                "qc",
                "QC failures",
                "risk",
                "bench",
                _section_of("qc_failure_queues"),
            ),
            Section(
                "materials",
                "Equipment and materials",
                "risk",
                "lab",
                _lines("equipment_overdue", "lots_expired"),
            ),
        ),
    ),
    Page(
        "receipt",
        "Receipt",
        "What arrives today, which samples need a decision and which holding times have started.",
        _is_receipt,
        (
            Section(
                "intake",
                "Intake",
                "work",
                "intake",
                _lines("submissions_to_accept", "expected_shipments_due", "samples_on_hold"),
            ),
            Section(
                "holding",
                "Holding time",
                "risk",
                "bench",
                _section_of("holding_not_batched"),
                table=True,
            ),
            Section(
                "storage",
                "Sample storage",
                "risk",
                "intake",
                _lines("retention_elapsed_samples"),
            ),
            Section("recent", "Recently received", "recent", "intake", _recent),
        ),
    ),
    Page(
        "review",
        "Review",
        "Which batch to review next, what QC or holding time holds, what is due to clients"
        " and which calibrations to accept.",
        _is_review,
        (
            Section(
                "technical",
                "Technical review",
                "work",
                "release",
                _lines("review_batches", "review_due", "external_for_review"),
            ),
            Section("mdl", "MDL studies", "work", "bench", _lines("mdl_awaiting_review")),
            Section(
                "calibrations",
                "Calibration acceptance",
                "work",
                "lab",
                _lines("calibrations_to_accept"),
            ),
            Section("qc", "QC failures", "risk", "bench", _section_of("qc_failure_queues")),
            Section("records", "Quality records", "risk", "lab", _section_of("quality_records")),
        ),
    ),
    Page(
        "release",
        "Release",
        "Which report to release next, which issued report needs an amendment and what is due.",
        _is_release,
        (
            Section(
                "reports",
                "Reports",
                "work",
                "release",
                _lines("ready_reports", "changed_reports", "approved_awaiting_report"),
            ),
            Section("blocked", "Not ready", "risk", "release", _lines("unapproved_reports")),
        ),
    ),
    Page(
        "projects",
        "Clients and projects",
        "Paperwork waiting on clients, reports to finish, late deliveries and on-time delivery.",
        _is_projects,
        (
            Section(
                "intake",
                "Submissions and quotes",
                "work",
                "intake",
                _lines("submissions_awaiting_decision", "draft_quotes"),
            ),
            Section(
                "reports",
                "Reports to finish",
                "work",
                "release",
                _lines("draft_reports", "changed_reports", "reported_uninvoiced"),
            ),
            Section(
                "delivery",
                "Work due",
                "risk",
                "bench",
                _section_of("work_due"),
                table=True,
            ),
            Section(
                "performance",
                "On-time delivery",
                "performance",
                "release",
                _section_of("on_time_delivery"),
                table=True,
            ),
        ),
        scoped=True,
    ),
    Page(
        "laboratory",
        "Laboratory",
        "Work in house, what will miss its target or holding time and which records fall due.",
        _is_laboratory,
        (
            Section("stages", "Work in house", "work", "bench", _section_of("work_in_house")),
            Section(
                "deadlines",
                "Delivery targets",
                "work",
                "bench",
                _section_of("deadline_figures"),
            ),
            Section(
                "holding",
                "Holding time and holds",
                "risk",
                "bench",
                _lines("holding_at_risk", "samples_on_hold"),
            ),
            Section(
                "records",
                "Quality records",
                "risk",
                "lab",
                _section_of("laboratory_records"),
                table=True,
            ),
            Section(
                "performance",
                "Performance",
                "performance",
                "lab",
                _section_of("delivery_last_month"),
            ),
        ),
    ),
)
# An internal account with a role but no role page (an approver whose release permission was
# removed) still gets the frame: its Assigned to you line, under this page.
YOU = Page(
    "you",
    "Your work",
    "Records assigned to you.",
    lambda ctx: False,
    (),
)
BY_KEY = {page.key: page for page in (*PAGES, YOU)}

# On every staff page, after the sections, in the account's own words: short and personal.
ASSIGNED = Section(
    "assigned",
    "Assigned to you",
    "assigned",
    "lab",
    _lines("my_nonconformances", "my_training"),
)


def choose_scope(ctx, requested):
    """ "mine" or "all" for a page with the scope switch: the one asked for, else the person's own
    projects. A person who manages no project always sees all (there is nothing of theirs)."""
    if not ctx.manages_projects:
        return "all"
    return requested if requested in ("mine", "all") else "mine"


def scope_links(page, ctx):
    """The My projects / All projects switch of a scoped page as links ([] for any other page or
    for a person who manages no project, who sees everything)."""
    if not page.scoped or not ctx.manages_projects:
        return []
    return [
        {"label": label, "url": f"{page.url}?scope={key}", "current": key == ctx.scope}
        for key, label in (("mine", "My projects"), ("all", "All projects"))
    ]


def pages_for(ctx):
    """The pages this account holds, in the documented order (YOU alone when it holds none)."""
    return [page for page in PAGES if page.allowed(ctx)] or [YOU]


def tabs(pages, ctx, current):
    """The links under the page title: the account's role pages and, for administrators, the
    Laboratory performance report beside them. `current` is a page key or "performance"."""
    found = [
        {"label": page.title, "url": page.url, "current": page.key == current} for page in pages
    ]
    if ctx.has("admin"):
        found.append(
            {
                "label": PERFORMANCE_TITLE,
                "url": reverse("laboratory-performance"),
                "current": current == "performance",
            }
        )
    return found


def default_page(pages, ctx, chosen=None):
    """The page that opens at /: the last one chosen if the account still holds it, else the
    first it holds in the documented order, with Laboratory first for administrators."""
    held = {page.key: page for page in pages}
    if chosen in held:
        return held[chosen]
    if "laboratory" in held and ctx.has("admin"):
        return held["laboratory"]
    return pages[0]


def calculate(page, ctx):
    """Every section of `page` for `ctx`, each in its own savepoint: one that fails is returned
    with `error` set and no figures, and the others are unaffected."""
    results = []
    for section in (*page.sections, *((ASSIGNED,) if page.assigned else ())):
        result = {
            "key": section.key,
            "title": section.title,
            "tier": section.tier,
            "family": section.family,
            "queues": [],
            "table": None,
            "recent": None,
            "links": [],
            "error": "",
        }
        try:
            with transaction.atomic():
                result.update(section.build(ctx))
                if result["table"] and not section.table:
                    raise ImproperlyConfigured(f"{section.key} rendered an undeclared table")
        except Exception:
            logger.exception("Dashboard section %s/%s failed", page.key, section.key)
            result.update(queues=[], table=None, recent=None, links=[], error=COULD_NOT_CALCULATE)
        result["total"] = sum(queue["count"] for queue in result["queues"])
        results.append(result)
    return results


def tiers(results, names=None):
    """The calculated sections grouped by tier, in the product's order, for the template. `names`
    renames tiers where the staff words do not fit (the client portal)."""
    groups = []
    for key, name in TIERS:
        name = (names or {}).get(key, name)
        sections = [result for result in results if result["tier"] == key]
        if sections:
            groups.append(
                {
                    "key": key,
                    "name": name,
                    "sections": sections,
                    # A tier made only of tables (history) has no stations to draw.
                    "stations": any(s["queues"] or s["links"] or s["error"] for s in sections),
                    "total": sum(section["total"] for section in sections),
                    "caption": (
                        "last complete month"
                        if key == "performance"
                        else f"{sum(section['total'] for section in sections):,} waiting"
                    ),
                }
            )
    return groups


def all_clear(results):
    """True only when every section that counts queues calculated and every count is zero. A
    section that failed says nothing about its queues, so it never reads as "nothing waiting"."""
    counted = [section for section in results if section["tier"] not in NOT_WAITING]
    return all(not section["error"] for section in counted) and not any(
        queue["count"] for section in counted for queue in section["queues"]
    )


def flat_figures(results):
    """Every figure of a page, parts and tables included, as {label, count, url}; what a test
    compares with the lists they open."""
    found = []
    for section in results:
        for queue in section["queues"]:
            found.append({"label": queue["label"], "count": queue["count"], "url": queue["url"]})
            for part in queue["parts"]:
                found.append(
                    {
                        "label": f"{queue['label']}: {part['label']}",
                        "count": part["count"],
                        "url": part["url"],
                    }
                )
    return found
