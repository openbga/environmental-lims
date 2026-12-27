from datetime import datetime, time, timedelta
from decimal import Decimal

import pytest
from django.contrib.auth.models import Permission
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from analytical import services as svc
from analytical.models import Batch, HoldingTimeRule, QCLimit, ResultRevision
from commercial.models import Quote, Submission
from core import dashboard_figures, dashboards
from core.months import last_complete
from receipt.models import Order, Sample
from receipt.scheduling import STAGES
from receipt.services import receive_sample

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def plain_static_storage(settings):
    """Render real templates without a collectstatic manifest."""
    settings.STORAGES = {
        **settings.STORAGES,
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


def queues(response):
    return [q for section in response.context["sections"] for q in section["queues"]]


def release_permission():
    return Permission.objects.get(codename="authorize_release", content_type__app_label="accounts")


def labels(response):
    return [item["label"] for item in queues(response)]


def queue(response, label):
    return next(item for item in queues(response) if item["label"] == label)


def page_url(key):
    return reverse("dashboard-page", args=[key])


def all_labels(client, user):
    """Every figure label on every page the account holds."""
    client.force_login(user)
    found = set()
    for page in dashboards.pages_for(dashboards.Context(user)):
        found |= set(labels(client.get(page.url)))
    return found


@pytest.fixture
def work(staff, receipt_data):
    """One held sample, one past-target and expired-clock sample, a submission and a draft quote."""
    custodian = staff("dash-custodian", "custodian")
    held = receive_sample(
        actor=custodian,
        **{
            **receipt_data,
            "client_sample_id": "HELD-1",
            "disposition": "hold",
            "disposition_note": "Awaiting client instruction",
            "discrepancy": "Label differs from COC",
        },
    )
    late = receive_sample(actor=custodian, **{**receipt_data, "client_sample_id": "LATE-1"})
    Order.objects.filter(pk=late.order_id).update(due_at=timezone.now() - timedelta(days=1))
    test = late.requested_tests.get().definition
    HoldingTimeRule.objects.create(
        method=test.method,
        matrix="water",
        name="Synthetic limit",
        start_event="collection",
        end_event="analysis",
        duration=timedelta(minutes=30),
        warning_window=timedelta(minutes=10),
    )
    project = receipt_data["project"]
    snapshot_of(
        Submission.objects.create(
            client=project.client,
            project=project,
            status=Submission.Status.SUBMITTED,
            coc_reference="SUB-COC",
            created_by=custodian,
            submitted_at=timezone.now() - timedelta(hours=3),
        ),
        custodian,
    )
    Quote.objects.create(
        client=project.client, project=project, title="Synthetic quote", created_by=custodian
    )
    return {"held": held, "late": late}


def snapshot_of(submission, actor):
    """The frozen version a submitted submission awaits review for."""
    from commercial.models import SubmissionSnapshot

    return SubmissionSnapshot.objects.create(
        submission=submission,
        number=1,
        submitted_at=submission.submitted_at or timezone.now(),
        submitted_by=actor,
        data={},
    )


OLD_QUEUES = {
    "custodian": {
        "Samples on hold at receipt",
        "Client submissions to accept",
        "Tests past their delivery target",
        "Holding time at risk or expired",
    },
    "analyst": {
        "Tests not yet in a batch",
        "In a batch, awaiting entry",
        "Results returned for correction",
        "Holding time at risk or expired",
        "Equipment calibration or maintenance overdue",
        "Standards and reagents expired but still on hand",
    },
    "reviewer": {
        "Batches awaiting technical review",
        "External source results awaiting review",
        "Equipment calibration or maintenance overdue",
        "Standards and reagents expired but still on hand",
    },
    "project_manager": {
        "Samples on hold at receipt",
        "Client submissions to accept",
        "Tests past their delivery target",
        "Holding time at risk or expired",
        "Draft quotes",
        "Draft reports",
        "Issued reports with changed results",
    },
}
ASSIGNED = {
    "Nonconformances assigned to me",
    "My training records expired or expiring within 30 days",
}
HOLDING = {"Holding time at risk or expired", "Holding time at risk or expired: expired"}
EQUIPMENT = {
    "Equipment calibration or maintenance overdue",
    "Standards and reagents expired but still on hand",
}
REPORTS = {"Draft reports", "Issued reports with changed results"}
INTAKE = {"Samples on hold at receipt", "Client submissions to accept"}
# The Laboratory page: one station per delivery-schedule stage (each with its overdue part), the
# delivery-target and holding figures, the quality records, certificates and last month's delivery.
STAGE_LABELS = [label for key, label in STAGES if key not in ("open", "all", "reported")]
LAB_RECORDS = {
    "Nonconformances overdue",
    "Equipment calibration or maintenance overdue",
    "Storage units with a reading out of range",
    "MDL studies past 13 months",
    "Staff training records expired or expiring within 30 days",
    "Laboratory certificates expired or ending within 60 days",
}
LAST_MONTH = f"Orders delivered on time in {last_complete().label}"
LABORATORY = {
    *STAGE_LABELS,
    *(f"{label}: overdue" for label in STAGE_LABELS),
    "Tests past their delivery target",
    "Tests due today",
    *HOLDING,
    "Samples on hold at receipt",
    *LAB_RECORDS,
    LAST_MONTH,
    f"{LAST_MONTH}: delivered late",
    f"{LAST_MONTH}: delivered with no target",
    *ASSIGNED,
}
# Every figure each page shows (an account holding the role), parts and Assigned to you included.
PAGE_FIGURES = {
    "bench": {
        "Tests not yet in a batch",
        "Tests not yet in a batch: overdue",
        "Tests not yet in a batch: due today",
        "Tests not yet in a batch: with no delivery target",
        "In a batch, awaiting entry",
        "Entered, not submitted",
        "Results returned for correction",
        "Open analytical batches with a QC failure",
        "Open preparation batches with a QC failure",
        *HOLDING,
        *EQUIPMENT,
        *ASSIGNED,
    },
    "receipt": {
        "Client submissions to accept",
        "Expected shipments",
        "Expected shipments: late",
        "Samples on hold at receipt",
        "Holding time at risk or expired, not yet in a batch",
        "Holding time at risk or expired, not yet in a batch: expired",
        "Samples past their retention date awaiting disposal",
        *ASSIGNED,
    },
    "review": {
        "Batches awaiting technical review",
        "Batches awaiting technical review: held by QC or holding time",
        "Awaiting review and due today or overdue",
        "Awaiting review and due today or overdue: overdue",
        "Awaiting review and due today or overdue: due today",
        "External source results awaiting review",
        "MDL calculations awaiting review",
        "Equipment awaiting your calibration acceptance",
        "Open analytical batches with a QC failure",
        "Open preparation batches with a QC failure",
        "MDL studies past 13 months",
        "Equipment calibration or maintenance overdue",
        *ASSIGNED,
    },
    "release": {
        "Draft reports ready to release",
        "Draft reports ready to release: overdue",
        "Draft reports ready to release: due today",
        "Draft reports ready to release: with no delivery target",
        "Issued reports with changed results",
        "Approved tests awaiting a report",
        "Approved tests awaiting a report: overdue",
        "Approved tests awaiting a report: due today",
        "Approved tests awaiting a report: with no delivery target",
        "Draft reports with unapproved tests",
        *ASSIGNED,
    },
    "projects": {
        "Client submissions awaiting a decision",
        "Client submissions awaiting a decision: on an inactive project or client",
        "Draft quotes",
        *REPORTS,
        "Reported orders without an invoice",
        "Reported orders without an invoice: cannot be invoiced yet",
        "Tests past their delivery target",
        "Tests due today",
        "Tests due within the next seven days",
        "Orders with no delivery target",
        "Holding time at risk or expired",
        "Holding time at risk or expired: expired",
        *ASSIGNED,
    },
    "laboratory": LABORATORY,
}
BENCH_FIGURES = PAGE_FIGURES["bench"]


# What the single page gave a role and the Receipt, Review and Release pages replaced with their
# specified figures (docs/product.md): the old queue and what stands for it now.
REPLACED = {
    "custodian": {
        "Tests past their delivery target",  # Clients and projects and Laboratory carry it
        "Holding time at risk or expired",  # now limited to tests not yet in a batch
    },
    "reviewer": {"Standards and reagents expired but still on hand"},  # Lab overview link
    "project_manager": {
        "Samples on hold at receipt",  # Receipt and Laboratory carry it; Samples lists them too
        "Client submissions to accept",  # Client submissions awaiting a decision, in scope
    },
}


def test_every_role_keeps_the_queues_it_still_needs_and_the_replaced_ones_are_accounted_for(
    client, staff, work
):
    """No role loses a queue without a replacement: each old queue is on a page of the role or
    is in REPLACED with its stand-in, which is on that page."""
    for role, wanted in OLD_QUEUES.items():
        found = all_labels(client, staff(f"keeps-{role}", role))
        assert (wanted - REPLACED.get(role, set())) | ASSIGNED <= found, role
        for gone in REPLACED.get(role, set()):
            assert gone not in found, (role, gone)
    custodian = all_labels(client, staff("keeps-custodian2", "custodian"))
    assert "Holding time at risk or expired, not yet in a batch" in custodian
    reviewer = all_labels(client, staff("keeps-reviewer2", "reviewer"))
    assert {"MDL studies past 13 months", "External source results awaiting review"} <= reviewer
    approver = staff("keeps-approver", "approver")
    approver.groups.get().permissions.add(
        Permission.objects.get(codename="authorize_release", content_type__app_label="accounts")
    )
    assert {n for n in PAGE_FIGURES["release"] if ": " not in n} <= all_labels(client, approver)
    admin = all_labels(client, staff("keeps-admin", "admin"))
    assert set().union(*OLD_QUEUES.values()) | ASSIGNED <= admin  # the carried-over pages remain


def test_pages_hold_only_the_queues_of_their_role(client, staff, work):
    client.force_login(staff("scope-custodian", "custodian"))
    shown = set(labels(client.get(page_url("receipt"))))
    assert shown == PAGE_FIGURES["receipt"] - {n for n in PAGE_FIGURES["receipt"] if ": " in n}
    assert client.get(page_url("bench")).status_code == 403
    assert client.get(page_url("projects")).status_code == 403
    assert client.get(page_url("review")).status_code == 403
    client.force_login(staff("scope-analyst", "analyst"))
    shown = set(labels(client.get(page_url("bench"))))
    assert not shown & {"Draft quotes", "Draft reports", "Batches awaiting technical review"}
    assert b"Recently received" not in client.get(page_url("bench")).content
    client.force_login(staff("scope-pm", "project_manager"))
    shown = set(labels(client.get(page_url("projects"))))
    assert {"Draft quotes", "Draft reports"} <= shown
    assert not shown & {"Tests not yet in a batch", "Batches awaiting technical review"}
    client.force_login(staff("scope-reviewer", "reviewer"))
    assert client.get(page_url("release")).status_code == 403  # no release authority


def test_receipt_alone_shows_recently_received(client, staff, work):
    client.force_login(staff("recent-both", "custodian"))
    page = client.get(page_url("receipt"))
    assert b"Recently received" in page.content and b"LATE-1" in page.content
    assert {sample.client_sample_id for sample in page.context["sections"][3]["recent"]} == {
        "HELD-1",
        "LATE-1",
    }
    client.force_login(staff("recent-pm", "project_manager"))
    assert b"Recently received" not in client.get(page_url("projects")).content


def test_landing_page_preference_and_links_between_pages(client, staff, work):
    from accounts.models import User
    from core.models import UserPreference
    from receipt.models import Client

    several = staff("several", "reviewer")
    several.groups.add(staff("several-seed", "custodian").groups.get())
    several.groups.add(staff("several-seed2", "analyst").groups.get())
    client.force_login(several)
    first = client.get(reverse("dashboard"))
    # Documented order: Bench, Receipt, Review; nothing chosen yet, so the first opens.
    assert first.context["dashboard"].key == "bench"
    assert [tab["label"] for tab in first.context["page_tabs"]] == ["Bench", "Receipt", "Review"]
    assert [tab["current"] for tab in first.context["page_tabs"]] == [True, False, False]
    assert b'aria-label="Dashboard pages"' in first.content
    assert not UserPreference.objects.filter(
        user=several, key="dashboard.page"
    ).exists()  # opening / chooses nothing
    # Choosing a page keeps it, and / opens it next, with the help for that page.
    assert client.get(page_url("review")).status_code == 200
    assert UserPreference.objects.get(user=several, key="dashboard.page").value == "review"
    landing = client.get(reverse("dashboard"))
    assert landing.context["dashboard"].key == "review"
    assert landing.wsgi_request.resolver_match.kwargs == {"page": "review"}
    client.get(page_url("bench"))
    assert client.get(reverse("dashboard")).context["dashboard"].key == "bench"
    # A saved page the account no longer holds is ignored.
    several.groups.remove(*several.groups.filter(name="analyst"))
    assert client.get(reverse("dashboard")).context["dashboard"].key == "receipt"
    UserPreference.objects.filter(user=several).update(value="nonsense")
    assert client.get(reverse("dashboard")).context["dashboard"].key == "receipt"
    assert client.get(page_url("nonsense")).status_code == 404
    # One page: its name, current. A client user has no staff page.
    client.force_login(staff("single", "reviewer"))
    only = client.get(reverse("dashboard")).context["page_tabs"]
    assert [(tab["label"], tab["current"]) for tab in only] == [("Review", True)]
    user = User.objects.create_user(
        "dash-client",
        "dash-client@example.invalid",
        "test-password-729!",
        client=Client.objects.create(name="Dash Client"),
    )
    client.force_login(user)
    assert client.get(reverse("dashboard")).status_code == 302
    assert client.get(page_url("bench")).status_code == 403


def test_administrators_open_laboratory_first_and_hold_every_operational_page(client, staff, work):
    admin = staff("dash-admin-first", "admin")
    client.force_login(admin)
    response = client.get(reverse("dashboard"))
    assert response.context["dashboard"].key == "laboratory"
    keys = [tab["url"].rstrip("/").rsplit("/", 1)[1] for tab in response.context["page_tabs"]]
    # no release power; the Laboratory performance report sits beside Laboratory
    assert keys == ["bench", "receipt", "review", "projects", "laboratory", "performance"]
    client.get(page_url("receipt"))
    assert client.get(reverse("dashboard")).context["dashboard"].key == "receipt"


def test_a_section_that_cannot_be_calculated_does_not_take_the_page_down(
    client, staff, work, monkeypatch
):
    from django.db import connection

    def broken(ctx):
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 / 0")  # a database error: the transaction needs its savepoint

    monkeypatch.setattr(dashboard_figures, "returned_for_correction", broken)
    client.force_login(staff("dash-broken", "analyst"))
    response = client.get(page_url("bench"))
    assert response.status_code == 200
    by_key = {section["key"]: section for section in response.context["sections"]}
    assert by_key["work"]["error"] == dashboards.COULD_NOT_CALCULATE
    assert by_key["work"]["queues"] == []
    assert b"This section could not be calculated." in response.content
    assert by_key["holding"]["error"] == "" and by_key["holding"]["queues"]
    assert by_key["assigned"]["queues"]  # later sections still ran on the same connection


def _section(key, tier="work", table=False):
    def build(ctx):
        return {"queues": [], "table": {"rows": []} if table else None}

    return dashboards.Section(key, key.title(), tier, "bench", build, table=table)


def _page(sections, tables=0):
    made = [_section(f"s{n}", table=n < tables) for n in range(sections)]
    return dashboards.Page(f"p{sections}", "P", "", lambda ctx: True, tuple(made))


def test_the_seven_item_limit_counts_every_panel_the_page_renders(staff, client):
    """A page declares at most six sections and table panels together: the frame adds the
    Assigned to you line, and the rendered page may hold seven items. The largest permitted
    declarations render seven; the first one over is refused when it is declared."""
    from django.core.exceptions import ImproperlyConfigured

    ctx = dashboards.Context(staff("budget", "analyst"))
    largest = _page(dashboards.MAX_SECTIONS)  # six sections, no table
    assert largest.rendered_items == dashboards.MAX_ITEMS == 7
    assert len(dashboards.calculate(largest, ctx)) == 7
    with_table = _page(5, tables=1)  # five sections and one table panel: also six
    assert with_table.own_items == 6 and with_table.rendered_items == 7
    rendered = dashboards.calculate(with_table, ctx)
    assert len(rendered) + sum(1 for s in rendered if s["table"]) == 7
    for refused in (lambda: _page(7), lambda: _page(6, tables=1), lambda: _page(4, tables=3)):
        with pytest.raises(ImproperlyConfigured, match="at most 6"):
            refused()
    with pytest.raises(ImproperlyConfigured, match="out of order"):
        dashboards.Page(
            "bad", "Bad", "", lambda ctx: True, (_section("a", "risk"), _section("b", "work"))
        )
    # A section may not render a table it did not declare: it fails alone, visibly.
    undeclared = dashboards.Section(
        "x", "X", "work", "bench", lambda ctx: {"queues": [], "table": {"rows": []}}
    )
    result = dashboards.calculate(
        dashboards.Page("u", "U", "", lambda ctx: True, (undeclared,)), ctx
    )
    assert result[0]["error"] == dashboards.COULD_NOT_CALCULATE and result[0]["table"] is None


def test_the_bench_page_renders_within_the_budget_with_its_table(client, bench):
    client.force_login(bench["analyst"])
    response = client.get(page_url("bench"))
    sections = response.context["sections"]
    rendered = len(sections) + sum(1 for s in sections if s["table"])
    assert rendered == response.context["dashboard"].rendered_items == 6
    assert response.content.decode().count('<section class="vr-line"') == len(sections)
    assert response.content.count(b"Nearest holding deadlines</h2>") == 1


def test_every_page_renders_within_the_item_limit_in_the_documented_order(staff):
    ctx = dashboards.Context(staff("budget-all", "admin"))
    for page in dashboards.PAGES:
        assert len(dashboards.calculate(page, ctx)) <= dashboards.MAX_ITEMS, page.key
        tiers = [dashboards.TIER_ORDER.index(section.tier) for section in page.sections]
        assert tiers == sorted(tiers)
    assert [page.key for page in dashboards.PAGES] == [
        "bench",
        "receipt",
        "review",
        "release",
        "projects",
        "laboratory",
    ]


def test_nothing_waiting_is_said_only_when_every_queue_section_calculated(
    client, staff, monkeypatch, figures_match_lists
):
    """An administrator with nothing to do and a materials section that fails: the page says the
    section could not be calculated and never "Nothing is waiting"; the parity helper refuses the
    page; with the section working the all-clear returns."""
    from django.db import connection

    def broken(ctx):
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 / 0")

    client.force_login(staff("dash-clear", "admin"))
    page = page_url("laboratory")
    response = client.get(page)
    assert response.context["queues_clear"] is True
    assert b"Nothing is waiting for you right now." in response.content
    figures_match_lists(client, response, PAGE_FIGURES["laboratory"])

    monkeypatch.setattr(dashboard_figures, "_equipment_dashboard_rows", broken)
    response = client.get(page)
    assert response.context["queues_clear"] is False
    assert b"Nothing is waiting for you right now." not in response.content
    assert b"This section could not be calculated." in response.content
    with pytest.raises(AssertionError, match="could not be calculated"):
        figures_match_lists(client, response, PAGE_FIGURES["laboratory"])
    # The one deliberate exception, and only for the figures of the sections that survived.
    figures_match_lists(
        client, response, PAGE_FIGURES["laboratory"] - LAB_RECORDS, allow_errors=True
    )


def test_the_parity_helper_refuses_a_page_missing_a_figure_it_expects(
    client, staff, monkeypatch, figures_match_lists
):
    client.force_login(staff("dash-missing", "analyst"))
    response = client.get(page_url("bench"))
    figures_match_lists(client, response, PAGE_FIGURES["bench"])
    with pytest.raises(TypeError):  # the expected figures cannot be left out
        figures_match_lists(client, response)
    monkeypatch.setattr(dashboard_figures, "lots_expired", lambda ctx: None)  # drops the figure
    response = client.get(page_url("bench"))
    with pytest.raises(AssertionError, match="figures missing"):
        figures_match_lists(client, response, PAGE_FIGURES["bench"])


@pytest.fixture
def bench(staff, work, receipt_data):
    """Bench data on top of `work`: a test due later today, a rejected sample, work in every
    status, a failing QC measurement in an analytical and in a preparation batch, overdue
    equipment and an expired lot on hand."""
    from datetime import datetime, time

    from analytical.models import QCLimit, QCMeasurement, QCSample
    from laboratory.calibration import accept_calibration
    from laboratory.models import Equipment, EquipmentEvent, Material, MaterialLot

    custodian = staff("bench-custodian", "custodian")
    analyst = staff("bench-analyst", "analyst")
    zone = timezone.get_current_timezone()
    tonight = datetime.combine(timezone.localdate(), time(23, 59, 30), zone)
    today = receive_sample(actor=custodian, **{**receipt_data, "client_sample_id": "TODAY-1"})
    Order.objects.filter(pk=today.order_id).update(due_at=max(tonight, timezone.now()))
    reject = receive_sample(
        actor=custodian,
        **{
            **receipt_data,
            "client_sample_id": "REJECT-1",
            "disposition": "reject",
            "disposition_note": "Broken container",
            "discrepancy": "Container leaked",
        },
    )
    batched = receive_sample(actor=custodian, **{**receipt_data, "client_sample_id": "BATCHED-1"})
    # awaiting entry: added to a batch, nothing entered
    definition = batched.requested_tests.get().definition
    awaiting = svc.create_batch(actor=analyst, method=definition.method, matrix="water")
    svc.add_tests_to_batch(
        actor=analyst, batch_id=awaiting.pk, requested_test_ids=[batched.requested_tests.get().pk]
    )
    # entered, not submitted
    drafted = receive_sample(actor=custodian, **{**receipt_data, "client_sample_id": "DRAFT-1"})
    svc.add_tests_to_batch(
        actor=analyst, batch_id=awaiting.pk, requested_test_ids=[drafted.requested_tests.get().pk]
    )
    svc.enter_result(
        actor=analyst,
        result_id=drafted.requested_tests.get().result.pk,
        supplied_text="0.0100",
        reporting_limit_applied="0.0050",
        dilution_factor="1",
        analysis_started_at=drafted.received_at + timedelta(seconds=30),
    )
    # QC: a failing laboratory control sample in one analytical and one preparation batch
    QCLimit.objects.create(
        definition=definition,
        qc_type="lcs",
        measure="recovery",
        lower=Decimal("80"),
        upper=Decimal("120"),
    )
    QCLimit.objects.create(
        definition=definition,
        phase="preparation",
        qc_type="lcs",
        measure="recovery",
        lower=Decimal("80"),
        upper=Decimal("120"),
    )
    prep = Batch.objects.create(
        kind="preparation",
        method=definition.method,
        matrix="water",
        prepared_at=timezone.now() - timedelta(hours=2),
        created_by=analyst,
    )
    measurements = {}
    for batch in (awaiting, prep):
        sample = QCSample.objects.create(
            batch=batch, qc_type="lcs", label=f"LCS-{batch.pk}", created_by=analyst
        )
        measurements[batch.pk] = QCMeasurement.objects.create(
            qc_sample=sample,
            definition=definition,
            analyte_name="Example analyte",
            unit="mg/L",
            observed_text="50",
            kind="detected",
            observed_value=Decimal("50"),
            reporting_limit_applied=Decimal("0.005"),
            spike_value=Decimal("100"),
            analysis_started_at=timezone.now(),
            entered_by=analyst,
        )
    equipment = Equipment.objects.create(
        asset_id="EQ-DASH-1", name="Synthetic balance", location="Bench 1", created_by=analyst
    )
    calibrated = EquipmentEvent.objects.create(
        equipment=equipment,
        kind=EquipmentEvent.Kind.CALIBRATION,
        performed_on=timezone.localdate() - timedelta(days=90),
        next_due_on=timezone.localdate() - timedelta(days=2),
        outcome="acceptable",
        performed_by=analyst,
        recorded_by=analyst,
    )
    # A passing calibration sets the due date only once someone else has accepted it.
    accept_calibration(
        actor=staff("bench-acceptor", "reviewer"),
        equipment_id=equipment.pk,
        event_id=calibrated.pk,
    )
    material = Material.objects.create(
        name="Synthetic standard", kind="standard", unit="mg/L", created_by=analyst
    )
    MaterialLot.objects.create(
        material=material,
        lot_number="LOT-EXPIRED",
        expires_on=timezone.localdate() - timedelta(days=1),
        storage_location="Cabinet A",
        unit="mg/L",
        quantity_initial=Decimal("5"),
        quantity_on_hand=Decimal("5"),
        received_on=timezone.localdate() - timedelta(days=60),
        created_by=analyst,
    )
    return {
        "analyst": analyst,
        "batch": awaiting,
        "prep": prep,
        "reject": reject,
        "measurements": measurements,
    }


def test_bench_figures_equal_the_lists_they_open(client, bench, figures_match_lists):
    client.force_login(bench["analyst"])
    response = client.get(page_url("bench"))
    figures = figures_match_lists(client, response, BENCH_FIGURES)
    count = {figure["label"]: figure["count"] for figure in figures}
    # LATE-1 is due yesterday, TODAY-1 tonight, HELD-1 and the others have no target; the
    # rejected sample's test is left out.
    assert count["Tests not yet in a batch"] == 3  # HELD-1, LATE-1, TODAY-1
    assert count["Tests not yet in a batch: overdue"] == 1
    assert count["Tests not yet in a batch: due today"] == 1
    assert count["Tests not yet in a batch: with no delivery target"] == 1
    assert count["In a batch, awaiting entry"] == 1
    assert count["Entered, not submitted"] == 1
    # Every test but the entered one runs a clock (the worklist keeps rejected samples' tests).
    assert count["Holding time at risk or expired"] == 5
    assert count["Holding time at risk or expired: expired"] == 5
    assert count["Open analytical batches with a QC failure"] == 1
    assert count["Open preparation batches with a QC failure"] == 1
    assert count["Equipment calibration or maintenance overdue"] == 1
    assert count["Standards and reagents expired but still on hand"] == 1
    assert "Nonconformances assigned to me" in count


def test_not_batched_leaves_out_rejected_samples(client, bench):
    client.force_login(bench["analyst"])
    worklist = reverse("analytical:batch-worklist")
    listed = client.get(worklist, {"status": "not_batched"}).context["page_obj"]
    assert "REJECT-1" not in {rt.sample.client_sample_id for rt in listed}
    everything = client.get(worklist, {"status": "all"}).context["page_obj"].paginator
    assert everything.count > len(listed)
    assert "REJECT-1" in {
        rt.sample.client_sample_id
        for rt in client.get(worklist, {"status": "all", "per_page": 100}).context["page_obj"]
    }


def test_holding_table_is_the_nearest_five_in_list_order(
    client, bench, receipt_data, staff, figures_match_lists
):
    custodian = staff("nearest-custodian", "custodian")
    for number in range(6):  # more than five at risk, each collected a little earlier
        receive_sample(
            actor=custodian,
            **{
                **receipt_data,
                "client_sample_id": f"NEAR-{number}",
                "collected_at": timezone.now() - timedelta(hours=2 + number),
                "received_at": timezone.now() - timedelta(minutes=1),
            },
        )
    client.force_login(bench["analyst"])
    response = client.get(page_url("bench"))
    section = next(s for s in response.context["sections"] if s["key"] == "holding")
    rows = section["table"]["rows"]
    assert len(rows) == 5 and section["queues"][0]["count"] > 5
    assert [row["deadline"] for row in rows] == sorted(row["deadline"] for row in rows)
    assert all(row["state"] == "Expired" and row["when"].startswith("Expired") for row in rows)
    assert {"lab_id": rows[0]["sample"].lab_id}  # the table names the sample
    figures_match_lists(client, response, BENCH_FIGURES)
    assert b"Nearest holding deadlines" in response.content


def test_unconfigured_inputs_are_said_in_words(client, staff, receipt_data):
    custodian = staff("words-custodian", "custodian")
    receive_sample(actor=custodian, **receipt_data)  # a test with no holding rule, no target
    client.force_login(staff("words-analyst", "analyst"))
    response = client.get(page_url("bench"))
    holding = queue(response, "Holding time at risk or expired")
    assert (
        holding["count"] == 0 and holding["note"] == "No holding-time rules apply to these tests."
    )
    assert queue(response, "Tests not yet in a batch")["parts"][2]["count"] == 1
    assert b"1 with no delivery target" in response.content
    assert b"No holding-time rules apply to these tests." in response.content


def test_bench_qc_failure_clears_with_a_recorded_disposition(client, bench, figures_match_lists):
    from analytical.models import QCCorrectiveAction
    from analytical.qc import evaluate_stored, measurement_issue_key

    label = "Open analytical batches with a QC failure"
    client.force_login(bench["analyst"])
    item = queue(client.get(page_url("bench")), label)
    assert item["count"] == 1 and item["oldest_at"] == bench["batch"].created_at
    assert client.get(item["url"]).context["page_obj"][0].pk == bench["batch"].pk
    measurement = bench["measurements"][bench["batch"].pk]
    key = measurement_issue_key(measurement, evaluate_stored(measurement))
    svc.record_corrective_action(
        actor=bench["analyst"],
        batch_id=bench["batch"].pk,
        target_key=key,
        disposition=QCCorrectiveAction.Disposition.REANALYZE,
        note="Repeat the control sample",
    )
    response = client.get(page_url("bench"))
    assert queue(response, label)["count"] == 0
    figures_match_lists(client, response, BENCH_FIGURES)
    prep_label = "Open preparation batches with a QC failure"
    assert queue(response, prep_label)["count"] == 1  # the other kind is unaffected
    # A closed batch is not "open": the figure and its list both leave it out.
    Batch.objects.filter(pk=bench["prep"].pk).update(
        status="closed", closed_by=bench["analyst"], closed_at=timezone.now()
    )
    response = client.get(page_url("bench"))
    assert queue(response, prep_label)["count"] == 0
    all_prep = client.get(reverse("analytical:prep-list"), {"qc": "failed"})
    assert [b.pk for b in all_prep.context["page_obj"]] == [bench["prep"].pk]  # without status


def test_qc_failures_are_found_in_a_fixed_number_of_queries(bench, django_assert_max_num_queries):
    from analytical import selectors

    with django_assert_max_num_queries(3):
        assert set(selectors.qc_failure_batches()) == {bench["batch"].pk, bench["prep"].pk}
    with django_assert_max_num_queries(3):
        assert set(selectors.qc_failure_batches("preparation", status="open")) == {bench["prep"].pk}


def test_bench_says_when_qc_could_not_be_checked_because_limits_are_missing(
    client, bench, figures_match_lists
):
    analytical = "Open analytical batches with a QC failure"
    preparation = "Open preparation batches with a QC failure"
    client.force_login(bench["analyst"])
    response = client.get(page_url("bench"))
    assert queue(response, analytical)["count"] == 1 and queue(response, analytical)["note"] == ""

    # No active limits: nothing can be evaluated. Not a failure, but not "checked" either.
    QCLimit.objects.update(is_active=False)
    response = client.get(page_url("bench"))
    for label in (analytical, preparation):
        item = queue(response, label)
        assert item["count"] == 0
        assert item["note"] == "1 batch could not be checked: QC limits are not configured."
    assert b"could not be checked: QC limits are not configured." in response.content
    figures_match_lists(client, response, BENCH_FIGURES)

    # Limits that the measurements meet: evaluated and passing, so a plain zero with no note.
    QCLimit.objects.update(is_active=True, lower=Decimal("10"), upper=Decimal("200"))
    response = client.get(page_url("bench"))
    for label in (analytical, preparation):
        assert queue(response, label)["count"] == 0 and queue(response, label)["note"] == ""


def test_passing_qc_and_shortfalls_are_not_failures(bench):
    from analytical import selectors

    measurement = bench["measurements"][bench["batch"].pk]
    measurement.is_current = False  # superseded by a passing correction
    measurement.save(update_fields=["is_current"])
    assert set(selectors.qc_failure_batches()) == {bench["prep"].pk}
    # no limits configured: nothing to fail against
    QCLimit.objects.all().delete()
    assert selectors.qc_failure_batches() == {}


def test_worklist_deadline_filter_reads_the_delivery_target_like_the_schedule(client, bench):
    client.force_login(bench["analyst"])
    worklist = reverse("analytical:batch-worklist")
    schedule = reverse("receipt:schedule")

    def ids(url, **params):
        response = client.get(url, {"per_page": 100, **params})
        return {rt.sample.client_sample_id for rt in response.context["page_obj"]}

    for deadline, expected in (
        ("overdue", {"LATE-1"}),
        ("today", {"TODAY-1"}),
        ("week", {"TODAY-1"}),
    ):
        listed = ids(worklist, status="not_batched", deadline=deadline)
        assert listed == expected, deadline
        assert listed <= ids(schedule, deadline=deadline, stage="unbatched"), deadline
    assert "HELD-1" in ids(worklist, status="not_batched", deadline="unscheduled")
    invalid = client.get(worklist, {"deadline": "someday"})
    assert "deadline" in invalid.context["filter_form"].errors
    assert not list(invalid.context["page_obj"])


def test_batch_and_preparation_lists_filter_failures_awaiting_a_disposition(client, bench):
    client.force_login(bench["analyst"])
    listed = client.get(reverse("analytical:batch-list"), {"qc": "failed"})
    assert [b.pk for b in listed.context["page_obj"]] == [bench["batch"].pk]
    assert [b.pk for b in client.get(reverse("analytical:batch-list")).context["page_obj"]]
    assert bench["batch"].pk in {
        b.pk for b in client.get(reverse("analytical:batch-list")).context["page_obj"]
    }
    assert [
        b.pk
        for b in client.get(
            reverse("analytical:batch-list"), {"qc": "failed", "status": "closed"}
        ).context["page_obj"]
    ] == []
    prep = client.get(reverse("analytical:prep-list"), {"qc": "failed", "status": "open"})
    assert [b.pk for b in prep.context["page_obj"]] == [bench["prep"].pk]
    assert [
        b.pk for b in client.get(reverse("analytical:batch-list"), {"qc": "x"}).context["page_obj"]
    ] == []


def test_each_page_stays_within_its_query_bound(client, staff, bench):
    """At most 30 queries per page for an account holding every role, on data with every queue
    and the table filled. The savepoint statements that isolate each section (two per section,
    free in autocommit) are not counted: they read nothing."""
    everyone = staff("dash-bound", "custodian")
    for role in ("analyst", "reviewer", "project_manager", "admin"):
        everyone.groups.add(staff(f"bound-{role}", role).groups.get())
    everyone.user_permissions.add(release_permission())  # a direct grant: Release needs it
    client.force_login(everyone)
    pages = dashboards.pages_for(dashboards.Context(everyone))
    assert {page.key for page in pages} == set(PAGE_FIGURES)  # every page has its figures listed
    for url in [*(page.url for page in pages), "/"]:
        client.get(url)  # warm content-type and permission caches
        with CaptureQueriesContext(connection) as captured:
            response = client.get(url)
        assert response.status_code == 200
        # A section that failed or dropped out would make the count look better than it is.
        failed = [s["key"] for s in response.context["sections"] if s["error"]]
        assert not failed, (url, failed)
        shown = {s["key"] for s in response.context["sections"]}
        assert shown == {s.key for s in response.context["dashboard"].sections} | {"assigned"}
        key = response.context["dashboard"].key
        labels = {figure["label"] for figure in response.context["figures"]}
        assert PAGE_FIGURES[key] <= labels, (url, sorted(PAGE_FIGURES[key] - labels))
        reads = [q["sql"] for q in captured if not q["sql"].startswith(("SAVEPOINT", "RELEASE"))]
        assert len(reads) <= 30, (url, len(reads))


def test_page_shows_the_time_its_figures_were_calculated(client, staff, work):
    client.force_login(staff("dash-fresh", "custodian"))
    before = timezone.now()
    response = client.get(page_url("receipt"))
    assert before <= response.context["calculated_at"] <= timezone.now()
    assert b"Figures calculated <time" in response.content


def test_all_clear_and_fallback_rendering(client, staff):
    client.force_login(staff("dash-empty", "custodian"))
    response = client.get(reverse("dashboard"))
    assert response.context["queues_clear"] is True
    assert b"Nothing is waiting for you right now." in response.content
    assert all(item["count"] == 0 for item in queues(response))


def submitted_batch(analyst, sample):
    """A batch with one submitted result, entered and submitted by `analyst`."""
    definition = sample.requested_tests.get().definition
    batch = svc.create_batch(actor=analyst, method=definition.method, matrix="water")
    test = sample.requested_tests.get()
    svc.add_tests_to_batch(actor=analyst, batch_id=batch.pk, requested_test_ids=[test.pk])
    revision = svc.enter_result(
        actor=analyst,
        result_id=test.result.pk,
        supplied_text="0.0120",
        reporting_limit_applied="0.0050",
        dilution_factor="1",
        analysis_started_at=sample.received_at + timedelta(seconds=30),
    )
    svc.submit_result(actor=analyst, revision_id=revision.pk)
    return batch


def return_sample_result(analyst, reviewer, sample, returned_at, reason, monkeypatch):
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: returned_at - timedelta(minutes=1))
        batch = submitted_batch(analyst, sample)
        revision = ResultRevision.objects.get(batch=batch)
        clock.setattr(timezone, "now", lambda: returned_at)
        return svc.return_result(actor=reviewer, revision_id=revision.pk, reason=reason)


