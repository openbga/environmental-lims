"""`seed_demo --full`: a synthetic working week made through the domain services, once."""

from collections import Counter
from datetime import timedelta
from decimal import Decimal

import pytest
from django.apps import apps
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from accounts.models import User
from analytical import charts, worksheets
from analytical.models import (
    Batch,
    MDLCalculation,
    MDLObservation,
    QCCorrectiveAction,
    Result,
    ResultRevision,
)
from analytical.qc import BatchQC
from catalog.models import TestDefinition
from commercial.models import IssuedInvoice, Quote, Submission
from core.models import AuditEvent, Lab, UserPreference
from laboratory.models import Material, Nonconformance
from receipt.models import Client, RequestedTest, Sample
from reporting.models import Report, ReportVersion

pytestmark = pytest.mark.django_db


@pytest.fixture
def password(monkeypatch):
    monkeypatch.setenv("DEMO_PASSWORD", "synthetic-test-password-only")


def row_counts():
    return {
        model._meta.label: model.objects.count()
        for model in apps.get_models()
        if not model._meta.proxy and model._meta.managed
    }


def passwords():
    return dict(User.objects.values_list("username", "password"))


def lead_water():
    return TestDefinition.objects.get(
        method__code="DEMO-METALS-AQ",
        method__version="demo-1",
        matrix="water",
        analyte__name="Lead",
    )


