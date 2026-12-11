"""`seed_demo --full`: a synthetic working week made through the domain services, once."""

from collections import Counter
from decimal import Decimal

import pytest
from django.apps import apps
from django.core.management import call_command
from django.core.management.base import CommandError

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
from commercial.models import Quote, Submission
from core.models import AuditEvent, Lab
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


def test_full_seed_builds_a_working_week_once(password, monkeypatch):
    call_command("seed_demo", full=True, verbosity=0)

    # Two clients, a few dozen samples over three matrices, with hold and reject at receipt.
    assert set(Client.objects.values_list("name", flat=True)) == {
        "Example Utilities",
        "Example County Sewer District",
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
    assert not QCCorrectiveAction.objects.exists()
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
    assert MDLObservation.objects.filter(kind="spike").count() == 7
    assert MDLObservation.objects.filter(kind="blank").count() >= 7
    calculation = MDLCalculation.objects.get()
    assert calculation.status == "calculated" and not calculation.decision

    # Reports: drafts, a released first version and an amendment, visible to the portal client.
    versions = Counter(Report.objects.values_list("latest_version", flat=True))
    assert versions[0] >= 1 and versions[1] >= 1 and versions[2] == 1
    amendment = ReportVersion.objects.get(number=2)
    assert amendment.amends.number == 1 and amendment.amendment_reason.startswith("Synthetic")
    assert bytes(amendment.file.pdf).startswith(b"%PDF")
    assert all(s["include_qc_summary"] for s in amendment.file.snapshot["content"]["samples"])
    approver = User.objects.get(username="demo_approver")
    assert set(ReportVersion.objects.values_list("released_by", flat=True)) == {approver.pk}
    client = User.objects.get(username="demo_client").client
    assert ReportVersion.objects.filter(report__project__client=client).count() == 3

    # The commercial and laboratory demo records come along.
    assert Quote.objects.count() == 3 and Submission.objects.count() == 3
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
    assert not QCCorrectiveAction.objects.exists()
    assert QCMeasurement.objects.filter(qc_sample__batch__kind="preparation").exists()
    # Every figure still opens a list with the same count.
    for figure in response.context["figures"]:
        listing = client.get(figure["url"])
        assert listing.context["page_obj"].paginator.count == figure["count"], figure["label"]
    assert dashboards.pages_for(dashboards.Context(analyst))[0].key == "bench"