def test_returned_queue_uses_current_return_time_and_clears_on_correction(
    client, staff, receipt_data, monkeypatch
):
    analyst = staff("returned-analyst", "analyst")
    first_reviewer = staff("returned-reviewer", "reviewer")
    second_reviewer = staff("second-return-reviewer", "reviewer")
    custodian = staff("returned-custodian", "custodian")
    now = timezone.now().replace(microsecond=0)
    returns = []
    for sample_age, return_age, reason in (
        (2, 1, "Verify the reporting limit"),
        (1, 4, "Check the dilution record"),
    ):
        received_at = now - timedelta(days=sample_age)
        sample = receive_sample(
            actor=custodian,
            **{
                **receipt_data,
                "client_sample_id": f"RETURN-{sample_age}",
                "collected_at": received_at - timedelta(hours=1),
                "received_at": received_at,
            },
        )
        returned_at = now - timedelta(hours=return_age)
        returns.append(
            return_sample_result(analyst, first_reviewer, sample, returned_at, reason, monkeypatch)
        )
    newer, older = returns
    worklist = reverse("analytical:batch-worklist")
    detail_url = reverse("analytical:result-detail", args=[older.result_id])
    client.force_login(analyst)
    assert client.get(worklist).context["sort"] == "deadline"
    client.get(worklist, {"sort": "lab_id"})  # the dashboard always opens by return age
    label = "Results returned for correction"
    dashboard = client.get(reverse("dashboard"))
    item = queue(dashboard, label)
    assert item["count"] == 2 and item["oldest_at"] == older.reviewed_at
    assert f'datetime="{timezone.localtime(older.reviewed_at).isoformat(timespec="seconds")}"' in (
        dashboard.content.decode()
    )
    listing = client.get(item["url"])
    assert listing.context["sort"] == "returned"
    assert b'name="sort" value="returned"' not in listing.content
    assert [rt.result.pk for rt in listing.context["page_obj"]] == [
        older.result_id,
        newer.result_id,
    ]
    invalid = client.get(worklist, {"status": "returned", "batch": "invalid"})
    assert "batch" in invalid.context["filter_form"].errors
    assert not list(invalid.context["page_obj"])
    assert invalid.context["sort"] == "returned"
    assert b'name="sort"' not in invalid.content

    applied = client.get(worklist, {"status": "returned", "batch": older.batch.number})
    assert applied.context["sort"] == "returned"
    assert [rt.result.pk for rt in applied.context["page_obj"]] == [older.result_id]
    assert b'name="sort" value="returned"' not in applied.content
    status_chip = next(
        chip for chip in listing.context["active_filters"] if chip["label"] == "Status"
    )
    assert client.get(worklist + status_chip["remove_url"]).context["sort"] == "lab_id"
    assert b'<summary class="vr-nowrap">Return reason</summary>' in listing.content
    assert older.review_note.encode() in listing.content
    assert first_reviewer.get_username().encode() in listing.content
    assert f'href="{detail_url}"'.encode() in listing.content
    assert b"Correct result" in client.get(detail_url).content

    corrected = client.post(
        detail_url,
        {
            "expected_revision": older.number,
            "supplied_text": "0.0200",
            "reporting_limit_applied": "0.0050",
            "dilution_factor": "2",
            "analysis_started_at": timezone.localtime(now - timedelta(minutes=5)).strftime(
                "%Y-%m-%dT%H:%M"
            ),
            "reason": "Corrected dilution transcription",
        },
    )
    assert corrected.status_code == 302
    assert older.review_note.encode() in client.get(detail_url).content
    all_statuses = client.get(worklist, {"status": "all", "sort": "returned"})
    assert older.review_note.encode() not in all_statuses.content
    assert f'href="{detail_url}"'.encode() not in all_statuses.content
    item = queue(client.get(reverse("dashboard")), label)
    assert item["count"] == 1 and item["oldest_at"] == newer.reviewed_at

    correction = ResultRevision.objects.get(result_id=older.result_id, number=2)
    svc.submit_result(actor=analyst, revision_id=correction.pk)
    re_return = svc.return_result(
        actor=second_reviewer, revision_id=correction.pk, reason="Confirm dilution factor"
    )
    item = queue(client.get(reverse("dashboard")), label)
    assert item["count"] == 2 and item["oldest_at"] == newer.reviewed_at
    listing = client.get(item["url"])
    assert [rt.returned_revision.pk for rt in listing.context["page_obj"]] == [
        newer.pk,
        re_return.pk,
    ]
    assert re_return.review_note.encode() in listing.content
    assert second_reviewer.get_username().encode() in listing.content
    assert older.review_note.encode() not in listing.content


