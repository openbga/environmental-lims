from datetime import timedelta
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
from receipt.models import Order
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
    Submission.objects.create(
        client=project.client,
        project=project,
        status=Submission.Status.SUBMITTED,
        coc_reference="SUB-COC",
        created_by=custodian,
        submitted_at=timezone.now() - timedelta(hours=3),
    )
    Quote.objects.create(
        client=project.client, project=project, title="Synthetic quote", created_by=custodian
    )
    return {"held": held, "late": late}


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
    "receipt": {*INTAKE, "Tests past their delivery target", *HOLDING, *ASSIGNED},
    "review": {
        "Batches awaiting technical review",
        "External source results awaiting review",
        *EQUIPMENT,
        *ASSIGNED,
    },
    "release": {*REPORTS, *ASSIGNED},
    "projects": {
        *INTAKE,
        "Draft quotes",
        *REPORTS,
        "Tests past their delivery target",
        *HOLDING,
        *ASSIGNED,
    },
    "laboratory": {*EQUIPMENT, *ASSIGNED},
}
BENCH_FIGURES = PAGE_FIGURES["bench"]


def test_every_role_keeps_every_queue_the_single_page_gave_it(client, staff, work):
    """Pages not yet built carry their role's queues over; no role loses one."""
    for role, wanted in OLD_QUEUES.items():
        assert wanted | ASSIGNED <= all_labels(client, staff(f"keeps-{role}", role)), role
    approver = staff("keeps-approver", "approver")
    approver.groups.get().permissions.add(
        Permission.objects.get(codename="authorize_release", content_type__app_label="accounts")
    )
    assert {"Draft reports", "Issued reports with changed results"} | ASSIGNED <= all_labels(
        client, approver
    )
    admin = all_labels(client, staff("keeps-admin", "admin"))
    assert set().union(*OLD_QUEUES.values()) | ASSIGNED <= admin


def test_pages_hold_only_the_queues_of_their_role(client, staff, work):
    client.force_login(staff("scope-custodian", "custodian"))
    shown = set(labels(client.get(page_url("receipt"))))
    assert shown == OLD_QUEUES["custodian"] | ASSIGNED
    assert client.get(page_url("bench")).status_code == 403
    assert client.get(page_url("projects")).status_code == 403
    client.force_login(staff("scope-analyst", "analyst"))
    shown = set(labels(client.get(page_url("bench"))))
    assert not shown & {"Draft quotes", "Draft reports", "Batches awaiting technical review"}
    assert b"Recently received" not in client.get(page_url("bench")).content
    client.force_login(staff("scope-pm", "project_manager"))
    shown = set(labels(client.get(page_url("projects"))))
    assert {"Draft quotes", "Draft reports"} <= shown
    assert not shown & {"Tests not yet in a batch", "Batches awaiting technical review"}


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
    assert keys == ["bench", "receipt", "review", "projects", "laboratory"]  # no release power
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

    monkeypatch.setattr(dashboard_figures, "equipment_overdue", broken)
    response = client.get(page)
    assert response.context["queues_clear"] is False
    assert b"Nothing is waiting for you right now." not in response.content
    assert b"This section could not be calculated." in response.content
    with pytest.raises(AssertionError, match="could not be calculated"):
        figures_match_lists(client, response, PAGE_FIGURES["laboratory"])
    # The one deliberate exception, and only for the figures of the sections that survived.
    figures_match_lists(client, response, PAGE_FIGURES["laboratory"] - EQUIPMENT, allow_errors=True)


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
    everyone.groups.add(staff("bound-approver", "approver").groups.get())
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
        assert (b"vr-sidenav" in index.content) == (user.client_id is None)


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