def test_the_demo_administrator_sees_the_laboratory_and_four_months_of_performance(
    password, client
):
    """The demonstration administrator's Laboratory page has something in every section and
    every figure equals its list; Laboratory performance shows each figure in at least three
    months (a late order, one with no target, one moved after delivery, one released exactly at
    its target, a returned result, a holding-time exceedance, a batch needing reanalysis, a receipt
    exception and an amendment) within the 40-query ceiling, and seeding again adds nothing."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from core import performance
    from core.months import Month
    from receipt.models import Order

    call_command("seed_demo", full=True, verbosity=0)
    orders = Order.objects.filter(coc_reference__startswith="SYN-PERF-").count()
    assert orders >= 24
    call_command("seed_demo", full=True, verbosity=0)  # idempotent
    assert Order.objects.filter(coc_reference__startswith="SYN-PERF-").count() == orders

    admin = User.objects.get(username="demo_admin")
    client.force_login(admin)
    # The first visit after signing in also saves the dashboard page and the What's new marker
    # and updates the session: it must fit the 30-query ceiling too, not only repeat visits.
    with CaptureQueriesContext(connection) as first:
        response = client.get("/dashboard/laboratory/")
    first_reads = [q for q in first if not q["sql"].startswith(("SAVEPOINT", "RELEASE"))]
    assert response.status_code == 200
    assert len(first_reads) <= 30, len(first_reads)
    assert UserPreference.objects.filter(user=admin).count() == 2  # it did initialize both
    for section in response.context["sections"]:
        assert not section["error"], section["key"]
        if section["key"] in ("assigned",):
            continue
        assert section["total"] or section["key"] == "performance", section["key"]
    for figure in response.context["figures"]:
        listing = client.get(figure["url"])
        counted = (
            listing.context["page_obj"].paginator.count
            if "page_obj" in listing.context
            else len(listing.context["certificates"])
        )
        assert counted == figure["count"], figure["label"]

    report = performance.compute(Month.current().previous)
    months = [month for month in report.months if report.on_time[month.key].extra["delivered"]]
    assert len(months) >= 3
    for figure, cells in (
        ("holding", report.holding),
        ("rework", report.rework),
        ("returned", report.returned),
        ("receipt", report.receipt),
        ("amendments", report.amendments),
    ):
        assert sum(cell.numerator for cell in cells.values()) >= 1, figure
    assert sum(cell.extra["late"] for cell in report.on_time.values()) >= 3
    assert sum(cell.extra["no_target"] for cell in report.on_time.values()) >= 3

    url = "/dashboard/performance/"
    populated = client.get(url)  # the last complete month, with its 12-month trend
    assert populated.status_code == 200
    for row in populated.context["summary"]:  # every number opens its list, same timeout
        for key in ("current", "previous"):
            for link in ("numerator_url", "denominator_url"):
                assert client.get(row[key][link]).status_code == 200, (row["title"], link)
    for row in populated.context["trend"]:
        for cell in row["cells"].values():
            assert client.get(cell["numerator_url"]).status_code == 200
    client.get(url)
    with CaptureQueriesContext(connection) as captured:
        page = client.get(url)
    reads = [q for q in captured if not q["sql"].startswith(("SAVEPOINT", "RELEASE"))]
    assert page.status_code == 200 and len(reads) <= 40, len(reads)
    for page_url in ("/dashboard/laboratory/", url):
        with CaptureQueriesContext(connection) as captured:
            client.get(page_url)
        reads = [q for q in captured if not q["sql"].startswith(("SAVEPOINT", "RELEASE"))]
        assert len(reads) <= (40 if page_url == url else 30), (page_url, len(reads))


def test_full_seed_builds_a_working_week_once(password, monkeypatch, client):
    monkeypatch.setenv("DEMO_ADMIN_PASSWORD", "synthetic-admin-password-only")
    call_command("seed_demo", full=True, announce_accounts=True, verbosity=0)
    _check_receipt_copy_and_client_isolation(client)

    # Three clients (the third is on account hold, for the Release page), a few dozen samples
    # over three matrices, with hold and reject at receipt.
    assert set(Client.objects.values_list("name", flat=True)) == {
        "Example Utilities",
        "Example County Sewer District",
        "Example Metals Works",
    }
    assert Sample.objects.count() >= 40
    assert set(Sample.objects.values_list("matrix", flat=True)) == {"water", "wastewater", "soil"}
    dispositions = Counter(Sample.objects.values_list("disposition", flat=True))
    assert dispositions["hold"] >= 1 and dispositions["reject"] >= 1
    assert not Sample.objects.exclude(client_sample_id__regex=r"^[A-Z0-9-]+$").exists()

    # Every stage of the work is present: just received, in analysis, under review, done.
    assert RequestedTest.objects.filter(result__isnull=True).count() >= 5
    statuses = Counter(Result.objects.values_list("status", flat=True))
    for status in ("awaiting", "draft", "returned", "submitted"):
        assert statuses[status] >= 1, status
    assert statuses["approved"] >= 30
    assert all(
        r.reviewed_by_id not in (r.entered_by_id, r.submitted_by_id)
        for r in ResultRevision.objects.filter(status="approved")
    )

    # A batch awaiting review with passing QC, and one with a QC failure and no disposition.
    review = list(Batch.objects.filter(results__status="submitted").distinct())
    blocked = [b for b in review if any(i.blocking for i in BatchQC.load(b).all_issues())]
    assert blocked and len(blocked) < len(review)
    # the only dispositions are the performance history's closed batches (SYN-PERF-)
    assert not QCCorrectiveAction.objects.exclude(
        batch__method__code="DEMO-METALS-AQ", batch__status="closed"
    ).exists()
    assert Batch.objects.filter(kind="preparation").exists()

    # A soil result worked from its extract reading to dry weight with the percent solids of
    # the same sample, which was worked from its weights and reviewed first.
    nitrate = ResultRevision.objects.get(
        result__requested_test__sample__client_sample_id="DB-N01",
        definition__method__code="DEMO-NITRATE-SOIL",
    )
    solids = ResultRevision.objects.get(
        result__requested_test__sample__client_sample_id="DB-N01",
        definition__method__code="DEMO-SOLIDS-SOIL",
    )
    assert (solids.supplied_text, solids.unit, solids.status) == ("81.6", "%", "approved")
    assert (nitrate.supplied_text, nitrate.result_basis) == ("22.4", "dry")
    assert nitrate.reporting_limit_applied == Decimal("0.609")
    assert nitrate.percent_solids == solids.value
    assert solids.batch.number in nitrate.solids_reference
    assert worksheets.reproduce(nitrate.worksheet).matches

    for code, expected in (
        ("DEMO-ALKALINITY-AQ", "125.0"),
        ("DEMO-LOW-ALK-AQ", "5.5"),
        ("DEMO-HARDNESS-AQ", "340.0"),
    ):
        titration = ResultRevision.objects.get(definition__method__code=code)
        assert (titration.supplied_text, titration.unit, titration.status) == (
            expected,
            "mg/L as CaCO3",
            "approved",
        )
        assert titration.worksheet.readings.get(key="normality").supplied_text == "0.0200"
        assert worksheets.reproduce(titration.worksheet).matches
        assert (
            Result.objects.filter(
                requested_test__definition__method__code=code, status="awaiting"
            ).count()
            == 1
        )

    bod = ResultRevision.objects.get(
        result__requested_test__sample__client_sample_id="BOD-01",
        definition__method__code="DEMO-BOD-AQ",
    )
    assert (bod.supplied_text, bod.unit, bod.status) == ("30.0", "mg/L", "draft")
    bottles = bod.worksheet.bottle_data
    assert len(bottles) == 3
    assert bottles[0]["initial_do"] == "8.00"
    assert bottles[0]["seed_correction"] == "0.50"
    assert bottles[2]["selected"] is False
    assert "full depletion" in bottles[2]["reason"]
    assert worksheets.reproduce(bod.worksheet).matches
    assert (
        Result.objects.get(requested_test__sample__client_sample_id="BOD-02").status == "awaiting"
    )

    # Control chart history with exactly one point outside the configured LCS limits.
    series = charts.build_series(lead_water(), "lcs", "recovery")
    assert series.counts["points"] >= 20
    assert series.counts["outside_configured"] == 1

    # An MDL study with its spikes and imported routine blanks, calculated, awaiting review.
    lead_study = {"study__definition__analyte__name": "Lead"}
    assert MDLObservation.objects.filter(kind="spike", **lead_study).count() == 7
    assert MDLObservation.objects.filter(kind="blank", **lead_study).count() >= 7
    calculation = MDLCalculation.objects.get(**lead_study)
    assert calculation.status == "calculated" and not calculation.decision
    # The copper study, adopted fourteen months ago, is the one past its thirteen months.
    old = MDLCalculation.objects.get(study__definition__analyte__name="Copper")
    assert old.decision == "adopted" and old.calculated_at < timezone.now() - timedelta(days=396)

    # Reports: drafts, a released first version and an amendment, visible to the portal client.
    # (the performance history's reports are titled "Synthetic YYYYMM ..." and have their own)
    working_week = Report.objects.exclude(title__regex=r"^Synthetic [0-9]{6} ")
    versions = Counter(working_week.values_list("latest_version", flat=True))
    assert versions[0] >= 1 and versions[1] >= 1 and versions[2] == 1
    amendment = ReportVersion.objects.get(number=2, report__in=working_week)
    assert amendment.amends.number == 1 and amendment.amendment_reason.startswith("Synthetic")
    assert bytes(amendment.file.pdf).startswith(b"%PDF")
    assert all(s["include_qc_summary"] for s in amendment.file.snapshot["content"]["samples"])
    approver = User.objects.get(username="demo_approver")
    assert set(ReportVersion.objects.values_list("released_by", flat=True)) == {approver.pk}
    client = User.objects.get(username="demo_client").client
    # Three of the working week, plus the three deliveries of seed_delivery_attention.
    assert ReportVersion.objects.filter(report__project__client=client).count() == 6

    # The commercial and laboratory demo records come along.
    assert Quote.objects.count() == 3
    invoice = IssuedInvoice.objects.get(draft__order__project__client=client)
    assert invoice.snapshot["due_date"]
    assert bytes(invoice.pdf).startswith(b"%PDF-")
    # The commercial seed's three, the partly received shipment and the second client's draft.
    assert Submission.objects.exclude(coc_reference__startswith="SYN-ROLE-").count() == 5
    assert Material.objects.filter(name__startswith="Demo ").exists()
    assert Nonconformance.objects.exists()

    # Everything went through the services: attributed audit events, all synthetic accounts.
    actions = set(AuditEvent.objects.values_list("action", flat=True))
    assert {"sample.received", "result.approved", "report.released", "report.amended"} <= actions
    assert not User.objects.exclude(email__endswith="@example.invalid").exists()
    from receipt.kit_models import Kit, KitTemplate

    assert KitTemplate.objects.count() == 1 and Kit.objects.count() == 1

    # A second run, even with another password, adds and changes nothing.
    before, hashes = row_counts(), passwords()
    monkeypatch.setenv("DEMO_PASSWORD", "another-synthetic-password")
    call_command("seed_demo", full=True, verbosity=0)
    assert row_counts() == before
    assert passwords() == hashes


def test_full_seed_refuses_a_non_demo_laboratory(password):
    Lab.objects.create(pk=1, name="Riverside Water Laboratory")
    before = row_counts()
    with pytest.raises(CommandError, match="non-demo laboratory"):
        call_command("seed_demo", full=True, verbosity=0)
    assert row_counts() == before


def test_full_seed_without_release_authority_saves_nothing(password):
    call_command("seed_demo", verbosity=0)
    User.objects.get(username="demo_approver").user_permissions.clear()
    before = row_counts()
    with pytest.raises(CommandError, match="release permission"):
        call_command("seed_demo", full=True, verbosity=0)
    assert row_counts() == before
    assert not User.objects.get(username="demo_approver").user_permissions.exists()


def test_default_seed_stays_minimal(password):
    call_command("seed_demo", verbosity=0)
    assert Client.objects.count() == 1
    assert Sample.objects.count() == 1
    assert not Batch.objects.exists()
    assert not Report.objects.exists()
    assert not Quote.objects.exists()


def test_the_demo_analysts_bench_has_work_in_the_holding_time_qc_and_delivery_queues(
    password, client
):
    """The Bench figures that need attention are demonstrated, once, with no corrective actions."""
    from analytical.models import QCMeasurement
    from core import dashboards
    from receipt.models import Order

    call_command("seed_demo", full=True, verbosity=0)
    bench_orders = Order.objects.filter(coc_reference__startswith="SYN-BENCH-").count()
    assert bench_orders == 6
    call_command("seed_demo", full=True, verbosity=0)  # idempotent: nothing more
    assert Order.objects.filter(coc_reference__startswith="SYN-BENCH-").count() == bench_orders

    analyst = User.objects.get(username="demo_analyst")
    client.force_login(analyst)
    response = client.get("/dashboard/bench/")
    assert response.status_code == 200
    assert [s["error"] for s in response.context["sections"]] == [""] * len(
        response.context["sections"]
    )
    count = {figure["label"]: figure["count"] for figure in response.context["figures"]}
    assert count["Holding time at risk or expired"] >= 3
    assert count["Holding time at risk or expired: expired"] >= 1
    holding = next(s for s in response.context["sections"] if s["key"] == "holding")
    rows = holding["table"]["rows"]
    assert 1 <= len(rows) <= 5 and {row["state"] for row in rows} == {"Expired", "At risk"}
    assert count["Open analytical batches with a QC failure"] >= 1
    assert count["Open preparation batches with a QC failure"] >= 1
    assert count["Tests not yet in a batch: overdue"] >= 1
    assert count["Tests not yet in a batch: due today"] >= 1
    assert count["Tests not yet in a batch: with no delivery target"] >= 1
    # the only dispositions are the performance history's closed batches (SYN-PERF-)
    assert not QCCorrectiveAction.objects.exclude(
        batch__method__code="DEMO-METALS-AQ", batch__status="closed"
    ).exists()
    assert QCMeasurement.objects.filter(qc_sample__batch__kind="preparation").exists()
    # Every figure still opens a list with the same count.
    for figure in response.context["figures"]:
        listing = client.get(figure["url"])
        assert listing.context["page_obj"].paginator.count == figure["count"], figure["label"]
    assert dashboards.pages_for(dashboards.Context(analyst))[0].key == "bench"


def test_role_pages_show_work_in_every_section_within_the_query_ceiling(password, client):
    """Each demo account lands on a page with something in every section, once, and every page
    of every real demo role account stays within the 30-query ceiling (savepoint statements,
    which read nothing, are not counted)."""
    from commercial.models import Submission
    from core import dashboards
    from receipt.models import Order

    call_command("seed_demo", full=True, verbosity=0)
    orders = Order.objects.filter(coc_reference__startswith="SYN-ROLE-").count()
    assert orders >= 8
    shipments = Submission.objects.filter(coc_reference__startswith="SYN-ROLE-SHIP-").count()
    assert shipments == 3
    call_command("seed_demo", full=True, verbosity=0)  # idempotent: nothing more
    assert Order.objects.filter(coc_reference__startswith="SYN-ROLE-").count() == orders
    assert (
        Submission.objects.filter(coc_reference__startswith="SYN-ROLE-SHIP-").count() == shipments
    )

    for username, page in (
        ("demo_custodian", "receipt"),
        ("demo_reviewer", "review"),
        ("demo_approver", "release"),
    ):
        user = User.objects.get(username=username)
        client.force_login(user)
        response = client.get(f"/dashboard/{page}/")
        assert response.status_code == 200, page
        sections = response.context["sections"]
        assert all(not section["error"] for section in sections), page
        for section in sections:
            if section["key"] in ("assigned", "recent"):
                continue
            queues = section["queues"]
            assert any(queue["count"] for queue in queues), (page, section["key"])
        for figure in response.context["figures"]:
            listing = client.get(figure["url"])
            assert listing.context["page_obj"].paginator.count == figure["count"], (
                page,
                figure["label"],
            )
        assert dashboards.pages_for(dashboards.Context(user))[0].key == page
    # The undated and the account-hold cases are said in words.
    client.force_login(User.objects.get(username="demo_custodian"))
    receipt_page = client.get("/dashboard/receipt/")
    shipments_note = next(
        q["note"]
        for q in receipt_page.context["sections"][0]["queues"]
        if q["label"] == "Expected shipments"
    )
    assert "no expected arrival" in shipments_note
    client.force_login(User.objects.get(username="demo_approver"))
    ready = next(
        q
        for s in client.get("/dashboard/release/").context["sections"]
        for q in s["queues"]
        if q["label"] == "Draft reports ready to release"
    )
    assert "account hold notice" in ready["note"]

    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    for username in (
        "demo_analyst",
        "demo_custodian",
        "demo_reviewer",
        "demo_approver",
        "demo_project_manager",
        "demo_admin",
    ):
        user = User.objects.get(username=username)
        client.force_login(user)
        pages = dashboards.pages_for(dashboards.Context(user))
        assert pages and pages[0].key != "you", username
        for page in pages:
            client.get(page.url)  # warm content-type and permission caches
            with CaptureQueriesContext(connection) as captured:
                response = client.get(page.url)
            assert response.status_code == 200, (username, page.key)
            reads = [
                q["sql"] for q in captured if not q["sql"].startswith(("SAVEPOINT", "RELEASE"))
            ]
            assert len(reads) <= 30, (username, page.key, len(reads))


def test_projects_and_portal_pages_show_work_in_every_section_within_the_query_ceiling(
    password, client, monkeypatch
):
    """The demonstration project manager's Clients and projects page (My projects and All
    projects) and the demonstration client's portal home show something in every section, each
    figure equals its list, and each page stays within the 30-query ceiling (savepoint statements,
    which read nothing, are not counted)."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from django.urls import reverse

    from core.models import Announcement
    from receipt.models import Order

    # Upgrade an announced minimal demo without asking to publish a new announcement.
    monkeypatch.setenv("DEMO_ADMIN_PASSWORD", "synthetic-admin-password-only")
    call_command("seed_demo", announce_accounts=True, verbosity=0)
    notice = Announcement.objects.get(title="Demo accounts")
    assert not User.objects.filter(username="demo_sewer_client").exists()
    call_command("seed_demo", full=True, verbosity=0)
    assert User.objects.get(username="demo_sewer_client").credentials_locked
    assert User.objects.get(username="demo_sampler").credentials_locked
    assert User.objects.get(username="demo_client").credentials_locked
    assert not User.objects.get(username="demo_admin").credentials_locked
    assert Announcement.objects.get(title="Demo accounts").body == notice.body
    delivery_orders = Order.objects.filter(coc_reference__startswith="SYN-DELIVERY-").count()
    assert delivery_orders == 6
    call_command("seed_demo", full=True, verbosity=0)  # idempotent: nothing more
    assert (
        Order.objects.filter(coc_reference__startswith="SYN-DELIVERY-").count() == delivery_orders
    )

    def check(url, expect_error_free=True):
        client.get(url)  # warm content-type and permission caches
        with CaptureQueriesContext(connection) as captured:
            response = client.get(url)
        assert response.status_code == 200, url
        sections = response.context["sections"]
        assert all(not section["error"] for section in sections), url
        for section in sections:
            if section["key"] in ("assigned", "recent") or not section["queues"]:
                continue  # a table-only section (history) is checked by its rows
            assert any(q["count"] for q in section["queues"]), (url, section["key"])
        for figure in response.context["figures"]:
            listing = client.get(figure["url"])
            assert listing.context["page_obj"].paginator.count == figure["count"], (
                url,
                figure["label"],
            )
        reads = [q["sql"] for q in captured if not q["sql"].startswith(("SAVEPOINT", "RELEASE"))]
        assert len(reads) <= 30, (url, len(reads))
        return response

    client.force_login(User.objects.get(username="demo_project_manager"))
    for scope in ("mine", "all"):
        response = check(f"/dashboard/projects/?scope={scope}")
        section = next(s for s in response.context["sections"] if s["key"] == "performance")
        rows = {row["title"]: row for row in section["table"]["rows"]}
        # Delivered by the target, after it and with none, now and in the 30 days before.
        assert rows["On-time delivery"]["current"]["numerator"] > 0
        assert rows["Delivered late"]["current"]["numerator"] > 0
        assert rows["Delivered with no delivery target"]["current"]["numerator"] > 0
        assert rows["On-time delivery"]["previous"]["numerator"] > 0
        assert rows["Delivered late"]["previous"]["numerator"] > 0

    client.force_login(User.objects.get(username="demo_client"))
    response = check(reverse("portal:home"))
    figures = {f["label"]: f["count"] for f in response.context["figures"]}
    assert figures["Samples on hold"] == 1 and figures["Samples rejected at receipt"] == 1
    assert figures["Samples in progress: past their delivery date"] > 0