def test_worklist_return_sort_applies_before_paging_and_keeps_missing_dates_last(
    client, staff, receipt_data, monkeypatch
):
    analyst = staff("return-sort-analyst", "analyst")
    reviewer = staff("return-sort-reviewer", "reviewer")
    custodian = staff("return-sort-custodian", "custodian")
    pending = [
        receive_sample(actor=custodian, **{**receipt_data, "client_sample_id": f"PENDING-{i}"})
        .requested_tests.get()
        .pk
        for i in range(3)
    ]
    now = timezone.now()
    returned = []
    for i in range(26):
        received_at = now - timedelta(days=1)
        sample = receive_sample(
            actor=custodian,
            **{
                **receipt_data,
                "client_sample_id": f"RETURN-SORT-{i}",
                "collected_at": received_at - timedelta(hours=1),
                "received_at": received_at,
            },
        )
        return_sample_result(
            analyst,
            reviewer,
            sample,
            now - timedelta(hours=2 if i else 1),
            "Check source data",
            monkeypatch,
        )
        returned.append(sample.requested_tests.get().pk)

    client.force_login(analyst)
    url = reverse("analytical:batch-worklist")
    client.get(url, {"sort": "lab_id"})
    first = client.get(url, {"status": "returned"})
    assert [rt.pk for rt in first.context["page_obj"]] == returned[1:]
    assert b'href="?status=returned&amp;page=2"' in first.content
    second = client.get(url, {"status": "returned", "page": 2}).context["page_obj"]
    assert [rt.pk for rt in second] == returned[:1]
    assert client.get(url).context["sort"] == "lab_id"

    for sort, expected in (
        ("returned", [*returned[1:], returned[0]]),
        ("-returned", returned),
    ):
        first = client.get(url, {"sort": sort}).context["page_obj"]
        second = client.get(url, {"sort": sort, "page": 2}).context["page_obj"]
        assert [rt.pk for rt in first] == expected[:25]
        assert [rt.pk for rt in second] == [expected[-1], *pending]


def test_reviewer_queue_separates_own_work_from_work_for_others(
    client, staff, receipt_data, figures_match_lists
):
    custodian = staff("rq-custodian", "custodian")
    samples = [
        receive_sample(actor=custodian, **{**receipt_data, "client_sample_id": f"RQ-{n}"})
        for n in (1, 2)
    ]
    analyst = staff("rq-analyst", "analyst")
    both = staff("rq-both", "analyst")
    both.groups.add(staff("rq-seed", "reviewer").groups.get())
    other_batch = submitted_batch(analyst, samples[0])
    own_batch = submitted_batch(both, samples[1])
    label = "Batches awaiting technical review"

    client.force_login(both)  # may review analyst's batch, not the one they entered
    response = client.get(page_url("review"))
    item = queue(response, label)
    assert item["count"] == 1 and "1 more hold only results you entered" in item["note"]
    assert item["oldest_at"] is not None
    # The tile opens the list filtered to what this reviewer may review: same count, same rows.
    listing = client.get(item["url"]).context["page_obj"]
    assert [b.pk for b in listing] == [other_batch.pk]
    figures_match_lists(client, response, PAGE_FIGURES["review"])
    # The unfiltered list is unchanged: it still shows the batch holding only their own work.
    everything = client.get(reverse("analytical:review-list")).context["page_obj"]
    assert {b.pk for b in everything} == {other_batch.pk, own_batch.pk}
    assert [b.reviewable for b in everything if b.pk == own_batch.pk] == [0]
    bad = client.get(reverse("analytical:review-list"), {"actionable": "everyone"})
    assert "actionable" in bad.context["filter_form"].errors and not list(bad.context["page_obj"])

    client.force_login(staff("rq-reviewer", "reviewer"))  # independent: both batches are theirs
    item = queue(client.get(reverse("dashboard")), label)
    assert item["count"] == 2 and item["note"] == ""


def test_account_menu_reaches_two_factor_index_for_staff_and_clients(client, staff):
    from accounts.models import User
    from receipt.models import Client

    users = [
        staff("menu-staff", "analyst"),
        User.objects.create_user(
            "menu-client",
            "menu-client@example.invalid",
            "test-password-729!",
            client=Client.objects.create(name="Menu Client"),
        ),
    ]
    for user in users:
        client.force_login(user)
        page = client.get(reverse("account_change_password"))  # a signed-in account page
        assert f'href="{reverse("mfa_index")}"'.encode() in page.content
        index = client.get(reverse("mfa_index"))  # read-only status page in the user's own shell
        assert index.status_code == 200
        assert b"Two-factor authentication" in index.content
        assert (b"vr-menu-links" in index.content) == (user.client_id is None)


def test_external_source_review_queue_excludes_the_reviewers_own_entries(
    client, staff, receipt_data, figures_match_lists
):
    from receipt.subcontracts import dispatch_subcontract, enter_external_result

    now = timezone.now()
    custodian = staff("ext-custodian", "custodian")
    entered_by = {"other": staff("ext-analyst", "analyst"), "own": staff("ext-both", "analyst")}
    entered_by["own"].groups.add(staff("ext-seed", "reviewer").groups.get())
    for name, enterer in entered_by.items():
        sample = receive_sample(
            actor=custodian,
            **{
                **receipt_data,
                "client_sample_id": f"EXT-{name}",
                "collected_at": now - timedelta(days=4),
                "received_at": now - timedelta(days=3),
            },
        )
        sub = dispatch_subcontract(
            actor=custodian,
            requested_test_id=sample.requested_tests.get().pk,
            expected_sample_revision=sample.revision,
            container_ids=list(sample.containers.values_list("pk", flat=True)),
            external_lab="Synthetic External Laboratory",
            external_reference=f"EXT-{name}",
            external_sample_id=f"EXT-S-{name}",
            dispatched_at=now - timedelta(days=2),
            handed_to="Synthetic courier",
            reason="Laboratory selected external testing",
        )
        enter_external_result(
            actor=enterer,
            subcontract_id=sub.pk,
            expected_revision=sub.revision,
            observed_text="0.0123400",
            reporting_limit="0.001000",
            dilution="1.000",
            unit="mg/L",
            external_method="SYNTHETIC-METHOD version 2",
            external_analyst="Synthetic external chemist",
            analyzed_at=now - timedelta(days=1),
            qualifier_text="",
            external_report_reference=f"REPORT-{name}",
            source_pdf=b"%PDF-1.7\nSynthetic external report\n%%EOF\n",
            reason="",
        )
    label = "External source results awaiting review"

    client.force_login(entered_by["own"])
    response = client.get(page_url("review"))
    item = queue(response, label)
    assert item["count"] == 1 and "1 more were entered by you" in item["note"]
    assert client.get(item["url"]).context["page_obj"].paginator.count == 1  # the tile's own list
    figures_match_lists(client, response, PAGE_FIGURES["review"])
    everything = client.get(reverse("receipt:subcontract-list"), {"state": "unreviewed"})
    assert everything.context["page_obj"].paginator.count == 2  # unfiltered: both entries
    bad = client.get(reverse("receipt:subcontract-list"), {"actionable": "everyone"})
    assert "actionable" in bad.context["filter_form"].errors and not list(bad.context["page_obj"])

    client.force_login(staff("ext-reviewer", "reviewer"))
    item = queue(client.get(reverse("dashboard")), label)
    assert item["count"] == 2 and item["note"] == ""
    assert client.get(item["url"]).context["page_obj"].paginator.count == 2


def test_malformed_dashboard_filters_give_the_invalid_filter_state_not_an_error(client, bench):
    """The filters the dashboard opens are choices, not ids: a bad value shows the invalid-filter
    state (no rows, the error on the form) and never a server error."""
    client.force_login(bench["analyst"])
    for url, field, value in (
        (reverse("analytical:prep-list"), "qc", "x' OR 1=1"),
        (reverse("analytical:batch-list"), "qc", "999999999999"),
        (reverse("analytical:batch-worklist"), "deadline", "../../etc"),
        (reverse("analytical:prep-list"), "qc", ""),
    ):
        response = client.get(url, {field: value, "status": "open"})
        assert response.status_code == 200, (url, value)
        if value:
            assert field in response.context["filter_form"].errors, (url, value)
            assert not list(response.context["page_obj"]), (url, value)
    assert client.get(page_url("no-such-page")).status_code == 404
    assert client.get("/dashboard/%00/").status_code == 404


def _external_sources(staff, receipt_data, enterers):
    """One dispatched subcontract per name with a source result entered by that account."""
    from receipt.subcontracts import dispatch_subcontract, enter_external_result

    now = timezone.now()
    custodian = staff("act-custodian", "custodian")
    made = {}
    for name, enterer in enterers.items():
        sample = receive_sample(
            actor=custodian,
            **{
                **receipt_data,
                "client_sample_id": f"ACT-{name}",
                "collected_at": now - timedelta(days=4),
                "received_at": now - timedelta(days=3),
            },
        )
        sub = dispatch_subcontract(
            actor=custodian,
            requested_test_id=sample.requested_tests.get().pk,
            expected_sample_revision=sample.revision,
            container_ids=list(sample.containers.values_list("pk", flat=True)),
            external_lab="Synthetic External Laboratory",
            external_reference=f"ACT-{name}",
            external_sample_id=f"ACT-S-{name}",
            dispatched_at=now - timedelta(days=2),
            handed_to="Synthetic courier",
            reason="Laboratory selected external testing",
        )
        source = enter_external_result(
            actor=enterer,
            subcontract_id=sub.pk,
            expected_revision=sub.revision,
            observed_text="0.0123400",
            reporting_limit="0.001000",
            dilution="1.000",
            unit="mg/L",
            external_method="SYNTHETIC-METHOD version 2",
            external_analyst="Synthetic external chemist",
            analyzed_at=now - timedelta(days=1),
            qualifier_text="",
            external_report_reference=f"REPORT-{name}",
            source_pdf=b"%PDF-1.7\nSynthetic external report\n%%EOF\n",
            reason="",
        )
        made[name] = (sub, source)
    return made


def test_actionable_filters_list_only_work_this_account_may_still_review(
    client, staff, receipt_data, figures_match_lists
):
    """The `actionable` filters mean "this account may review it and it still awaits review":
    nothing for an account without the reviewer role, and an item drops out once anyone decides
    it, alone or combined with the state filter."""
    from receipt.subcontracts import review_external_result

    peer, dual = staff("act-peer", "analyst"), staff("act-dual", "analyst")
    dual.groups.add(staff("act-seed", "reviewer").groups.get())
    other_reviewer = staff("act-other-reviewer", "reviewer")
    sources = _external_sources(staff, receipt_data, {"peer": peer, "own": dual})
    custodian = staff("act-batch-custodian", "custodian")
    batch = submitted_batch(
        peer,
        receive_sample(actor=custodian, **{**receipt_data, "client_sample_id": "ACT-BATCH"}),
    )
    review, subcontracts = reverse("analytical:review-list"), reverse("receipt:subcontract-list")

    def rows(user, url, **params):
        client.force_login(user)
        listing = client.get(url, {"actionable": "you", **params})
        assert listing.status_code == 200
        return {item.pk for item in listing.context["page_obj"]}

    # An analyst only: the unfiltered lists show work, the filtered ones nothing, as the review
    # page and the review decisions refuse that account.
    client.force_login(peer)
    assert client.get(review).context["page_obj"].paginator.count == 1
    assert client.get(subcontracts).context["page_obj"].paginator.count == 2
    assert client.get(page_url("review")).status_code == 403
    assert rows(peer, review) == set() and rows(peer, subcontracts) == set()
    assert rows(peer, subcontracts, state="unreviewed") == set()

    # The dual-role account sees the peer's work only, never its own.
    peer_sub = sources["peer"][0]
    assert rows(dual, review) == {batch.pk}
    assert rows(dual, subcontracts) == {peer_sub.pk}
    client.force_login(dual)
    response = client.get(page_url("review"))
    figures_match_lists(client, response, PAGE_FIGURES["review"])
    assert queue(response, "Batches awaiting technical review")["count"] == 1
    assert queue(response, "External source results awaiting review")["count"] == 1

    # Another reviewer accepts the peer source: it leaves the list and the figure, alone and
    # combined with the state filter, and the unfiltered list still shows it as accepted.
    source = sources["peer"][1]
    peer_sub.refresh_from_db()
    review_external_result(
        actor=other_reviewer,
        result_id=source.pk,
        expected_revision=peer_sub.revision,
        decision="accepted",
        note="Synthetic review.",
    )
    assert rows(dual, subcontracts) == set()
    assert rows(dual, subcontracts, state="accepted") == set()
    assert rows(dual, subcontracts, state="unreviewed") == set()
    client.force_login(dual)
    assert peer_sub.pk in {
        item.pk for item in client.get(subcontracts, {"state": "accepted"}).context["page_obj"]
    }
    response = client.get(page_url("review"))
    assert queue(response, "External source results awaiting review")["count"] == 0
    figures_match_lists(client, response, PAGE_FIGURES["review"])

    # The same for a batch another reviewer returns: nothing is left to review in it.
    revision = ResultRevision.objects.get(batch=batch)
    svc.return_result(actor=other_reviewer, revision_id=revision.pk, reason="Check the dilution.")
    assert rows(dual, review) == set()
    assert queue(client.get(page_url("review")), "Batches awaiting technical review")["count"] == 0


# ------------------------------------------------------------- Receipt, Review and Release pages


def _past_months(months):
    return timezone.now() - timedelta(days=31 * months)


@pytest.fixture
def flow(staff, receipt_data):
    """Work for the Receipt, Review and Release pages, from synthetic data through the services:
    accepted shipments expected late, today and later, retained samples, batches awaiting review
    (one held by a failing control, one overdue, one entered by the dual-role account), MDL
    studies (one awaiting review, one past 13 months) and drafts (ready, unapproved) with an
    approved test in no report. Tests add their own holding rule where they need one."""
    from analytical.models import (
        MDLCalculation,
        MDLStudy,
        PreservationRule,
        QCLimit,
        QCMeasurement,
        QCSample,
    )
    from catalog.models import Analyte, TestDefinition
    from commercial.models import SubmissionSample
    from receipt.models import Client
    from receipt.storage_models import SampleStorage
    from reporting.services import create_report

    project = receipt_data["project"]
    definition = receipt_data["tests"][0]
    custodian = staff("f-custodian", "custodian")
    analyst = staff("f-analyst", "analyst")
    reviewer = staff("f-reviewer", "reviewer")
    approver = staff("f-approver", "approver")
    approver.groups.get().permissions.add(
        Permission.objects.get(codename="authorize_release", content_type__app_label="accounts")
    )
    both = staff("f-both", "analyst")
    both.groups.add(staff("f-both-seed", "reviewer").groups.get())
    today = timezone.localdate()
    yesterday_noon = timezone.make_aware(datetime.combine(today - timedelta(days=1), time(12)))
    tonight = timezone.make_aware(datetime.combine(today, time(23, 59, 59)))

    # --- Receipt: shipments, retention
    for number, status, arrival in (
        (1, Submission.Status.ACCEPTED, today - timedelta(days=2)),  # late
        (2, Submission.Status.ACCEPTED, today),  # due today
        (3, Submission.Status.ACCEPTED, today + timedelta(days=3)),  # not yet expected
        (4, Submission.Status.SUBMITTED, today - timedelta(days=1)),  # not accepted
    ):
        sub = Submission.objects.create(
            number=f"SUB-F{number}",
            client=project.client,
            project=project,
            status=status,
            coc_reference=f"EXP-{number}",
            expected_arrival=arrival,
            created_by=custodian,
            submitted_at=timezone.now() - timedelta(hours=number),
        )
        snapshot_of(sub, custodian)
        SubmissionSample.objects.create(
            submission=sub,
            client_sample_id=f"EXP-{number}-1",
            matrix="water",
            collector_name="Synthetic Collector",
            collection_location="Synthetic location",
        )
    stored = {}
    for name, retention, hold, disposed in (
        ("elapsed", today - timedelta(days=2), False, None),
        ("held", today - timedelta(days=3), True, None),
        ("disposed", today - timedelta(days=4), False, timezone.now()),
        ("retained", today + timedelta(days=30), False, None),
    ):
        sample = receive_sample(
            actor=custodian, **{**receipt_data, "client_sample_id": f"STORE-{name}"}
        )
        SampleStorage.objects.create(
            sample=sample,
            retention_until=retention,
            disposal_hold=hold,
            disposed_at=disposed,
            **(
                {
                    "disposed_by": custodian,
                    "disposal_reason": "Synthetic",
                    "disposal_method": "Synthetic",
                    "disposal_destination": "Synthetic",
                }
                if disposed
                else {}
            ),
        )
        stored[name] = sample

    # --- Review: three submitted batches and a failing control on the first
    due_sample = receive_sample(actor=custodian, **{**receipt_data, "client_sample_id": "RV-DUE"})
    Order.objects.filter(pk=due_sample.order_id).update(due_at=yesterday_noon)
    batch_due = submitted_batch(analyst, due_sample)
    plain = receive_sample(actor=custodian, **{**receipt_data, "client_sample_id": "RV-PLAIN"})
    batch_plain = submitted_batch(analyst, plain)
    own = receive_sample(actor=custodian, **{**receipt_data, "client_sample_id": "RV-OWN"})
    Order.objects.filter(pk=own.order_id).update(due_at=yesterday_noon)
    batch_own = submitted_batch(both, own)
    QCLimit.objects.create(
        definition=definition,
        qc_type="lcs",
        measure="recovery",
        lower=Decimal("80"),
        upper=Decimal("120"),
    )
    lcs = QCSample.objects.create(batch=batch_due, qc_type="lcs", label="LCS-F", created_by=analyst)
    QCMeasurement.objects.create(
        qc_sample=lcs,
        definition=definition,
        analyte_name="Example analyte",
        unit="mg/L",
        observed_text="50",
        kind="detected",
        observed_value=Decimal("50"),
        reporting_limit_applied=Decimal("0.005"),
        spike_value=Decimal("100"),
        analysis_started_at=timezone.now(),
        entered_by=analyst,
    )

    # --- Review: MDL studies
    second = TestDefinition.objects.create(
        method=definition.method,
        analyte=Analyte.objects.create(name="Second"),
        matrix="water",
        unit="mg/L",
    )
    for _number, test, calculated_at, decision in (
        (1, definition, timezone.now(), ""),  # awaiting review
        (2, second, _past_months(14), "adopted"),  # adopted 14 months ago: past due
    ):
        study = MDLStudy.objects.create(
            definition=test, kind="initial", spiking_level=Decimal("5"), created_by=analyst
        )
        original_now = timezone.now
        timezone.now = lambda value=calculated_at: value  # auto_now_add reads the clock
        try:
            calculation = MDLCalculation.objects.create(
                study=study,
                number=1,
                status="calculated",
                calculated_by=analyst,
                as_of=calculated_at,
                blank_window="12m",
                unit="mg/L",
                verified_mdl=Decimal("0.5"),
                decision=decision,
                **(
                    {
                        "reviewed_by": reviewer,
                        "reviewed_at": calculated_at,
                        "adopted_mdl": Decimal("0.5"),
                    }
                    if decision
                    else {}
                ),
            )
        finally:
            timezone.now = original_now

    PreservationRule.objects.get_or_create(
        definition=definition,
        defaults={
            "temperature_mode": "not_required",
            "basis": "SYNTHETIC TEST: no temperature requirement; not method guidance.",
        },
    )
    # --- Release: ready draft (client on account hold), unapproved draft, approved and unreported
    Client.objects.filter(pk=project.client_id).update(
        account_hold=True, account_hold_note="Synthetic hold note"
    )
    ready_sample = receive_sample(
        actor=custodian, **{**receipt_data, "client_sample_id": "RL-READY"}
    )
    Order.objects.filter(pk=ready_sample.order_id).update(due_at=yesterday_noon)
    ready_batch = submitted_batch(analyst, ready_sample)
    svc.approve_result(
        actor=reviewer,
        revision_id=ResultRevision.objects.get(batch=ready_batch).pk,
        note="Synthetic.",
    )
    ready_report = create_report(
        actor=approver, project=project, title="Ready report", samples=[ready_sample]
    )
    open_sample = receive_sample(actor=custodian, **{**receipt_data, "client_sample_id": "RL-OPEN"})
    unapproved_report = create_report(
        actor=approver, project=project, title="Unapproved report", samples=[open_sample]
    )
    awaiting = receive_sample(actor=custodian, **{**receipt_data, "client_sample_id": "RL-AWAIT"})
    Order.objects.filter(pk=awaiting.order_id).update(due_at=tonight)
    awaiting_batch = submitted_batch(analyst, awaiting)
    svc.approve_result(
        actor=reviewer,
        revision_id=ResultRevision.objects.get(batch=awaiting_batch).pk,
        note="Synthetic.",
    )
    return {
        "custodian": custodian,
        "analyst": analyst,
        "reviewer": reviewer,
        "approver": approver,
        "both": both,
        "stored": stored,
        "batches": {"due": batch_due, "plain": batch_plain, "own": batch_own},
        "reports": {"ready": ready_report, "unapproved": unapproved_report},
        "calculation": calculation,
    }


def counts(response):
    found = {}
    for figure in response.context["figures"]:
        found[figure["label"]] = figure["count"]
    return found


def test_receipt_page_figures_equal_their_lists(
    client, flow, figures_match_lists, staff, receipt_data
):
    from analytical.models import HoldingTimeRule

    definition = receipt_data["tests"][0]
    HoldingTimeRule.objects.create(
        method=definition.method,
        matrix="water",
        name="Synthetic limit",
        start_event="collection",
        end_event="analysis",
        duration=timedelta(minutes=30),
        warning_window=timedelta(minutes=10),
    )
    receive_sample(  # collected two hours ago: past its 30-minute limit, in no batch
        actor=flow["custodian"],
        **{
            **receipt_data,
            "client_sample_id": "HOLD-RX",
            "collected_at": timezone.now() - timedelta(hours=2),
        },
    )
    client.force_login(flow["custodian"])
    response = client.get(page_url("receipt"))
    figures = figures_match_lists(client, response, PAGE_FIGURES["receipt"])
    count = {figure["label"]: figure["count"] for figure in figures}
    assert count["Expected shipments"] == 2  # the late one and the one due today
    assert count["Expected shipments: late"] == 1
    assert count["Samples past their retention date awaiting disposal"] == 1  # not held/disposed
    stored = flow["stored"]
    elapsed = client.get(reverse("receipt:storage-list"), {"state": "elapsed"})
    assert [s.pk for s in elapsed.context["page_obj"]] == [stored["elapsed"].pk]
    holding = count["Holding time at risk or expired, not yet in a batch"]
    assert (
        holding >= 1
        and count["Holding time at risk or expired, not yet in a batch: expired"] == holding
    )
    # Tests already in a batch are the Bench's, not Receipt's.
    only = client.get(
        reverse("analytical:batch-worklist"), {"status": "not_batched", "holding": "at_risk"}
    )
    assert only.context["page_obj"].paginator.count == holding
    section = next(s for s in response.context["sections"] if s["key"] == "holding")
    assert section["table"]["rows"] and "status=not_batched" in section["table"]["url"]
    # Several roles show the page links, and an account without the role is refused.
    several = flow["both"]
    several.groups.add(flow["custodian"].groups.get())
    client.force_login(several)
    tabs = client.get(page_url("receipt")).context["page_tabs"]
    assert [tab["label"] for tab in tabs] == ["Bench", "Receipt", "Review"]
    client.force_login(flow["analyst"])
    assert client.get(page_url("receipt")).status_code == 403
    assert client.get(reverse("commercial:submission-list")).status_code == 403


def test_submission_list_filters_expected_arrivals_and_refuses_a_malformed_value(client, flow):
    client.force_login(flow["custodian"])
    url = reverse("commercial:submission-list")

    def numbers(**params):
        return {s.number for s in client.get(url, params).context["page_obj"]}

    assert numbers(arrival="due") == {"SUB-F1", "SUB-F2"}
    assert numbers(arrival="late") == {"SUB-F1"}
    assert numbers(arrival="due", status="submitted") == set()  # accepted only
    assert numbers() >= {"SUB-F3", "SUB-F4"}  # unfiltered: everything not a draft
    bad = client.get(url, {"arrival": "tomorrow"})
    assert "arrival" in bad.context["filter_form"].errors and not list(bad.context["page_obj"])


def test_review_page_figures_equal_their_lists_for_a_reviewer(client, flow, figures_match_lists):
    client.force_login(flow["reviewer"])  # independent: all three batches are theirs
    response = client.get(page_url("review"))
    figures = figures_match_lists(client, response, PAGE_FIGURES["review"])
    count = {figure["label"]: figure["count"] for figure in figures}
    assert count["Batches awaiting technical review"] == 3
    assert count["Batches awaiting technical review: held by QC or holding time"] == 1
    assert count["Awaiting review and due today or overdue"] == 2  # RV-DUE and RV-OWN
    assert count["Awaiting review and due today or overdue: overdue"] == 2
    assert count["MDL calculations awaiting review"] == 1
    assert count["MDL studies past 13 months"] == 1
    assert count["Open analytical batches with a QC failure"] == 1  # the open batch, the control
    listing = client.get(
        reverse("analytical:review-list"), {"actionable": "you", "state": "held"}
    ).context["page_obj"]
    assert [b.pk for b in listing] == [flow["batches"]["due"].pk]
    section = next(s for s in response.context["sections"] if s["key"] == "records")
    assert [link["url"] for link in section["links"]] == [reverse("laboratory:overview")]
    assert b"Lab overview" in response.content


def test_review_page_counts_only_what_a_dual_role_account_may_act_on(
    client, flow, figures_match_lists
):
    client.force_login(flow["both"])  # entered RV-OWN: it is not theirs to review
    response = client.get(page_url("review"))
    count = {
        f["label"]: f["count"]
        for f in figures_match_lists(client, response, PAGE_FIGURES["review"])
    }
    assert count["Batches awaiting technical review"] == 2
    assert count["Awaiting review and due today or overdue"] == 1
    assert (
        "1 more hold only results you entered"
        in queue(response, "Batches awaiting technical review")["note"]
    )
    for state in ("held", ""):
        for deadline in ("due", "overdue", "today", ""):
            assert (
                client.get(
                    reverse("analytical:review-list"),
                    {"actionable": "you", "state": state, "deadline": deadline},
                ).status_code
                == 200
            )
    client.force_login(flow["analyst"])  # not a reviewer: nothing, and the page refuses them
    assert client.get(page_url("review")).status_code == 403
    listing = client.get(
        reverse("analytical:review-list"), {"actionable": "you", "deadline": "due"}
    )
    assert not list(listing.context["page_obj"])


def test_review_list_deadline_and_held_filters_refuse_malformed_values(client, flow):
    client.force_login(flow["reviewer"])
    url = reverse("analytical:review-list")
    for params in ({"deadline": "soon"}, {"state": "blocked"}):
        response = client.get(url, params)
        assert response.status_code == 200
        assert set(params) <= set(response.context["filter_form"].errors)
        assert not list(response.context["page_obj"])
    due = client.get(url, {"deadline": "due"}).context["page_obj"]
    assert {b.pk for b in due} == {flow["batches"]["due"].pk, flow["batches"]["own"].pk}
    today_only = client.get(url, {"deadline": "today"}).context["page_obj"]
    assert {b.pk for b in today_only} <= {flow["batches"]["due"].pk, flow["batches"]["own"].pk}


def test_release_page_figures_equal_their_lists(client, flow, figures_match_lists):
    client.force_login(flow["approver"])
    response = client.get(page_url("release"))
    figures = figures_match_lists(client, response, PAGE_FIGURES["release"])
    count = {figure["label"]: figure["count"] for figure in figures}
    assert count["Draft reports ready to release"] == 1
    assert count["Draft reports ready to release: overdue"] == 1  # its order was due yesterday
    assert count["Draft reports with unapproved tests"] == 1
    # RL-READY (in a draft, not issued) and RL-AWAIT: approved and in no issued report version
    assert count["Approved tests awaiting a report"] == 2
    assert count["Approved tests awaiting a report: overdue"] == 1
    assert count["Approved tests awaiting a report: due today"] == 1
    ready = queue(response, "Draft reports ready to release")
    assert ready["note"] == "1 for client with an account hold notice."
    listing = client.get(reverse("reporting:report-list"), {"attention": "ready"})
    assert [r.pk for r in listing.context["page_obj"]] == [flow["reports"]["ready"].pk]
    unapproved = client.get(reverse("reporting:report-list"), {"attention": "unapproved"})
    assert [r.pk for r in unapproved.context["page_obj"]] == [flow["reports"]["unapproved"].pk]
    # The same drafts a day later are not overdue differently: filters by the earliest target.
    overdue = client.get(
        reverse("reporting:report-list"), {"attention": "ready", "deadline": "overdue"}
    )
    assert overdue.context["page_obj"].paginator.count == 1
    assert (
        client.get(reverse("reporting:report-list"), {"attention": "ready", "deadline": "today"})
        .context["page_obj"]
        .paginator.count
        == 0
    )  # yesterday's target is overdue, not today
    bad = client.get(reverse("reporting:report-list"), {"deadline": "never"})
    assert "deadline" in bad.context["filter_form"].errors and not list(bad.context["page_obj"])
    # No release authority and no approver role: no Release page.
    client.force_login(flow["reviewer"])
    assert client.get(page_url("release")).status_code == 403
    client.force_login(flow["custodian"])
    assert client.get(page_url("release")).status_code == 403