def open_every_link(client, url):
    """Open a dashboard page, then every figure's list and every part's list; (figures, parts)."""
    response = client.get(url)
    assert response.status_code == 200, url
    assert all(not section["error"] for section in response.context["sections"]), url
    figures = parts = 0
    for section in response.context["sections"]:
        for queue in section["queues"]:
            assert client.get(queue["url"]).status_code == 200, (url, queue["label"])
            figures += 1
            for part in queue["parts"]:
                assert client.get(part["url"]).status_code == 200, (url, part["label"])
                parts += 1
    return figures, parts


def test_seeded_demo_has_planner_statistics_and_its_role_pages_answer_within_a_timeout(
    password, client
):
    """`seed_demo` leaves statistics for the planner (a database just reset or filled has none, or
    those of its empty tables, and plans for a handful of rows). Every figure of Receipt, Review,
    Release, Clients and projects, Laboratory and the client portal home, each of its parts and
    the list each opens, and Laboratory performance with every link in its summary and trend
    tables, must then answer within seconds (20 s leaves room on a busy machine). A query count
    is not a bound on time."""
    from django.db import connection
    from django.urls import reverse

    call_command("seed_demo", full=True, verbosity=0)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT reltuples FROM pg_class WHERE relname = %s", [RequestedTest._meta.db_table]
        )
        assert cursor.fetchone()[0] > 0
        cursor.execute("SET LOCAL statement_timeout = '20s'")
    opened = {}
    for username, urls in (
        ("demo_custodian", ["/dashboard/receipt/"]),
        ("demo_reviewer", ["/dashboard/review/"]),
        ("demo_approver", ["/dashboard/release/"]),
        (
            "demo_project_manager",
            ["/dashboard/projects/?scope=mine", "/dashboard/projects/?scope=all"],
        ),
        ("demo_admin", ["/dashboard/laboratory/"]),
        ("demo_client", [reverse("portal:home")]),
    ):
        client.force_login(User.objects.get(username=username))
        for url in urls:
            opened[url] = open_every_link(client, url)
    assert all(figures > 3 and parts > 0 for figures, parts in opened.values()), opened
    assert sum(figures for figures, _ in opened.values()) > 30, opened
    # Laboratory performance: the last complete month with its trend, and every number's list.
    client.force_login(User.objects.get(username="demo_admin"))
    report = client.get("/dashboard/performance/")
    assert report.status_code == 200 and "summary" in report.context
    links = 0
    for row in report.context["summary"]:
        for key in ("current", "previous"):
            for link in ("numerator_url", "denominator_url"):
                assert client.get(row[key][link]).status_code == 200, (row["title"], link)
                links += 1
    for row in report.context["trend"]:
        for cell in row["cells"].values():
            assert client.get(cell["numerator_url"]).status_code == 200
            links += 1
    assert links > 50, links