def test_receipt_and_review_say_when_a_figure_has_no_dates_to_work_from(
    client, flow, receipt_data, staff
):
    """No expected arrival, no delivery target and no holding rules are said in words, and the
    list a note counts (where it has one) agrees."""
    project = receipt_data["project"]
    undated = Submission.objects.create(
        number="SUB-UNDATED",
        client=project.client,
        project=project,
        status=Submission.Status.ACCEPTED,
        coc_reference="EXP-U",
        created_by=flow["custodian"],
        submitted_at=timezone.now(),
    )
    from commercial.models import SubmissionSample

    SubmissionSample.objects.create(
        submission=undated,
        client_sample_id="EXP-U-1",
        matrix="water",
        collector_name="Synthetic Collector",
        collection_location="Synthetic location",
    )
    client.force_login(flow["custodian"])
    response = client.get(page_url("receipt"))
    note = queue(response, "Expected shipments")["note"]
    assert "1 accepted submission has no expected arrival." in note
    assert (
        queue(response, "Holding time at risk or expired, not yet in a batch")["note"]
        == "No holding-time rules apply to these tests."
    )
    receipt_sample = receive_sample(
        actor=flow["custodian"], **{**receipt_data, "client_sample_id": "NO-TARGET"}
    )
    assert receipt_sample.order.due_at is None
    submitted_batch(flow["analyst"], receipt_sample)
    client.force_login(flow["reviewer"])
    review = client.get(page_url("review"))
    assert (
        "have results with no delivery target"
        in queue(review, "Awaiting review and due today or overdue")["note"]
        or "has results with no delivery target"
        in queue(review, "Awaiting review and due today or overdue")["note"]
    )
    listing = client.get(
        reverse("analytical:review-list"), {"actionable": "you", "deadline": "unscheduled"}
    )
    assert listing.context["page_obj"].paginator.count >= 1


def test_receipt_review_and_release_stay_within_the_query_bound(client, staff, flow):
    """The same bound (30, savepoints not counted) on filled Receipt, Review and Release pages
    for an account holding every role, with every figure present."""
    everyone = staff("dash-bound2", "custodian")
    for role in ("analyst", "reviewer", "project_manager", "admin"):
        everyone.groups.add(staff(f"bound2-{role}", role).groups.get())
    everyone.user_permissions.add(release_permission())
    client.force_login(everyone)
    for key in ("receipt", "review", "release"):
        url = page_url(key)
        client.get(url)  # warm content-type and permission caches
        with CaptureQueriesContext(connection) as captured:
            response = client.get(url)
        assert response.status_code == 200
        assert not [s["key"] for s in response.context["sections"] if s["error"]], key
        labels = {figure["label"] for figure in response.context["figures"]}
        assert PAGE_FIGURES[key] <= labels, (key, sorted(PAGE_FIGURES[key] - labels))
        reads = [q["sql"] for q in captured if not q["sql"].startswith(("SAVEPOINT", "RELEASE"))]
        assert len(reads) <= 30, (key, len(reads))


# ------------------------------------------- figures about acting use the service's own gate


class _Rollback(Exception):
    pass


def service_accepts(action):
    """Run a real service action and roll it back: True when the service accepts it. The oracle a
    figure about acting is compared with."""
    from django.core.exceptions import PermissionDenied, ValidationError
    from django.db import transaction

    try:
        with transaction.atomic():
            action()
            raise _Rollback
    except _Rollback:
        return True
    except PermissionDenied, ValidationError:
        return False


def mixed_batch(staff, receipt_data, *, own_due, peer_due):
    """One batch holding two submitted results: one entered by a dual analyst/reviewer (its order
    due `own_due`) and one by a peer (its order due `peer_due`)."""
    custodian = staff("mx-custodian", "custodian")
    peer = staff("mx-peer", "analyst")
    both = staff("mx-both", "analyst")
    both.groups.add(staff("mx-seed", "reviewer").groups.get())
    samples = {}
    for name, due in (("own", own_due), ("peer", peer_due)):
        sample = receive_sample(
            actor=custodian, **{**receipt_data, "client_sample_id": f"MX-{name.upper()}"}
        )
        Order.objects.filter(pk=sample.order_id).update(due_at=due)
        samples[name] = sample
    definition = receipt_data["tests"][0]
    batch = svc.create_batch(actor=peer, method=definition.method, matrix="water")
    svc.add_tests_to_batch(
        actor=peer,
        batch_id=batch.pk,
        requested_test_ids=[s.requested_tests.get().pk for s in samples.values()],
    )
    revisions = {}
    for name, enterer in (("own", both), ("peer", peer)):
        test = samples[name].requested_tests.get()
        revision = svc.enter_result(
            actor=enterer,
            result_id=test.result.pk,
            supplied_text="0.0120",
            reporting_limit_applied="0.0050",
            dilution_factor="1",
            analysis_started_at=samples[name].received_at + timedelta(seconds=30),
        )
        svc.submit_result(actor=enterer, revision_id=revision.pk)
        revisions[name] = revision
    return {"batch": batch, "both": both, "peer": peer, "revisions": revisions}


def test_actionable_deadline_reads_only_the_results_the_person_may_review(
    client, staff, receipt_data, figures_match_lists
):
    """A batch whose only overdue result is the person's own is not overdue for them: the
    deadline is tested on the same current results the review service lets them review."""
    now = timezone.now()
    made = mixed_batch(
        staff, receipt_data, own_due=now - timedelta(days=2), peer_due=now + timedelta(days=4)
    )
    batch, both = made["batch"], made["both"]
    label = "Awaiting review and due today or overdue"
    review = reverse("analytical:review-list")

    def due(user, deadline, **extra):
        client.force_login(user)
        found = client.get(review, {"actionable": "you", "deadline": deadline, **extra})
        return {b.pk for b in found.context["page_obj"]}

    # The oracle: the dual account is refused their own overdue result and may review the other.
    own, peer_revision = made["revisions"]["own"], made["revisions"]["peer"]
    assert not service_accepts(
        lambda: svc.return_result(actor=both, revision_id=own.pk, reason="x")
    )
    assert service_accepts(
        lambda: svc.return_result(actor=both, revision_id=peer_revision.pk, reason="x")
    )
    client.force_login(both)
    response = client.get(page_url("review"))
    assert queue(response, label)["count"] == 0  # not overdue for them
    assert queue(response, label)["parts"][0]["count"] == 0
    assert queue(response, "Batches awaiting technical review")["count"] == 1  # still theirs
    assert due(both, "overdue") == set() and due(both, "due") == set()
    figures_match_lists(client, response, PAGE_FIGURES["review"])
    # An independent reviewer may review both results: the batch is overdue for them.
    independent = staff("mx-independent", "reviewer")
    assert due(independent, "overdue") == {batch.pk}
    client.force_login(independent)
    assert queue(client.get(page_url("review")), label)["count"] == 1
    # The unfiltered list reads the batch as it always did: one result is overdue.
    client.force_login(both)
    plain = client.get(review, {"deadline": "overdue"})
    assert {b.pk for b in plain.context["page_obj"]} == {batch.pk}


def test_held_part_reads_qc_failures_only_on_tests_the_person_may_review(
    client, staff, receipt_data
):
    """A failing control on a test whose only current result is the person's own does not hold the
    batch for them (the service lets them review the other test); the ordinary list still shows
    the batch as held."""
    from analytical.models import QCLimit, QCMeasurement, QCSample
    from catalog.models import Analyte, TestDefinition

    custodian = staff("hq-custodian", "custodian")
    peer = staff("hq-peer", "analyst")
    both = staff("hq-both", "analyst")
    both.groups.add(staff("hq-seed", "reviewer").groups.get())
    first = receipt_data["tests"][0]
    second = TestDefinition.objects.create(
        method=first.method,
        analyte=Analyte.objects.create(name="Second control"),
        matrix="water",
        unit="mg/L",
    )
    from analytical.models import PreservationRule

    for definition in (first, second):
        PreservationRule.objects.get_or_create(
            definition=definition,
            defaults={
                "temperature_mode": "not_required",
                "basis": "SYNTHETIC TEST: no temperature requirement; not method guidance.",
            },
        )
    samples = {
        name: receive_sample(
            actor=custodian, **{**receipt_data, "client_sample_id": name, "tests": [definition]}
        )
        for name, definition in (("HQ-OWN", first), ("HQ-PEER", second))
    }
    batch = svc.create_batch(actor=peer, method=first.method, matrix="water")
    tests = {name: sample.requested_tests.get() for name, sample in samples.items()}
    svc.add_tests_to_batch(
        actor=peer, batch_id=batch.pk, requested_test_ids=[t.pk for t in tests.values()]
    )
    revisions = {}
    for name, enterer in (("HQ-OWN", both), ("HQ-PEER", peer)):
        revision = svc.enter_result(
            actor=enterer,
            result_id=tests[name].result.pk,
            supplied_text="0.0120",
            reporting_limit_applied="0.0050",
            dilution_factor="1",
            analysis_started_at=samples[name].received_at + timedelta(seconds=30),
        )
        svc.submit_result(actor=enterer, revision_id=revision.pk)
        revisions[name] = revision
    lcs = QCSample.objects.create(batch=batch, qc_type="lcs", label="LCS-H", created_by=peer)
    for definition, observed in ((first, "50"), (second, "100")):  # the first control fails
        QCLimit.objects.create(
            definition=definition,
            qc_type="lcs",
            measure="recovery",
            lower=Decimal("80"),
            upper=Decimal("120"),
        )
        QCMeasurement.objects.create(
            qc_sample=lcs,
            definition=definition,
            analyte_name=definition.analyte.name,
            unit="mg/L",
            observed_text=observed,
            kind="detected",
            observed_value=Decimal(observed),
            reporting_limit_applied=Decimal("0.005"),
            spike_value=Decimal("100"),
            analysis_started_at=timezone.now(),
            entered_by=peer,
        )
    # The oracle: the service refuses their own result and approves the peer's, whose control
    # passed.
    assert not service_accepts(
        lambda: svc.approve_result(actor=both, revision_id=revisions["HQ-OWN"].pk)
    )
    assert service_accepts(
        lambda: svc.approve_result(actor=both, revision_id=revisions["HQ-PEER"].pk)
    )
    review = reverse("analytical:review-list")
    client.force_login(both)
    mine = client.get(review, {"actionable": "you", "state": "held"})
    assert {b.pk for b in mine.context["page_obj"]} == set()
    page = client.get(page_url("review"))
    held = queue(page, "Batches awaiting technical review")["parts"][0]
    assert held["count"] == 0
    assert client.get(held["url"]).context["page_obj"].paginator.count == 0
    plain = client.get(review, {"state": "held"})
    assert {b.pk for b in plain.context["page_obj"]} == {batch.pk}
    # An independent reviewer may review the failing test's result: held for them.
    independent = staff("hq-independent", "reviewer")
    client.force_login(independent)
    theirs = client.get(review, {"actionable": "you", "state": "held"})
    assert {b.pk for b in theirs.context["page_obj"]} == {batch.pk}
    assert (
        queue(client.get(page_url("review")), "Batches awaiting technical review")["parts"][0][
            "count"
        ]
        == 1
    )


def test_mdl_review_figure_and_its_link_are_what_the_review_service_accepts(
    client, staff, receipt_data, figures_match_lists
):
    from analytical import mdl_services
    from analytical.models import MDLCalculation, MDLObservation, MDLStudy

    definition = receipt_data["tests"][0]
    calculator = staff("mdl-calculator", "analyst")
    calculator.groups.add(staff("mdl-seed", "reviewer").groups.get())
    entered = staff("mdl-entered", "analyst")
    entered.groups.add(staff("mdl-seed2", "reviewer").groups.get())
    independent = staff("mdl-independent", "reviewer")
    study = MDLStudy.objects.create(
        definition=definition, kind="initial", spiking_level=Decimal("5"), created_by=calculator
    )
    calculation = MDLCalculation.objects.create(
        study=study,
        number=1,
        status="calculated",
        calculated_by=calculator,
        as_of=timezone.now(),
        blank_window="24_months",
        unit="mg/L",
        verified_mdl=Decimal("0.5"),
        inputs=[
            {"used": True, "entered_by_id": entered.pk, "excluded": False},
        ],
    )

    def decide(user):
        return lambda: mdl_services.review_calculation(
            actor=user, calculation_id=calculation.pk, decision="rejected", note="Synthetic."
        )

    mdl_list = reverse("analytical:mdl-list")

    def actionable(user):
        client.force_login(user)
        shown = client.get(mdl_list, {"state": "pending_review", "actionable": "you"})
        return {s.pk for s in shown.context["page_obj"]}

    def figure(user):
        client.force_login(user)
        response = client.get(page_url("review"))
        return response, queue(response, "MDL calculations awaiting review")["count"]

    # The figure, its list and the service agree for each of three accounts.
    for user, accepted in ((calculator, False), (entered, False), (independent, True)):
        assert service_accepts(decide(user)) is accepted, user.username
        assert actionable(user) == ({study.pk} if accepted else set()), user.username
        response, count = figure(user)
        assert count == int(accepted), user.username
        figures_match_lists(client, response, PAGE_FIGURES["review"])
    # The ordinary pending list is unchanged: everyone sees the study awaiting review.
    client.force_login(calculator)
    pending = client.get(mdl_list, {"state": "pending_review"})
    assert {s.pk for s in pending.context["page_obj"]} == {study.pk}
    # A calculation that is stale (an observation entered after it ran) is refused by the
    # service and so leaves the figure for everyone.
    MDLObservation.objects.create(
        study=study,
        kind="spike",
        supplied_text="4.9",
        result_kind="detected",
        value=Decimal("4.9"),
        spike_level=Decimal("5"),
        qualitative_ok=True,
        prepared_at=timezone.now(),
        analyzed_at=timezone.now(),
        batch_label="MDL-B",
        preparation_label="MDL-B-1",
        entered_by=independent,
    )
    assert not service_accepts(decide(independent))
    assert actionable(independent) == set() and figure(independent)[1] == 0
    # An account without the reviewer role has nothing.
    assert mdl_services.reviewable_study_ids(staff("mdl-analyst", "analyst")) == []


# ------------------------------------------------- Review: calibrations awaiting your acceptance

CALIBRATIONS = "Equipment awaiting your calibration acceptance"


def calibration_record(actor, asset, *, performer=None, outcome="acceptable", **extra):
    from laboratory import equipment as equipment_service

    return equipment_service.record_equipment_event(
        actor=actor,
        equipment_id=asset.pk,
        kind="calibration",
        performed_on=timezone.localdate(),
        performed_by=performer or actor,
        outcome=outcome,
        **extra,
    )


def make_asset(admin, asset_id):
    from laboratory.models import Equipment

    return Equipment.objects.create(
        asset_id=asset_id, name="Synthetic balance", location="Bench", created_by=admin
    )


def test_calibration_figure_is_the_equipment_the_reviewer_may_accept(
    client, staff, figures_match_lists
):
    """One row per asset with a passing calibration the reviewer may accept, the Equipment list's
    Calibration I may accept filter for the same account: not one they recorded or performed, a
    correction in a chain they recorded or performed, a failure, an accepted one or a retired
    asset. Accepting the only pending event of an asset removes it from the figure."""
    from laboratory import calibration
    from laboratory.models import Equipment

    admin, analyst = staff("cal-admin", "admin"), staff("cal-analyst", "analyst")
    reviewer, other = staff("cal-reviewer", "reviewer"), staff("cal-other", "reviewer")
    assets = {
        key: make_asset(admin, key)
        for key in ("ELIG", "TWICE", "OWN", "PERF", "FAIL", "DONE", "CHAIN", "RETIRED")
    }
    eligible = calibration_record(analyst, assets["ELIG"])
    calibration_record(analyst, assets["TWICE"])  # two eligible entries, one asset
    calibration_record(admin, assets["TWICE"], performer=analyst)
    calibration_record(reviewer, assets["OWN"])  # recorded by the reviewer
    calibration_record(analyst, assets["PERF"], performer=reviewer)  # performed by the reviewer
    calibration_record(analyst, assets["FAIL"], outcome="not_acceptable")
    done = calibration_record(analyst, assets["DONE"])
    calibration.accept_calibration(
        actor=other, equipment_id=assets["DONE"].pk, event_id=done.pk, note=""
    )
    original = calibration_record(reviewer, assets["CHAIN"])  # the reviewer is in the chain
    calibration_record(
        analyst, assets["CHAIN"], corrects_id=original.pk, correction_reason="Wrong date."
    )
    calibration_record(analyst, assets["RETIRED"])
    Equipment.objects.filter(pk=assets["RETIRED"].pk).update(status="retired")

    def listed(user):
        client.force_login(user)
        found = client.get(reverse("laboratory:equipment-list"), {"due": "accept"})
        return {row.asset_id for row in found.context["page_obj"]}

    def figure(user):
        client.force_login(user)
        response = client.get(page_url("review"))
        return response, queue(response, CALIBRATIONS)

    response, item = figure(reviewer)
    assert listed(reviewer) == {"ELIG", "TWICE"}
    assert item["count"] == 2  # TWICE once, although two of its calibrations are eligible
    assert item["url"] == f"{reverse('laboratory:equipment-list')}?due=accept"
    figures_match_lists(client, response, PAGE_FIGURES["review"])
    # Another reviewer, outside every chain, may accept the reviewer's own work too.
    response, item = figure(other)
    assert listed(other) == {"ELIG", "TWICE", "OWN", "PERF", "CHAIN"} and item["count"] == 5
    figures_match_lists(client, response, PAGE_FIGURES["review"])

    # Accept the only pending event of ELIG through the workflow: the figure drops by one.
    client.force_login(reviewer)
    accepted = client.post(
        reverse("laboratory:event-accept", args=[assets["ELIG"].pk, eligible.pk]),
        {"note": "Certificate checked."},
    )
    assert accepted.status_code == 302
    response, item = figure(reviewer)
    assert item["count"] == 1 and listed(reviewer) == {"TWICE"}
    figures_match_lists(client, response, PAGE_FIGURES["review"])


def test_calibration_figure_is_counted_in_a_fixed_number_of_queries(staff):
    """The figure's cost does not grow with the number of assets or calibrations."""
    reviewer, admin = staff("calq-reviewer", "reviewer"), staff("calq-admin", "admin")
    analyst = staff("calq-analyst", "analyst")

    def build(start, count):
        for index in range(start, start + count):
            asset = make_asset(admin, f"CALQ-{index}")
            calibration_record(analyst, asset)  # the reviewer may accept it
            mine = calibration_record(reviewer, asset)  # not theirs to accept
            calibration_record(  # a correction of their own record: not theirs either
                analyst, asset, corrects_id=mine.pk, correction_reason="Wrong date."
            )
            calibration_record(analyst, asset, outcome="not_acceptable")

    def measure():
        ctx = dashboards.Context(reviewer)
        with CaptureQueriesContext(connection) as captured:
            item = dashboard_figures.calibrations_to_accept(ctx)
        return item["count"], len(captured)

    build(0, 2)
    few = measure()
    build(2, 20)
    many = measure()
    assert few[0] == 2 and many[0] == 22
    assert many[1] == few[1], (few, many)


def release_world(staff, receipt_data):
    """Four approved samples, each in its own draft report, for the release-gate tests: one
    plainly releasable, one whose result the releasing account entered, one rejected at receipt
    after approval, one in a batch whose control sample fails with no disposition."""
    from analytical.models import PreservationRule, QCLimit, QCMeasurement, QCSample
    from reporting.services import create_report

    project = receipt_data["project"]
    definition = receipt_data["tests"][0]
    PreservationRule.objects.get_or_create(
        definition=definition,
        defaults={
            "temperature_mode": "not_required",
            "basis": "SYNTHETIC TEST: no temperature requirement; not method guidance.",
        },
    )
    custodian = staff("rw-custodian", "custodian")
    analyst = staff("rw-analyst", "analyst")
    reviewer = staff("rw-reviewer", "reviewer")
    releaser = staff("rw-releaser", "analyst")  # also holds release authority, entered one result
    releaser.groups.add(staff("rw-seed", "approver").groups.get())
    releaser.user_permissions.add(release_permission())
    other = staff("rw-other", "approver")
    other.user_permissions.add(release_permission())
    reports, batches = {}, {}
    for name, enterer in (
        ("ok", analyst),
        ("own", releaser),
        ("rejected", analyst),
        ("qc", analyst),
    ):
        sample = receive_sample(
            actor=custodian, **{**receipt_data, "client_sample_id": f"RW-{name.upper()}"}
        )
        batch = submitted_batch(enterer, sample)
        svc.approve_result(
            actor=reviewer,
            revision_id=ResultRevision.objects.get(batch=batch).pk,
            note="Synthetic.",
        )
        reports[name] = create_report(
            actor=other, project=project, title=f"Report {name}", samples=[sample]
        )
        batches[name] = (batch, sample)
    Sample.objects.filter(pk=batches["rejected"][1].pk).update(disposition="reject")
    QCLimit.objects.create(
        definition=definition,
        qc_type="lcs",
        measure="recovery",
        lower=Decimal("80"),
        upper=Decimal("120"),
    )
    lcs = QCSample.objects.create(
        batch=batches["qc"][0], qc_type="lcs", label="LCS-R", created_by=analyst
    )
    QCMeasurement.objects.create(
        qc_sample=lcs,
        definition=definition,
        analyte_name="Example analyte",
        unit="mg/L",
        observed_text="50",
        kind="detected",
        observed_value=Decimal("50"),
        reporting_limit_applied=Decimal("0.005"),
        spike_value=Decimal("100"),
        analysis_started_at=timezone.now(),
        entered_by=analyst,
    )
    return {"reports": reports, "releaser": releaser, "other": other, "reviewer": reviewer}


def test_ready_to_release_is_what_the_release_service_lets_this_person_release(
    client, staff, receipt_data, figures_match_lists
):
    from receipt.models import Client
    from reporting.content import assemble
    from reporting.models import Report

    world = release_world(staff, receipt_data)
    Client.objects.filter(pk=receipt_data["project"].client_id).update(
        account_hold=True, account_hold_note="Synthetic hold note"
    )
    reports = world["reports"]
    label = "Draft reports ready to release"
    report_list = reverse("reporting:report-list")

    def releasable(user):
        """The oracle: the reports whose assembly has no blocker for this user."""
        return {
            name
            for name, report in reports.items()
            if not assemble(Report.objects.get(pk=report.pk), actor=user).blockers
        }

    def listed(user, **params):
        client.force_login(user)
        found = client.get(report_list, {"attention": "ready", "actionable": "you", **params})
        return {r.pk for r in found.context["page_obj"]}

    for user in (world["releaser"], world["other"]):
        expected = {reports[name].pk for name in releasable(user)}
        assert expected, user.username
        client.force_login(user)
        response = client.get(page_url("release"))
        item = queue(response, label)
        assert item["count"] == len(expected), user.username
        assert listed(user) == expected, user.username
        assert item["counts"]["hold"] == len(expected)  # the note counts the same scope
        figures_match_lists(client, response, PAGE_FIGURES["release"])
    # Their own result and the rejected sample are out for the releaser; the oracle agrees.
    assert releasable(world["releaser"]) == {"ok"}
    # Another approver may release the first account's own report too; rejection and the failing
    # control hold it for everyone.
    assert releasable(world["other"]) == {"ok", "own"}
    # The unfiltered Reports list is unchanged: every ready draft, releasable or not.
    client.force_login(world["releaser"])
    everything = client.get(report_list, {"attention": "ready"})
    assert {r.pk for r in everything.context["page_obj"]} == {r.pk for r in reports.values()}
    # Deadline parts and the account-hold note use the same scope.
    parts = queue(client.get(page_url("release")), label)["parts"]
    assert [part["count"] for part in parts] == [0, 0, 1]  # one releasable report, no target
    # An account without release authority has nothing, in the list too.
    reviewer = world["reviewer"]
    assert listed(reviewer) == set()


def test_ready_to_release_follows_the_release_gate_when_a_method_now_requires_qc(
    client, staff, receipt_data, figures_match_lists
):
    """A method that now requires a laboratory control sample the batch lacks holds release for
    everyone: the release service refuses it, so the figure, its parts, the account-hold note and
    the list drop it, while the unfiltered Reports list still shows the draft."""
    from analytical.models import QCRequirement
    from receipt.models import Client
    from reporting.content import assemble
    from reporting.models import Report

    world = release_world(staff, receipt_data)
    Client.objects.filter(pk=receipt_data["project"].client_id).update(
        account_hold=True, account_hold_note="Synthetic hold note"
    )
    releaser, reports = world["releaser"], world["reports"]
    label = "Draft reports ready to release"
    report_list = reverse("reporting:report-list")

    def blockers(user, name):
        return assemble(Report.objects.get(pk=reports[name].pk), actor=user).blockers

    client.force_login(releaser)
    assert not blockers(releaser, "ok")
    assert queue(client.get(page_url("release")), label)["count"] == 1
    QCRequirement.objects.create(
        method=receipt_data["tests"][0].method, qc_type="lcs", min_per_batch=1
    )
    assert any(
        "Laboratory control sample: 1 required, 0 in batch" in b for b in blockers(releaser, "ok")
    )
    response = client.get(page_url("release"))
    item = queue(response, label)
    assert item["count"] == 0
    assert [part["count"] for part in item["parts"]] == [0, 0, 0]
    assert item["counts"]["hold"] == 0 and item["note"] == ""
    figures_match_lists(client, response, PAGE_FIGURES["release"])
    listed = client.get(report_list, {"attention": "ready", "actionable": "you"})
    assert listed.context["page_obj"].paginator.count == 0
    everything = client.get(report_list, {"attention": "ready"})
    assert {r.pk for r in everything.context["page_obj"]} == {r.pk for r in reports.values()}


def test_approved_tests_awaiting_a_report_were_never_issued_and_can_be_reported(
    client, staff, receipt_data, monkeypatch, figures_match_lists
):
    import reporting.services as report_services
    from analytical.models import PreservationRule
    from receipt.models import RequestedTest
    from reporting.content import assemble
    from reporting.services import create_report, release_report

    monkeypatch.setattr(report_services, "render_pdf", lambda snapshot, preview=False: b"%PDF-1.7")
    project = receipt_data["project"]
    definition = receipt_data["tests"][0]
    PreservationRule.objects.get_or_create(
        definition=definition,
        defaults={"temperature_mode": "not_required", "basis": "SYNTHETIC TEST."},
    )
    custodian = staff("aw-custodian", "custodian")
    analyst = staff("aw-analyst", "analyst")
    reviewer = staff("aw-reviewer", "reviewer")
    approver = staff("aw-approver", "approver")
    approver.user_permissions.add(release_permission())
    samples = {}
    for name in ("issued", "waiting", "rejected"):
        sample = receive_sample(
            actor=custodian, **{**receipt_data, "client_sample_id": f"AW-{name.upper()}"}
        )
        batch = submitted_batch(analyst, sample)
        svc.approve_result(
            actor=reviewer, revision_id=ResultRevision.objects.get(batch=batch).pk, note="x"
        )
        samples[name] = sample
    # Issue the first sample, then correct and independently approve its result again.
    report = create_report(
        actor=approver, project=project, title="Issued", samples=[samples["issued"]]
    )
    other_release = staff("aw-releaser", "approver")
    other_release.user_permissions.add(release_permission())
    release_report(
        actor=other_release,
        report_id=report.pk,
        expected_fingerprint=assemble(report, actor=other_release).fingerprint,
    )
    test = samples["issued"].requested_tests.get()
    corrected = svc.enter_result(
        actor=analyst,
        result_id=test.result.pk,
        supplied_text="0.0210",
        reporting_limit_applied="0.0050",
        dilution_factor="1",
        analysis_started_at=samples["issued"].received_at + timedelta(seconds=60),
        reason="Synthetic correction.",
    )
    svc.submit_result(actor=analyst, revision_id=corrected.pk)
    svc.approve_result(actor=reviewer, revision_id=corrected.pk, note="Synthetic re-review.")
    Sample.objects.filter(pk=samples["rejected"].pk).update(disposition="reject")

    client.force_login(approver)
    schedule = reverse("receipt:schedule")
    current = client.get(schedule, {"stage": "approved", "per_page": 100})
    assert {rt.sample.client_sample_id for rt in current.context["page_obj"]} == {
        "AW-ISSUED",  # its correction is approved again: the schedule reads the current revision
        "AW-WAITING",
        # a stage leaves out a rejected sample's work unless the disposition is chosen
    }
    rejected = client.get(schedule, {"stage": "approved", "disposition": "reject"})
    assert {rt.sample.client_sample_id for rt in rejected.context["page_obj"]} == {"AW-REJECTED"}
    never = client.get(schedule, {"stage": "approved", "issued": "never", "per_page": 100})
    assert {rt.sample.client_sample_id for rt in never.context["page_obj"]} == {"AW-WAITING"}
    response = client.get(page_url("release"))
    figures_match_lists(client, response, PAGE_FIGURES["release"])
    assert queue(response, "Approved tests awaiting a report")["count"] == 1
    bad = client.get(schedule, {"issued": "sometimes"})
    assert "issued" in bad.context["filter_form"].errors and not list(bad.context["page_obj"])
    assert RequestedTest.objects.count() == 3


def test_release_page_is_for_staff_accounts_that_hold_release_authority(client, staff):
    """Staff, and release authority by role bundle or direct grant. A role without the permission
    does not get it; an account with no staff role is refused every dashboard page, as it is
    every staff page, with or without the grant (the release POST is outside this page)."""
    from accounts.models import User

    analyst_with_grant = staff("ra-analyst", "analyst")
    analyst_with_grant.user_permissions.add(release_permission())
    approver_without = staff("ra-approver", "approver")
    roleless = User.objects.create_user("ra-roleless", "ra-roleless@example.invalid", "x")
    roleless.user_permissions.add(release_permission())
    release_url = page_url("release")

    client.force_login(analyst_with_grant)
    assert client.get(release_url).status_code == 200
    client.force_login(approver_without)
    assert client.get(release_url).status_code == 403
    assert client.get(reverse("dashboard")).context["dashboard"].key == "you"
    client.force_login(roleless)
    refusal = client.get(reverse("dashboard")).status_code
    assert refusal == 403
    for url in (release_url, page_url("bench"), reverse("reporting:report-list")):
        assert client.get(url).status_code == refusal, url


def test_release_page_needs_the_explicit_release_permission_the_release_service_checks(
    client, staff
):
    from django.core.exceptions import PermissionDenied

    from accounts.roles import require_release_authority

    approver_without = staff("rp-approver", "approver")  # the bundle role, permission removed
    granted_analyst = staff("rp-analyst", "analyst")  # a direct grant, no approver role
    granted_analyst.user_permissions.add(release_permission())
    admin = staff("rp-admin", "admin")

    def may_release(user):
        try:
            require_release_authority(user)
        except PermissionDenied:
            return False
        return True

    # The page agrees with the release POST's own check for each account.
    for user, expected in ((approver_without, False), (granted_analyst, True), (admin, False)):
        assert may_release(user) is expected, user.username
        client.force_login(user)
        assert (client.get(page_url("release")).status_code == 200) is expected, user.username
        keys = [p.key for p in dashboards.pages_for(dashboards.Context(user))]
        assert ("release" in keys) is expected, user.username
    # An approver without the permission still gets a page: their assigned records.
    client.force_login(approver_without)
    landing = client.get(reverse("dashboard"))
    assert landing.status_code == 200 and landing.context["dashboard"].key == "you"
    assert [tab["label"] for tab in landing.context["page_tabs"]] == ["Your work"]
    assert landing.wsgi_request.resolver_match.kwargs == {"page": "you"}
    assert {s["key"] for s in landing.context["sections"]} == {"assigned"}
    # The direct grant gets Release with the analyst's own page too.
    client.force_login(granted_analyst)
    tabs = client.get(reverse("dashboard")).context["page_tabs"]
    assert [tab["label"] for tab in tabs] == ["Bench", "Release"]


# ------------------------------------------------------------------ Clients and projects page


@pytest.fixture
def pm_flow(staff, receipt_data, monkeypatch):
    """Two project managers, each with a project of their own, and work in every state the page
    counts: submissions and draft quotes, outstanding tests overdue, due today, due within the week
    and with no target, and delivered orders (on time, late and with no target) against the first
    project manager's project and one delivered on time against the other's."""
    from receipt.models import Client, Project
    from reporting import services as report_services
    from reporting.services import create_report
    from reporting.tests.conftest import fake_pdf
    from reporting.tests.test_portal import release

    monkeypatch.setattr(report_services, "render_pdf", fake_pdf)
    custodian = staff("pf-custodian", "custodian")
    analyst = staff("pf-analyst", "analyst")
    reviewer = staff("pf-reviewer", "reviewer")
    approver = staff("pf-approver", "approver")
    approver.groups.get().permissions.add(release_permission())
    pm, other_pm = staff("pf-pm", "project_manager"), staff("pf-pm-other", "project_manager")
    mine = receipt_data["project"]
    Project.objects.filter(pk=mine.pk).update(project_manager=pm)
    other_client = Client.objects.create(name="Other Client")
    other = Project.objects.create(
        client=other_client, name="Other Project", project_manager=other_pm
    )
    from analytical.models import PreservationRule

    PreservationRule.objects.get_or_create(
        definition=receipt_data["tests"][0],
        defaults={
            "temperature_mode": "not_required",
            "basis": "SYNTHETIC TEST: no temperature requirement; not method guidance.",
        },
    )
    now = timezone.now()
    tonight = timezone.make_aware(datetime.combine(timezone.localdate(), time(23, 59, 59)))

    def receive(project, tag, due):
        sample = receive_sample(
            actor=custodian,
            **{**receipt_data, "project": project, "client_sample_id": tag},
        )
        Order.objects.filter(pk=sample.order_id).update(due_at=due)
        return sample

    def deliver(project, tag, due):
        sample = receive(project, tag, due)
        batch = submitted_batch(analyst, sample)
        svc.approve_result(
            actor=reviewer, revision_id=ResultRevision.objects.get(batch=batch).pk, note="Ok."
        )
        report = create_report(actor=approver, project=project, title=tag, samples=[sample])
        release(report, approver)
        return sample

    delivered = {
        "on_time": deliver(mine, "DL-ON", now + timedelta(days=2)),
        "late": deliver(mine, "DL-LATE", now - timedelta(days=1)),
        "none": deliver(mine, "DL-NONE", None),
        "other": deliver(other, "DL-OTHER", now + timedelta(days=2)),
    }
    outstanding = {
        "overdue": receive(mine, "OUT-OVER", now - timedelta(days=2)),
        "today": receive(mine, "OUT-TODAY", tonight),
        "week": receive(mine, "OUT-WEEK", now + timedelta(days=3)),
        "none": receive(mine, "OUT-NONE", None),
        "other": receive(other, "OUT-OTHER", now - timedelta(days=5)),
    }
    for project, number in ((mine, 1), (other, 2)):
        snapshot_of(
            Submission.objects.create(
                number=f"SUB-PM{number}",
                client=project.client,
                project=project,
                status=Submission.Status.SUBMITTED,
                coc_reference=f"PM-{number}",
                created_by=custodian,
                submitted_at=now - timedelta(hours=number),
            ),
            custodian,
        )
        Quote.objects.create(
            number=f"Q-PM{number}",
            client=project.client,
            project=project,
            title=f"Quote {number}",
            created_by=custodian,
        )
    return {
        "pm": pm,
        "other_pm": other_pm,
        "mine": mine,
        "other": other,
        "delivered": delivered,
        "outstanding": outstanding,
        "custodian": custodian,
    }