def _check_receipt_copy_and_client_isolation(client):
    """#234: demo_client has an accepted portal submission with one sample received (a bottle
    broken in transit, a discrepancy and a disposition note, an observation corrected later) and
    one still expected, made through the services; and the published second client account,
    demo_sewer_client, and demo_client are refused each other's records without detail."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from django.urls import reverse

    from core.management.commands import _demo_full as demo
    from core.models import Announcement

    first = User.objects.get(username="demo_client")
    shipment = Submission.objects.get(token=demo.RECEIPT_COPY_TOKEN)
    assert (shipment.status, shipment.client_id) == ("accepted", first.client_id)
    sample = shipment.samples.get(client_sample_id=demo.RECEIPT_COPY_RECEIVED).sample
    assert shipment.samples.get(client_sample_id=demo.RECEIPT_COPY_EXPECTED).sample is None
    assert sample.discrepancy == demo.RECEIPT_COPY_DISCREPANCY
    assert sample.disposition_note == demo.RECEIPT_COPY_DISPOSITION_NOTE
    assert (sample.disposition, sample.coolant) == ("qualify", "wet_ice")
    conditions = sample.containers.order_by("pk").values_list("condition", flat=True)
    assert list(conditions) == ["Intact", "Broken in transit"]

    # Made through the services, in order, so the histories read as they do in use.
    def actions(obj):
        events = AuditEvent.objects.filter(
            object_type=obj._meta.label_lower, object_id=str(obj.pk)
        ).order_by("occurred_at", "id")
        return [(event.actor.username, event.action) for event in events]

    client_side = [("demo_client", "submission.sample_saved")] * 2
    assert actions(shipment) == [
        ("demo_client", "submission.created"),
        *client_side,
        ("demo_client", "submission.submitted"),
        ("demo_custodian", "submission.accepted"),
        ("demo_custodian", "submission.sample_received"),
    ]
    assert actions(sample) == [
        ("demo_custodian", "sample.received"),
        ("demo_custodian", "sample.observations_corrected"),
    ]
    assert sample.custody_events.get().kind == "receipt"

    # demo_client's copy: the received sample with its containers, condition and disposition,
    # the expected one apart, the correction marked; nothing staff wrote is in the page source.
    copy_url = reverse("client_commercial:submission-receipt-copy", args=[shipment.pk])
    client.force_login(first)
    detail = client.get(reverse("client_commercial:submission-detail", args=[shipment.pk]))
    assert f'href="{copy_url}"' in detail.content.decode()
    client.get(copy_url)  # warm content-type and permission caches
    with CaptureQueriesContext(connection) as captured:
        response = client.get(copy_url)
    reads = [q for q in captured if not q["sql"].startswith(("SAVEPOINT", "RELEASE"))]
    assert response.status_code == 200 and len(reads) <= 30, len(reads)
    html = response.content.decode()
    for shown in (
        demo.RECEIPT_COPY_RECEIVED,
        sample.lab_id,
        f"{sample.lab_id}-02",
        "Broken in transit",
        "Qualify",
        "1 of 2 samples received",
        'id="expected-heading"',
        demo.RECEIPT_COPY_EXPECTED,
        'id="corrections-heading"',
        '<del class="vr-prior">Ice packs</del>',
        "Wet ice",
        "data-vr-print",
    ):
        assert shown in html, shown
    for hidden in (
        demo.RECEIPT_COPY_DISCREPANCY,
        demo.RECEIPT_COPY_DISPOSITION_NOTE,
        demo.RECEIPT_COPY_CORRECTION,
        "cracked",
        "demo_custodian",
    ):
        assert hidden not in html, hidden

    # The second client's account: published with the others, locked, its own client.
    second = User.objects.get(username=demo.SEWER_ACCOUNT)
    assert second.client.name == demo.SEWER and second.client_id != first.client_id
    assert second.check_password("synthetic-test-password-only") and second.credentials_locked
    body = Announcement.objects.get(title="Demo accounts").body
    assert f"{demo.SEWER_ACCOUNT}: the client portal of a second client" in body
    partner = User.objects.get(username="demo_sampler")
    assert partner.client_id == first.client_id and partner.pk != first.pk
    assert partner.check_password("synthetic-test-password-only") and partner.credentials_locked
    assert "demo_sampler: a second sampler for the same client as demo_client" in body
    assert demo.seed_second_sampler("another-synthetic-password").password == partner.password
    client.force_login(partner)
    assert client.get(copy_url).status_code == 200
    draft = Submission.objects.get(token=demo.SEWER_DRAFT_TOKEN)
    assert (draft.status, draft.client_id, draft.created_by_id) == (
        "draft",
        second.client_id,
        second.pk,
    )

    # Each client is refused the other's records like a missing one, and sees only its own.
    client.force_login(second)
    refused = client.get(copy_url)
    assert refused.status_code == 404
    for hidden in (demo.RECEIPT_COPY_RECEIVED, sample.lab_id, shipment.number, "Broken in transit"):
        assert hidden not in refused.content.decode(), hidden
    detail_url = reverse("client_commercial:submission-detail", args=[shipment.pk])
    assert client.get(detail_url).status_code == 404
    own = client.get(reverse("client_commercial:submission-list")).content.decode()
    assert draft.number in own and shipment.number not in own
    with CaptureQueriesContext(connection) as captured:
        home = client.get(reverse("portal:home"))
    reads = [q for q in captured if not q["sql"].startswith(("SAVEPOINT", "RELEASE"))]
    assert home.status_code == 200 and len(reads) <= 30, len(reads)
    samples = reverse("portal:sample-list")
    assert client.get(samples, {"q": "P2-INF-101"}).context["page_obj"].paginator.count == 1
    assert not client.get(samples, {"q": sample.lab_id}).context["page_obj"].paginator.count

    client.force_login(first)
    for name in ("submission-detail", "submission-receipt-copy"):
        url = reverse(f"client_commercial:{name}", args=[draft.pk])
        assert client.get(url).status_code == 404, name
    own = client.get(reverse("client_commercial:submission-list")).content.decode()
    assert shipment.number in own and draft.number not in own
    assert not client.get(samples, {"q": "P2-INF-101"}).context["page_obj"].paginator.count
    assert client.get(samples, {"q": sample.lab_id}).context["page_obj"].paginator.count == 1