def figure_counts(client, user, scope=None):
    client.force_login(user)
    response = client.get(page_url("projects"), {"scope": scope} if scope else {})
    assert response.status_code == 200
    return response, counts(response)


def test_projects_page_opens_on_my_projects_and_switches_to_all(
    client, pm_flow, figures_match_lists
):
    mine_page, mine = figure_counts(client, pm_flow["pm"])
    assert [link["label"] for link in mine_page.context["scope_links"]] == [
        "My projects",
        "All projects",
    ]
    assert mine_page.context["scope_links"][0]["current"] is True
    figures = figures_match_lists(client, mine_page, PAGE_FIGURES["projects"])
    # Every figure of the page, but the Assigned to you ones (about the person, not the projects)
    # and the holding-time ones (the Worklist has no project manager and lists every test),
    # opens its list narrowed to the person's own projects.
    assert all(
        "manager=me" in figure["url"]
        for figure in figures
        if figure["label"] not in ASSIGNED and not figure["label"].startswith("Holding time")
    )
    assert mine["Client submissions awaiting a decision"] == 1
    assert mine["Draft quotes"] == 1
    assert mine["Tests past their delivery target"] == 1  # OUT-OVER, not the other project's
    assert mine["Tests due today"] == 1
    # Later today and in three days: the schedule's week runs from now, so later today counts.
    assert mine["Tests due within the next seven days"] == 2
    # Every order with received samples and no target, delivered or not (OUT-NONE and DL-NONE).
    assert mine["Orders with no delivery target"] == 2
    assert mine["Reported orders without an invoice"] == 3

    everyone_page, everyone = figure_counts(client, pm_flow["pm"], "all")
    assert everyone_page.context["scope_links"][1]["current"] is True
    figures_match_lists(client, everyone_page, PAGE_FIGURES["projects"])
    assert everyone["Client submissions awaiting a decision"] == 2
    assert everyone["Draft quotes"] == 2
    assert everyone["Tests past their delivery target"] == 2
    assert everyone["Reported orders without an invoice"] == 4
    assert all("manager=me" not in f["url"] for f in everyone_page.context["figures"])

    # The other project manager's own page counts their own project only.
    other_page, other = figure_counts(client, pm_flow["other_pm"])
    figures_match_lists(client, other_page, PAGE_FIGURES["projects"])
    assert other["Client submissions awaiting a decision"] == 1
    assert other["Tests past their delivery target"] == 1
    assert other["Reported orders without an invoice"] == 1


def test_a_project_manager_without_projects_sees_everything_and_no_switch(
    client, pm_flow, staff, figures_match_lists
):
    newcomer = staff("pf-newcomer", "project_manager")
    page, found = figure_counts(client, newcomer)
    assert page.context["scope_links"] == []
    figures_match_lists(client, page, PAGE_FIGURES["projects"])
    assert found["Client submissions awaiting a decision"] == 2
    forced, _ = figure_counts(client, newcomer, "mine")
    assert (
        counts(forced)["Client submissions awaiting a decision"] == 2
    )  # nothing of theirs to narrow to


def delivery_table(response):
    section = next(s for s in response.context["sections"] if s["key"] == "performance")
    return section, {row["title"]: row for row in section["table"]["rows"]}


def table_urls(table):
    """Every link of the comparison table with the count it states: [(label, count, url)]."""
    found = []
    for row in table["rows"]:
        for period in ("current", "previous"):
            cell = row[period]
            found.append((f"{row['title']} {period}", cell["numerator"], cell["numerator_url"]))
            if "denominator_url" in cell:
                found.append(
                    (
                        f"{row['title']} {period} counted",
                        cell["denominator"],
                        cell["denominator_url"],
                    )
                )
    return found


def test_on_time_delivery_compares_two_periods_and_every_number_opens_its_orders(client, pm_flow):
    client.force_login(pm_flow["pm"])
    response = client.get(page_url("projects"))
    section, rows = delivery_table(response)
    current = rows["On-time delivery"]["current"]
    assert (current["numerator"], current["denominator"], current["text"]) == (1, 2, "50.0%")
    previous = rows["On-time delivery"]["previous"]
    assert (previous["numerator"], previous["denominator"], previous["text"]) == (
        0,
        0,
        "No records",
    )
    assert rows["On-time delivery"]["change"] == "Not available"
    assert rows["Delivered late"]["current"]["numerator"] == 1
    assert rows["Delivered with no delivery target"]["current"]["numerator"] == 1
    assert rows["All delivered orders"]["current"]["numerator"] == 3
    # History is not waiting: the tier stays out of the page's total and its all-clear.
    tier = next(g for g in response.context["tiers"] if g["key"] == "performance")
    assert not tier["stations"] and tier["total"] == 0  # a table, no waiting queue to count
    for label, count, url in table_urls(section["table"]):
        listing = client.get(url)
        assert listing.status_code == 200 and not listing.context["filter_form"].errors, label
        assert listing.context["page_obj"].paginator.count == count, label
    on_time = client.get(current["numerator_url"])
    assert [o.pk for o in on_time.context["page_obj"]] == [pm_flow["delivered"]["on_time"].order_id]
    everyone = delivery_table(client.get(page_url("projects"), {"scope": "all"}))[1]
    assert everyone["All delivered orders"]["current"]["numerator"] == 4  # the other project joins


def test_the_comparison_table_leaves_the_all_clear_alone(client, staff):
    # A manager with nothing waiting and no delivery history still sees the table, and the page
    # still says nothing is waiting.
    client.force_login(staff("pf-quiet", "project_manager"))
    response = client.get(page_url("projects"))
    assert delivery_table(response)[1]["All delivered orders"]["current"]["numerator"] == 0
    assert response.context["queues_clear"] is True


def test_the_list_filters_of_clients_and_projects_refuse_malformed_values(client, pm_flow):
    client.force_login(pm_flow["pm"])
    for url, params in (
        ("receipt:order-list", {"manager": "everyone"}),
        ("receipt:order-list", {"work": "x"}),
        ("receipt:order-list", {"billing": "x"}),
        ("receipt:order-list", {"deadline": "x"}),
        ("receipt:order-list", {"delivered": "x"}),
        ("receipt:order-list", {"delivery": "late"}),  # a delivery kind needs a period
        ("receipt:order-list", {"delivered": "last90"}),
        ("receipt:schedule", {"manager": "x"}),
        ("reporting:report-list", {"manager": "x"}),
        ("commercial:quote-list", {"manager": "x"}),
        ("commercial:submission-list", {"manager": "x"}),
    ):
        response = client.get(reverse(url), params)
        assert response.status_code == 200, (url, params)
        assert response.context["page_obj"].paginator.count == 0, (url, params)
        assert response.context["filter_form"].errors, (url, params)


def test_most_urgent_orders_are_the_furthest_past_target_first(client, pm_flow):
    client.force_login(pm_flow["pm"])
    section = next(
        s for s in client.get(page_url("projects")).context["sections"] if s["key"] == "delivery"
    )
    table = section["table"]
    assert [row["reference"] for row in table["rows"]] == [
        pm_flow["outstanding"][name].order.coc_reference
        for name in ("overdue", "today", "week", "none")
    ]
    assert [row["state"] for row in table["rows"]] == ["Overdue", "Due today", "", "No target"]
    assert all(row["outstanding"] == 1 for row in table["rows"])
    assert "manager=me" in table["url"] and "work=outstanding" in table["url"]


def test_projects_page_refuses_accounts_without_the_role_and_clients(client, pm_flow, staff):
    for user in (staff("pf-analyst2", "analyst"), pm_flow["custodian"]):
        client.force_login(user)
        assert client.get(page_url("projects")).status_code == 403


def test_projects_page_is_within_the_query_bound(client, pm_flow):
    client.force_login(pm_flow["pm"])
    for scope in ("mine", "all"):
        url = page_url("projects")
        client.get(url, {"scope": scope})  # warm content-type and permission caches
        with CaptureQueriesContext(connection) as captured:
            response = client.get(url, {"scope": scope})
        assert response.status_code == 200
        assert not [s["key"] for s in response.context["sections"] if s["error"]]
        reads = [q["sql"] for q in captured if not q["sql"].startswith(("SAVEPOINT", "RELEASE"))]
        assert len(reads) <= 30, (scope, len(reads))


# ------------------------------------------------------------------------ client portal home

PORTAL_FIGURES = {
    "Submissions returned for changes",
    "Draft submissions not yet sent",
    "Samples in progress",
    "Samples in progress: past their delivery date",
    "Samples on hold",
    "Samples rejected at receipt",
    "Reports amended in the last 30 days",
}


@pytest.fixture
def portal_flow(monkeypatch):
    """Two clients with their own users and records: an amended report (client A) and an issued
    one (client B), samples in progress with and without a delivery date, a held and a rejected
    sample, and a draft and a returned submission each."""
    from reporting import services as report_services
    from reporting.tests.conftest import build_world, fake_pdf, make_sample, make_user
    from reporting.tests.test_portal import release

    monkeypatch.setattr(report_services, "render_pdf", fake_pdf)
    people = {
        "analyst": make_user("pa-analyst", "analyst"),
        "reviewer": make_user("pa-reviewer", "reviewer"),
        "approver": make_user("pa-approver", "reviewer", "approver", release=True),
        "pm": make_user("pa-pm", "project_manager"),
        "custodian": make_user("pa-custodian", "custodian"),
    }
    world = build_world(people)
    now = timezone.now()
    release(world["report_a"], people["approver"])
    release(world["report_b"], people["approver"])
    report = world["report_a"]
    report.refresh_from_db()
    report = report_services.update_report(
        actor=people["pm"],
        report_id=report.pk,
        expected_revision=report.revision,
        title="Outfall report, amended",
        samples=[world["sample_a"]],
        narrative="Amended narrative",
    )
    release(report, people["approver"], reason="Corrected the narrative")
    project_a, project_b = world["project_a"], world["sample_b"].order.project
    definition = world["definition"]
    samples = {}
    for key, project, tag, due, extra in (
        ("a_over", project_a, "PA-OVER", now - timedelta(days=2), {}),
        ("a_soon", project_a, "PA-SOON", now + timedelta(days=4), {}),
        ("a_none", project_a, "PA-NONE", None, {}),
        ("a_hold", project_a, "PA-HOLD", None, {"disposition": "hold"}),
        ("a_reject", project_a, "PA-REJECT", None, {"disposition": "reject"}),
        ("b_over", project_b, "PB-OVER", now - timedelta(days=9), {}),
        ("b_hold", project_b, "PB-HOLD", None, {"disposition": "hold"}),
    ):
        sample = make_sample(project, tag, [definition], people["custodian"], **extra)
        Order.objects.filter(pk=sample.order_id).update(due_at=due)
        samples[key] = sample
    for client_, project, number in (
        (world["client_a"], project_a, 1),
        (world["client_b"], project_b, 2),
    ):
        for status in (Submission.Status.DRAFT, Submission.Status.RETURNED):
            Submission.objects.create(
                number=f"SUB-P{number}{status[0].upper()}",
                client=client_,
                project=project,
                status=status,
                coc_reference=f"PORTAL-{number}-{status}",
                created_by=people["custodian"],
                submitted_at=now - timedelta(days=1),
            )
    return {**world, "samples": samples, "people": people}


def portal_counts(client, user):
    client.force_login(user)
    response = client.get(reverse("portal:home"))
    assert response.status_code == 200
    return response, counts(response)


def test_portal_home_figures_equal_their_lists(client, portal_flow, figures_match_lists):
    response, found = portal_counts(client, portal_flow["user_a"])
    figures_match_lists(client, response, PORTAL_FIGURES)
    assert found["Submissions returned for changes"] == 1
    assert found["Draft submissions not yet sent"] == 1
    # PA-OVER, PA-SOON and PA-NONE (the approved sample of the world is reported, not in progress).
    assert found["Samples in progress"] == 3
    assert found["Samples in progress: past their delivery date"] == 1
    assert found["Samples on hold"] == 1
    assert found["Samples rejected at receipt"] == 1
    assert found["Reports amended in the last 30 days"] == 1
    page = response.content.decode()
    assert "no delivery date yet" in page  # PA-NONE: said in words, not hidden
    rows = next(s for s in response.context["sections"] if s["key"] == "progress")["table"]["rows"]
    assert [row["reference"] for row in rows] == [
        portal_flow["samples"][name].order.coc_reference for name in ("a_over", "a_soon", "a_none")
    ]
    assert [row["samples"] for row in rows] == [1, 1, 1]


def test_portal_home_never_shows_or_counts_another_clients_records(
    client, portal_flow, figures_match_lists
):
    response_a, found_a = portal_counts(client, portal_flow["user_a"])
    response_b, found_b = portal_counts(client, portal_flow["user_b"])
    figures_match_lists(client, response_b, PORTAL_FIGURES)
    assert found_b["Samples in progress"] == 1  # PB-OVER only
    assert found_b["Samples in progress: past their delivery date"] == 1
    assert found_b["Samples on hold"] == 1 and found_b["Samples rejected at receipt"] == 0
    assert found_b["Reports amended in the last 30 days"] == 0  # B's report is version 1
    text_a, text_b = response_a.content.decode(), response_b.content.decode()
    for tag in ("PB-OVER", "PB-HOLD", "Reservoir report", "VR-B1"):
        assert tag not in text_a
    for tag in ("PA-OVER", "PA-SOON", "PA-HOLD", "PA-REJECT", "Outfall report", "VR-A1"):
        assert tag not in text_b
    # A list filter cannot reach another client's chain of custody or project.
    client.force_login(portal_flow["user_a"])
    other = portal_flow["samples"]["b_over"].order.coc_reference
    forged = client.get(reverse("portal:sample-list"), {"coc": other, "status": "open"})
    assert forged.context["page_obj"].paginator.count == 0
    mixed = client.get(reverse("portal:sample-list"), {"status": "open", "deadline": "overdue"})
    assert [s.lab_id for s in mixed.context["page_obj"]] == ["PA-OVER"]
    amended = client.get(reverse("portal:report-list"), {"amended": "recent"})
    assert [r.pk for r in amended.context["page_obj"]] == [portal_flow["report_a"].pk]


def test_portal_list_filters_refuse_malformed_values(client, portal_flow):
    client.force_login(portal_flow["user_a"])
    for name, params in (
        ("portal:sample-list", {"status": "nonsense"}),
        ("portal:sample-list", {"deadline": "soon"}),
        ("portal:report-list", {"amended": "yes"}),
        ("client_commercial:submission-list", {"status": "nonsense"}),
    ):
        response = client.get(reverse(name), params)
        assert response.status_code == 200, (name, params)
        assert response.context["page_obj"].paginator.count == 0, (name, params)
        assert response.context["filter_form"].errors, (name, params)


def test_portal_home_is_refused_to_staff_and_within_the_query_bound(client, portal_flow):
    client.force_login(portal_flow["people"]["pm"])
    assert client.get(reverse("portal:home")).status_code == 403
    client.force_login(portal_flow["user_a"])
    url = reverse("portal:home")
    client.get(url)
    with CaptureQueriesContext(connection) as captured:
        response = client.get(url)
    assert not [s["key"] for s in response.context["sections"] if s["error"]]
    reads = [q["sql"] for q in captured if not q["sql"].startswith(("SAVEPOINT", "RELEASE"))]
    assert len(reads) <= 30, len(reads)


# ------------------------------------------------ portal home: rows, search, progress cost


def table_of(response):
    return next(s["table"] for s in response.context["sections"] if s.get("table"))


def test_each_nearest_delivery_row_opens_its_own_order_even_when_references_match(
    client, portal_flow
):
    reference = "COC+X & RH#8"
    first, second = portal_flow["samples"]["a_over"], portal_flow["samples"]["a_soon"]
    Order.objects.filter(pk__in=[first.order_id, second.order_id]).update(coc_reference=reference)
    client.force_login(portal_flow["user_a"])
    rows = [r for r in table_of(client.get(reverse("portal:home")))["rows"] if r["reference"]]
    rows = [row for row in rows if row["reference"] == reference]
    assert len(rows) == 2 and rows[0]["url"] != rows[1]["url"]
    opened = []
    for row in rows:
        listing = client.get(row["url"])
        assert listing.status_code == 200 and not listing.context["filter_form"].errors
        assert listing.context["page_obj"].paginator.count == row["samples"] == 1
        opened.append({s.lab_id for s in listing.context["page_obj"]})
    assert opened[0].isdisjoint(opened[1]) and set().union(*opened) == {
        first.lab_id,
        second.lab_id,
    }
    # The reference search stays, and a reference with punctuation survives the query string.
    both = client.get(reverse("portal:sample-list"), {"status": "open", "coc": reference})
    assert both.context["page_obj"].paginator.count == 2


def test_the_order_filter_refuses_another_clients_order_and_malformed_ids(client, portal_flow):
    client.force_login(portal_flow["user_a"])
    foreign = portal_flow["samples"]["b_over"].order_id
    for value in (str(foreign), "not-an-id", "1", "' or 1=1", ""):
        response = client.get(reverse("portal:sample-list"), {"order": value, "status": "open"})
        assert response.status_code == 200, value
        if value:
            assert response.context["filter_form"].errors, value
            assert response.context["page_obj"].paginator.count == 0, value
        else:
            assert response.context["page_obj"].paginator.count == 3  # the client's open samples


def test_report_number_is_ascii_digits_of_bounded_length_and_nothing_else_reaches_int():
    from reporting.queries import report_number

    assert report_number("17") == 17 and report_number("rpt-000017") == 17
    assert report_number("1000000000") == 10**9  # a ten-digit report number is found
    assert report_number(f"RPT-{2**63 - 1}") == 2**63 - 1
    for text in ("²", "RPT-²", "１２", str(2**63), "9" * 40, "0", "", "1 2", "-3", "1e3"):
        assert report_number(text) is None, text


def test_report_searches_do_not_fail_on_digit_like_text(client, portal_flow):
    text = ("²", "RPT-²", "１２", "9" * 40, "٣")
    client.force_login(portal_flow["user_a"])
    for q in text:
        response = client.get(reverse("portal:report-list"), {"q": q, "amended": "recent"})
        assert response.status_code == 200, q
    number = portal_flow["report_a"].pk
    found = client.get(reverse("portal:report-list"), {"q": f"RPT-{number:06d}"})
    assert [r.pk for r in found.context["page_obj"]] == [number]
    client.force_login(portal_flow["people"]["pm"])
    for q in text:
        assert client.get(reverse("reporting:report-list"), {"q": q}).status_code == 200, q


def explain_loops(sql):
    """The largest number of times a plain (not hashed) SubPlan of `sql` is run, by EXPLAIN
    ANALYZE."""
    import json

    with connection.cursor() as cursor:
        cursor.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + sql)
        plan = cursor.fetchone()[0]
    plan = json.loads(plan) if isinstance(plan, str) else plan
    worst = 0

    def walk(node):
        nonlocal worst
        if node.get("Parent Relationship") == "SubPlan" and not node.get(
            "Subplan Name", ""
        ).startswith("hashed"):
            worst = max(worst, node.get("Actual Loops", 1))
        for child in node.get("Plans", []):
            walk(child)

    walk(plan[0]["Plan"])
    return worst


def test_portal_progress_cost_does_not_grow_with_the_samples(client, portal_flow):
    from reporting import portal_home
    from reporting.tests.conftest import make_sample

    user = portal_flow["user_a"]

    def measure():
        ctx = dashboards.Context(user)
        with CaptureQueriesContext(connection) as captured:
            portal_home.samples_in_progress(ctx)
            client.force_login(user)
            client.get(reverse("portal:sample-list"), {"status": "open"})
        sql = [q["sql"] for q in captured if q["sql"].startswith("SELECT")]
        # The counts and groups decide the cost; the rows of a page (at most its size) may each
        # read their own status.
        counted = [
            q
            for q in sql
            if "COUNT(" in q and '"receipt_sample"' in q and '"receipt_sample"."lab_id"' not in q
        ]
        assert counted
        return len(sql), max(explain_loops(q) for q in counted)

    measure()  # warm content-type and permission caches
    few = measure()
    project = portal_flow["project_a"]
    for i in range(12):
        make_sample(
            project, f"PA-MORE-{i}", [portal_flow["definition"]], portal_flow["people"]["custodian"]
        )
    many = measure()
    assert many[0] == few[0], (few, many)
    # No subquery is repeated for each sample: the part of the plan that was run once per sample
    # for the status of every sample no longer exists.
    assert many[1] <= 1, (few, many)


# ------------------------------------------------------ Clients and projects: acting figures


def test_submissions_awaiting_a_decision_are_the_submitted_ones_and_name_the_inactive(
    client, pm_flow
):
    """Every Submitted submission with a version to review waits for a decision (accept or
    return). Those on an inactive project or client are a part, with a note; they stay in the
    Submitted list; Accept refuses them, Return does not."""
    from django.core.exceptions import ValidationError

    from commercial import submissions
    from receipt.models import Client, Project

    pm = pm_flow["pm"]
    mine = pm_flow["mine"]
    submission = Submission.objects.get(number="SUB-PM1")
    label = "Client submissions awaiting a decision"

    def figure():
        client.force_login(pm)
        response = client.get(page_url("projects"))
        found = next(f for f in response.context["figures"] if f["label"] == label)
        part = next(f for f in response.context["figures"] if f["label"].startswith(label + ": "))
        for item in (found, part):
            listing = client.get(item["url"])
            assert listing.context["page_obj"].paginator.count == item["count"], item["label"]
        return found["count"], part["count"], queue(response, label)["note"]

    assert figure() == (1, 0, "")
    for model, pk, field in ((Project, mine.pk, "project"), (Client, mine.client_id, "client")):
        model.objects.filter(pk=pk).update(is_active=False)
        count, inactive, note = figure()
        assert (count, inactive) == (1, 1), field  # still awaiting a decision
        assert "on an inactive project or client" in note, field
        with pytest.raises(ValidationError, match="inactive"):
            submissions.accept_submission(actor=pm, submission_id=submission.pk, snapshot_number=1)
        # The ordinary Submitted list keeps it, and the list of the inactive ones names it.
        submitted = client.get(
            reverse("commercial:submission-list"), {"status": "submitted", "manager": "me"}
        )
        inactive_list = client.get(
            reverse("commercial:submission-list"),
            {"status": "submitted", "manager": "me", "inactive": "yes"},
        )
        assert submitted.context["page_obj"].paginator.count == 1
        assert inactive_list.context["page_obj"].paginator.count == 1
        model.objects.filter(pk=pk).update(is_active=True)
    assert figure() == (1, 0, "")
    assert (
        submissions.accept_submission(
            actor=pm, submission_id=submission.pk, snapshot_number=1
        ).status
        == Submission.Status.ACCEPTED
    )


def test_a_submission_may_be_returned_while_its_project_is_inactive(client, pm_flow):
    from commercial import submissions
    from receipt.models import Project

    pm = pm_flow["pm"]
    Project.objects.filter(pk=pm_flow["mine"].pk).update(is_active=False)
    submission = Submission.objects.get(number="SUB-PM1")
    returned = submissions.return_submission(
        actor=pm, submission_id=submission.pk, snapshot_number=1, reason="Please correct it."
    )
    assert returned.status == Submission.Status.RETURNED


def test_the_billing_backlog_says_which_orders_cannot_be_invoiced_yet(
    client, pm_flow, receipt_data
):
    from django.core.exceptions import ValidationError

    from commercial import invoices, pricing

    pm = pm_flow["pm"]

    def backlog():
        client.force_login(pm)
        response = client.get(page_url("projects"))
        figure = next(
            f
            for f in response.context["figures"]
            if f["label"] == "Reported orders without an invoice"
        )
        part = next(
            f
            for f in response.context["figures"]
            if f["label"] == "Reported orders without an invoice: cannot be invoiced yet"
        )
        for item in (figure, part):
            assert client.get(item["url"]).context["page_obj"].paginator.count == item["count"]
        return figure["count"], part["count"]

    total, blocked = backlog()
    assert total == 3 and blocked == 3  # no price list yet: nothing can be invoiced
    note = queue(client.get(page_url("projects")), "Reported orders without an invoice")["note"]
    assert "no active price list prices every test" in note
    order = Order.objects.get(pk=pm_flow["delivered"]["on_time"].order_id)
    with pytest.raises(ValidationError):
        invoices.create_invoice_draft(
            actor=pm,
            order_id=order.pk,
            expected_source_state=invoices.source_state(order),
            price_list_id=None,
            quote_version_id=None,
        )
    pricing.save_price_list(
        actor=pm,
        name="Standard",
        prices={definition.pk: Decimal("10.00") for definition in receipt_data["tests"]},
    )
    assert backlog() == (3, 0)
    # The note names what blocks, and appears only while something is blocked.
    assert (
        queue(client.get(page_url("projects")), "Reported orders without an invoice")["note"] == ""
    )


def test_a_project_manager_account_keeps_a_direct_link_to_its_holding_time_list(
    client, pm_flow, work
):
    client.force_login(pm_flow["pm"])
    response = client.get(page_url("projects"))
    holding = next(
        f for f in response.context["figures"] if f["label"] == "Holding time at risk or expired"
    )
    assert holding["url"].startswith(reverse("analytical:batch-worklist"))
    assert "holding=at_risk" in holding["url"]
    listing = client.get(holding["url"])
    assert listing.status_code == 200
    assert listing.context["page_obj"].paginator.count == holding["count"]
    # The help names only pages this role can open for the queues that left the page.
    import json
    from pathlib import Path

    help_text = Path("docs/pages/core/dashboard-projects.json").read_text()
    json.loads(help_text)
    assert "Bench, Receipt and Laboratory" not in help_text


# --------------------------------------------------------------------------------- Laboratory


@pytest.fixture
def laboratory_world(staff, bench):
    """The Bench data plus what the Laboratory page adds: an overdue nonconformance, expired
    training, and certificates around the sixty-day boundary."""
    from core.models import Lab, LabCertificate
    from laboratory import nonconformance
    from laboratory.models import TrainingRecord

    Lab.objects.get_or_create(pk=1, defaults={"name": "Example Environmental Lab"})
    today = timezone.localdate()
    analyst = staff("lab-world-analyst", "analyst")
    nonconformance.open_nonconformance(
        actor=analyst,
        title="Synthetic overdue",
        description="Synthetic.",
        severity="minor",
        discovered_on=today - timedelta(days=10),
        due_on=today - timedelta(days=2),
    )
    nonconformance.open_nonconformance(
        actor=analyst,
        title="Synthetic not due",
        description="Synthetic.",
        severity="minor",
        discovered_on=today - timedelta(days=1),
        due_on=today + timedelta(days=9),
    )
    TrainingRecord.objects.create(
        staff=analyst,
        record_type="training",
        title="Synthetic expired training",
        completed_on=today - timedelta(days=400),
        effective_on=today - timedelta(days=400),
        expires_on=today - timedelta(days=1),
        reviewed_by=staff("lab-world-lead", "reviewer"),
        reviewed_on=today - timedelta(days=400),
        recorded_by=analyst,
    )
    for number, (days, printed) in enumerate(
        [(-1, True), (0, False), (60, False), (61, False), (None, False), (-30, False)]
    ):
        LabCertificate.objects.create(
            authority="Synthetic authority",
            number=f"SYN-{number}",
            valid_until=None if days is None else today + timedelta(days=days),
            show_on_reports=printed,
        )
    return {"today": today}


def test_the_laboratory_page_figures_equal_their_lists_with_work_in_every_section(
    client, staff, laboratory_world, figures_match_lists
):
    client.force_login(staff("lab-page-admin", "admin"))
    response = client.get(page_url("laboratory"))
    figures = figures_match_lists(client, response, PAGE_FIGURES["laboratory"])
    by_label = {figure["label"]: figure["count"] for figure in figures}
    # The bars share one scale. A late test is part of its stage, never added on top.
    stages = [queue(response, label) for label in STAGE_LABELS]
    scale = max(stage["count"] for stage in stages)
    html = response.content.decode()
    bars = html.split('<span class="vr-stage-bar" aria-hidden="true">')[1:]
    assert len(bars) == len(stages)
    for stage, bar in zip(stages, bars, strict=True):
        marks = bar.split("</span>", 1)[0]
        late = stage["parts"][0]["count"]
        assert f'<progress max="{scale}" value="{stage["count"]}">' in marks
        assert marks.count("<progress ") == (2 if late else 1)
        if late:
            assert f'<progress max="{scale}" value="{late}">' in marks
    assert by_label["Nonconformances overdue"] == 1  # the one not yet due is not counted
    assert by_label["Staff training records expired or expiring within 30 days"] >= 1
    # Expired yesterday, ending today, ending in sixty days and long expired: four. Sixty-one days
    # out and no end date are not flagged.
    assert by_label["Laboratory certificates expired or ending within 60 days"] == 4
    certificates = queue(response, "Laboratory certificates expired or ending within 60 days")
    assert "1 marked for printing is expired and left off new reports." in certificates["note"]
    # Every section holds something to look at.
    assert all(
        section["total"] or section["key"] == "performance"
        for section in response.context["sections"]
        if section["key"] != "assigned"
    )


def test_storage_temperature_figure_matches_equipment_list_and_shows_latest_reading(
    client, staff, figures_match_lists
):
    from laboratory.models import Equipment
    from laboratory.storage_temperatures import record_reading

    admin = staff("storage-dashboard-admin", "admin")
    analyst = staff("storage-dashboard-analyst", "analyst")
    now = timezone.now()

    def unit(asset_id, **fields):
        return Equipment.objects.create(
            asset_id=asset_id,
            name="Synthetic refrigerator",
            location="Sample storage",
            created_by=admin,
            **(
                {"storage_temperature_min": Decimal("0"), "storage_temperature_max": Decimal("6")}
                | fields
            ),
        )

    def reading(asset, value, *, days_ago=1, **fields):
        return record_reading(
            actor=analyst,
            equipment_id=asset.pk,
            reading_text=value,
            thermometer_name="Synthetic thermometer",
            observed_at=now - timedelta(days=days_ago),
            **fields,
        )

    hot = unit("SYN-FRIDGE-01")
    latest = reading(hot, "7.1")
    reading(hot, "4.0", days_ago=2)  # Later entry of an older observation.
    corrected = unit("SYN-FRIDGE-02")
    replaced = reading(corrected, "8.2")
    reading(corrected, "6.0", corrects_id=replaced.pk, reason="Transcription corrected")
    retired = unit("SYN-FRIDGE-03")
    reading(retired, "7.7")
    Equipment.objects.filter(pk=retired.pk).update(status=Equipment.Status.RETIRED)
    unit("SYN-FRIDGE-04", storage_temperature_min=None, storage_temperature_max=None)
    for index in range(5, 8):
        unit(f"SYN-FRIDGE-{index:02}")
    outside_preview = unit("SYN-FRIDGE-08")
    older = reading(outside_preview, "8.0", days_ago=3)

    client.force_login(admin)
    response = client.get(page_url("laboratory"))
    figures_match_lists(client, response, PAGE_FIGURES["laboratory"])
    issue = queue(response, "Storage units with a reading out of range")
    assert issue["count"] == 2
    assert issue["oldest_at"] == older.observed_at
    alert_list = client.get(issue["url"])
    assert [asset.pk for asset in alert_list.context["page_obj"]] == [hot.pk, outside_preview.pk]
    assert b"Last temperature reading" in alert_list.content
    assert b"Out of range" in alert_list.content

    records = next(
        section for section in response.context["sections"] if section["key"] == "records"
    )
    table = records["table"]
    monitoring = client.get(table["url"])
    assert len(table["rows"]) == 5
    assert monitoring.context["page_obj"].paginator.count == 6
    assert [asset["last_temperature_outside"] for asset in table["rows"][:2]] == [True, False]
    assert table["rows"][0]["last_temperature_at"] == latest.observed_at
    assert b"No readings" in response.content
    assert b"All monitored storage units" in response.content

    equipment_list = reverse("laboratory:equipment-list")
    malformed = client.get(equipment_list, {"temperature_state": "invalid"})
    assert "temperature_state" in malformed.context["filter_form"].errors
    assert not malformed.context["page_obj"]
    client.force_login(analyst)
    assert client.get(page_url("laboratory")).status_code == 403
    assert client.get(issue["url"]).status_code == 200


def test_each_stage_leaves_out_rejected_samples_and_the_stage_figures_sum_to_outstanding_work(
    client, staff, laboratory_world, figures_match_lists
):
    admin = staff("lab-stage-admin", "admin")
    client.force_login(admin)
    stages = [
        figure
        for figure in client.get(page_url("laboratory")).context["figures"]
        if figure["label"] in STAGE_LABELS
    ]
    assert len(stages) == len(STAGE_LABELS)
    outstanding = client.get(reverse("receipt:schedule"), {"per_page": 100})
    assert (
        sum(figure["count"] for figure in stages) == outstanding.context["page_obj"].paginator.count
    )
    rejected = Sample.objects.filter(disposition="reject")
    assert rejected.exists()  # the Bench data holds a rejected sample
    for figure in stages:
        listed = client.get(figure["url"], {"per_page": 100})
        assert not [rt for rt in listed.context["page_obj"] if rt.sample.disposition == "reject"]


def test_the_certificate_filter_on_the_profile_and_its_invalid_state(
    client, staff, laboratory_world
):
    client.force_login(staff("lab-profile-admin", "admin"))
    url = reverse("lab-profile")
    everything = client.get(url)
    flagged = client.get(url, {"state": "attention"})
    assert len(everything.context["certificates"]) == 6
    assert {row.number for row in flagged.context["certificates"]} == {
        "SYN-0",
        "SYN-1",
        "SYN-2",
        "SYN-5",
    }
    bad = client.get(url, {"state": "everything"})
    assert bad.status_code == 200 and bad.context["certificates"] == []
    assert b"not recognised" in bad.content


def test_the_laboratory_page_and_its_report_are_refused_to_every_other_account(
    client, staff, laboratory_world
):
    from accounts.models import User

    for role in ("analyst", "custodian", "reviewer", "approver", "project_manager"):
        client.force_login(staff(f"lab-no-{role}", role))
        assert client.get(page_url("laboratory")).status_code == 403, role
        assert client.get(reverse("laboratory-performance")).status_code == 403, role
    outsider = User.objects.create_user("lab-client", "lab-client@example.invalid", "x-pass-729!")
    from receipt.models import Client as ClientRecord

    outsider.client = ClientRecord.objects.first()
    outsider.save()
    client.force_login(outsider)
    assert client.get(page_url("laboratory")).status_code == 403
    assert client.get(reverse("laboratory-performance")).status_code == 403


def test_the_stage_figures_cost_one_query(client, staff, laboratory_world):
    admin = staff("lab-stage-queries", "admin")
    ctx = dashboards.Context(admin)
    with CaptureQueriesContext(connection) as captured:
        found = dashboard_figures.work_in_house(ctx)
    assert len(found["queues"]) == len(STAGE_LABELS) and len(captured) == 1


def test_the_laboratory_performance_figure_is_last_months_orders_delivered_on_time(client, staff):
    admin = staff("lab-last-month", "admin")
    client.force_login(admin)
    response = client.get(page_url("laboratory"))
    figure = queue(response, LAST_MONTH)
    assert figure["count"] == 0 and "No order was delivered" in figure["note"]
    assert [link["url"] for link in response.context["sections"][-2]["links"]] == [
        reverse("laboratory-performance")
    ]
