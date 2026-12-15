"""QC limit versions: a version adopted from a control chart takes effect at its effective time
and leaves earlier QC alone; the configuration form and the import change the version in force
and keep the release gate (analytical.eligibility.release_blockers)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, transaction
from django.db.models import ProtectedError
from django.urls import reverse
from django.utils import timezone

from analytical import charts, limit_versions, selectors
from analytical import services as svc
from analytical.eligibility import release_blockers
from analytical.models import QCLimit, QCLimitVersion, QCMeasurement
from analytical.qc import (
    BatchQC,
    LimitTimeline,
    LimitVersion,
    evaluate_measurement,
    evaluate_stored,
    measurement_issue_key,
)
from core.models import AuditEvent

from .test_charts import lcs_history
from .test_preparation import aliquot, prep_world
from .test_workflow import entered, prepared, start

pytestmark = pytest.mark.django_db
D = Decimal


def lead_limit(config):
    return QCLimit.objects.get(definition=config["defs"]["Lead"], qc_type="lcs")


def token(limit):
    return limit_versions.state_token(limit_versions.timeline_of(limit), timezone.now())


def adopt(config, admin, lower="95", upper="105", **kwargs):
    """Adopt Lead LCS recovery limits from every plotted point, effective now unless given."""
    limit = lead_limit(config)
    points = charts.build_series(limit.definition, "lcs", "recovery", 0).points
    values = {
        "actor": admin,
        "limit_id": limit.pk,
        "lower": D(lower) if lower else None,
        "upper": D(upper) if upper else None,
        "reason": "Synthetic: limits recalculated from the chart.",
        "effective_at": None,
        "measurement_ids": [p.measurement_id for p in points],
        "suspect_ids": [],
        "expected_state": token(limit),
        **kwargs,
    }
    return limit_versions.adopt(**values)


def lcs(config, analyst, text, *, at=None, batch=None):
    """One more Lead LCS (spike 10) in a new batch, analyzed at `at` (default: now)."""
    batch = batch or svc.create_batch(actor=analyst, method=config["method"], matrix="water")
    sample = svc.add_qc_sample(actor=analyst, batch_id=batch.pk, qc_type="lcs", label="LCS-N")
    return svc.record_qc_measurement(
        actor=analyst,
        qc_sample_id=sample.pk,
        definition_id=config["defs"]["Lead"].pk,
        observed_text=text,
        spike_value="10",
        reporting_limit_applied="0.005",
        analysis_started_at=at or timezone.now(),
    )


def judged(measurement):
    """(status, limit version, lower, upper) of a stored measurement's recovery."""
    measure = evaluate_stored(measurement).measures[0]
    return measure.status, measure.limit_version, measure.lower, measure.upper


# ------------------------------------------------------------- which version judges a measurement


def test_adopted_version_judges_qc_from_its_effective_time_and_leaves_earlier_qc(
    config, analyst, admin_user
):
    lcs_history(config, analyst, ["9.0", "9.1", "10.0", "10.1"])  # recoveries 90 to 101
    earlier = list(QCMeasurement.objects.order_by("pk"))
    before = [(judged(m), evaluate_stored(m).as_json()) for m in earlier]
    assert all(status == ("pass", 1, D("80"), D("120")) for status, _ in before)
    version = adopt(config, admin_user)  # 95 to 105: the 90 and 91 recoveries would fail
    assert (version.number, version.effective_at) == (2, version.adopted_at)
    # QC analyzed before the effective time keeps its version and its evaluation, byte for byte
    assert [(judged(m), evaluate_stored(m).as_json()) for m in earlier] == before
    # QC analyzed from the effective time is judged against the new version
    after = lcs(config, analyst, "9.0")  # 90%: passes 80-120, fails 95-105
    assert judged(after) == ("fail", 2, D("95"), D("105"))
    assert "version 2" in evaluate_stored(after).limits_used
    # entered after the adoption with an earlier analysis start: the earlier version
    late = lcs(config, analyst, "9.0", at=version.effective_at - timedelta(minutes=5))
    assert late.pk > after.pk and judged(late) == ("pass", 1, D("80"), D("120"))
    # the row that was in force from the start is untouched
    limit = lead_limit(config)
    assert (limit.lower, limit.upper, limit.is_active) == (D("80"), D("120"), True)


def test_adoption_creates_no_hold_and_keeps_a_recorded_disposition(
    config, analyst, reviewer, admin_user
):
    from .test_integrity import lcs_key

    batch, rev = prepared(config, analyst, lcs="7.9")  # 79%: fails 80-120
    lead = config["defs"]["Lead"]
    key = lcs_key(batch, lead)
    svc.record_corrective_action(
        actor=reviewer,
        batch_id=batch.pk,
        target_key=key,
        disposition="accept_qualified",
        note="Accepted at 80-120",
    )
    copper = lcs_key(batch, config["defs"]["Copper"])
    svc.record_corrective_action(
        actor=reviewer,
        batch_id=batch.pk,
        target_key=copper,
        disposition="accept_qualified",
        note="Accepted at 80-120",
    )
    approved = svc.approve_result(actor=reviewer, revision_id=rev.pk)
    lcs_history(config, analyst, ["10.0", "10.1"])
    assert release_blockers(approved) == []
    findings = selectors.qc_findings()
    adopt(config, admin_user, lower="99", upper="102")  # narrower: the 79% LCS is further out
    issues = [i for i in BatchQC.load(batch).issues(lead) if i.key.startswith("m:")]
    assert [(i.key, i.resolved) for i in issues] == [(key, True)]  # same finding, still accepted
    assert release_blockers(approved) == []  # no new hold on the approved result
    assert selectors.qc_findings() == findings  # dashboards read the same evaluations


def test_changing_the_version_in_force_holds_approved_results_it_covers_and_no_others(
    config, analyst, reviewer, admin_user
):
    old_batch, old_rev = prepared(config, analyst)  # LCS 100%, analyzed an hour ago
    old_approved = svc.approve_result(actor=reviewer, revision_id=old_rev.pk)
    lcs_history(config, analyst, ["10.0", "10.1"])
    adopt(config, admin_user, lower="90", upper="110")
    # a batch analyzed after the adoption: its LCS (97%) passes version 2 and is approved
    batch = start(config, analyst, samples=config["samples"][1:])
    now = timezone.now()
    lead = config["defs"]["Lead"]
    blank = svc.add_qc_sample(
        actor=analyst, batch_id=batch.pk, qc_type="method_blank", label="MB-2"
    )
    for definition in config["defs"].values():
        svc.record_qc_measurement(
            actor=analyst,
            qc_sample_id=blank.pk,
            definition_id=definition.pk,
            observed_text="ND",
            reporting_limit_applied=str(definition.reporting_limit),
            analysis_started_at=now,
        )
    control = svc.add_qc_sample(actor=analyst, batch_id=batch.pk, qc_type="lcs", label="LCS-2")
    for definition in config["defs"].values():
        svc.record_qc_measurement(
            actor=analyst,
            qc_sample_id=control.pk,
            definition_id=definition.pk,
            observed_text="9.7",
            spike_value="10",
            reporting_limit_applied="0.005",
            analysis_started_at=now,
        )
    rev = entered(config, analyst, batch, analysis_started_at=now)
    svc.submit_result(actor=analyst, revision_id=rev.pk)
    approved = svc.approve_result(actor=reviewer, revision_id=rev.pk)
    used = {m["qc_type"]: m["limit_versions"] for m in approved.qc_evidence["measurements"]}
    assert used == {"method_blank": {"value": 1}, "lcs": {"recovery": 2}}
    assert release_blockers(approved) == []
    # the administrator corrects a bound of the version in force on the configuration form
    limit = limit_versions.show(lead_limit(config))
    assert (limit.lower, limit.shown_version.number) == (D("90"), 2)
    limit.lower = D("98")
    svc.save_config(actor=admin_user, instance=limit, reason="Synthetic: bound corrected.")
    held = release_blockers(approved)
    assert [h.code for h in held] == ["qc_hold"] and "98 to 110" in held[0].message
    assert release_blockers(old_approved) == []  # analyzed before the adoption: version 1
    row = lead_limit(config)
    assert (row.lower, row.upper) == (D("80"), D("120"))  # version 1 was not changed
    assert QCLimitVersion.objects.get().lower == D("98")
    event = AuditEvent.objects.filter(action="config.qclimit.updated").latest("pk")
    assert (event.before["version"], event.after["version"]) == (2, 2)
    assert (D(event.before["lower"]), D(event.after["lower"])) == (D("90"), D("98"))
    # a reviewer's corrective action lifts the hold, as before limits had versions
    key = next(i.key for i in BatchQC.load(batch).issues(lead) if i.blocking)
    svc.record_corrective_action(
        actor=reviewer,
        batch_id=batch.pk,
        target_key=key,
        disposition="accept_qualified",
        note="Accepted after the bound correction",
    )
    assert release_blockers(approved) == []


def test_switching_the_version_in_force_off_leaves_its_qc_not_evaluated(
    config, analyst, admin_user
):
    lcs_history(config, analyst, ["10.0", "10.1"])
    earlier = QCMeasurement.objects.first()
    adopt(config, admin_user)
    after = lcs(config, analyst, "10.0")
    limit = limit_versions.show(lead_limit(config))
    limit.is_active = False
    svc.save_config(actor=admin_user, instance=limit, reason="Synthetic: switched off.")
    assert evaluate_stored(after).status == "not_evaluated"
    assert evaluate_stored(after).measures[0].limit_version is None
    assert judged(earlier)[:2] == ("pass", 1)  # version 1 still judges the QC it covers
    assert lead_limit(config).is_active  # the switch belongs to version 2


def test_a_waiting_version_changes_nothing_until_its_time_and_the_form_changes_the_one_in_force(
    config, analyst, admin_user
):
    lcs_history(config, analyst, ["9.0", "10.1"])
    earlier = QCMeasurement.objects.order_by("pk").first()  # 90%
    soon = timezone.now() + timedelta(days=2)
    version = adopt(config, admin_user, lower="95", upper="105", effective_at=soon)
    assert judged(lcs(config, analyst, "9.0"))[:2] == ("pass", 1)  # analyzed now: still version 1
    shown = limit_versions.show(lead_limit(config))
    assert shown.shown_version.number == 1 and [v.number for v in shown.waiting] == [2]
    shown.lower = D("92")  # the form changes version 1, in force until then
    svc.save_config(actor=admin_user, instance=shown, reason="Synthetic: bound corrected.")
    assert judged(earlier) == ("fail", 1, D("92"), D("120"))  # the built gate: re-evaluated
    version.refresh_from_db()
    assert (version.lower, version.upper) == (D("95"), D("105"))  # takes effect as adopted
    timeline = limit_versions.timeline_of(lead_limit(config))
    assert timeline.at(soon).number == 2 and timeline.at(soon - timedelta(seconds=1)).number == 1


def test_a_later_adoption_replaces_a_waiting_version_from_its_own_effective_time(
    config, analyst, admin_user
):
    lcs_history(config, analyst, ["10.0", "10.1"])
    now = timezone.now()
    adopt(config, admin_user, lower="95", upper="105", effective_at=now + timedelta(days=10))
    adopt(config, admin_user, lower="90", upper="110", effective_at=now + timedelta(days=1))
    limit = lead_limit(config)
    timeline = limit_versions.timeline_of(limit)
    assert timeline.at(now + timedelta(hours=1)).number == 1
    assert timeline.at(now + timedelta(days=2)).number == 3
    assert timeline.at(now + timedelta(days=11)).number == 3  # version 2 never takes effect
    states = {row["version"].number: row["state"] for row in limit_versions.history(limit)}
    assert states == {1: "in_force", 2: "never", 3: "waiting"}
    # a later adoption taking effect at exactly a waiting version's time replaces it from then
    adopt(config, admin_user, lower="85", upper="115", effective_at=now + timedelta(days=1))
    timeline = limit_versions.timeline_of(limit)
    assert timeline.at(now + timedelta(days=1)).number == 4
    states = {row["version"].number: row["state"] for row in limit_versions.history(limit)}
    assert states == {1: "in_force", 2: "never", 3: "never", 4: "waiting"}
    assert [v.number for v in limit_versions.show(limit).waiting] == [4]


def test_the_version_in_force_is_resolved_by_instant_across_a_clock_change():
    """On the day clocks go back, 01:00 to 02:00 local time happens twice. Effective times come
    from PostgreSQL as UTC; an analysis start may be UTC (read back) or lab time (just parsed)."""
    lab = ZoneInfo("America/New_York")
    effective = datetime(2026, 11, 1, 1, 15, fold=1, tzinfo=lab).astimezone(UTC)  # 01:15 EST
    assert effective == datetime(2026, 11, 1, 6, 15, tzinfo=UTC)
    timeline = LimitTimeline(
        (
            LimitVersion(1, 1, D("80"), D("120"), True),
            LimitVersion(1, 2, D("95"), D("105"), True, effective, 7),
        )
    )
    first_pass = datetime(2026, 11, 1, 1, 45, fold=0, tzinfo=lab)  # 01:45 EDT, half an hour before
    second_pass = datetime(2026, 11, 1, 1, 45, fold=1, tzinfo=lab)  # 01:45 EST, half an hour after
    for when, number in (
        (first_pass, 1),  # a later wall-clock reading, an earlier instant: still version 1
        (first_pass.astimezone(UTC), 1),
        (datetime(2026, 11, 1, 6, 14, 59, tzinfo=UTC), 1),
        (datetime(2026, 11, 1, 1, 15, fold=1, tzinfo=lab), 2),  # inclusive at the effective time
        (effective, 2),
        (second_pass, 2),
        (second_pass.astimezone(UTC), 2),
    ):
        assert timeline.at(when).number == number, when


# ------------------------------------------- QC that cannot be computed, with a limit in force

NOT_COMPUTABLE = {
    "LCS reported as a non-detect": ("lcs", {"kind": "non_detect", "observed": None}),
    "LCS without a spike amount": ("lcs", {"spike": None}),
    "matrix spike with no unspiked result": ("matrix_spike", {"native": None}),
    "duplicate reported as a non-detect": (
        "lab_duplicate",
        {"kind": "non_detect", "observed": None},
    ),
    "duplicate with no reference": ("lab_duplicate", {"reference": None}),
    "pair with a mean of zero": ("lab_duplicate", {"observed": D("1"), "reference": D("-1")}),
    "MSD with no unspiked result and no reference": (
        "matrix_spike_duplicate",
        {"native": None, "reference": None},
    ),
}


@pytest.mark.parametrize("case", NOT_COMPUTABLE)
def test_qc_that_cannot_be_computed_names_the_version_in_force_and_keeps_its_finding_key(case):
    """The limits shown come from the version; `lower`/`upper` of the measure stay None, so the
    finding key (and a disposition recorded under it) is what it was before limits had versions."""
    qc_type, changed = NOT_COMPUTABLE[case]
    inputs = {
        "kind": "detected",
        "observed": D("10"),
        "reporting_limit": D("0.005"),
        "spike": D("10"),
        "native": D("1"),
        "reference": D("9"),
        **changed,
    }
    adopted_at = timezone.now() - timedelta(days=1)
    timelines = {
        measure: LimitTimeline(
            (
                LimitVersion(1, 1, D("80"), D("120"), True),
                LimitVersion(1, 2, None, D("20"), True, adopted_at, 7),
            )
        )
        for measure in ("recovery", "rpd")
    }
    stored = SimpleNamespace(
        pk=5,
        definition_id=3,
        qc_sample=SimpleNamespace(qc_type=qc_type, batch=SimpleNamespace(kind="analytical")),
        analysis_started_at=timezone.now(),
        kind=inputs["kind"],
        observed_value=inputs["observed"],
        reporting_limit_applied=inputs["reporting_limit"],
        spike_value=inputs["spike"],
        native_value=inputs["native"],
        reference_value=inputs["reference"],
    )
    evaluation = evaluate_stored(stored, {(3, qc_type, "analysis"): timelines})
    assert evaluation.status == "not_evaluated"
    for measure in evaluation.measures:
        assert (measure.status, measure.lower, measure.upper) == ("not_evaluated", None, None)
        assert (measure.limit_version, measure.limit_bounds) == (2, (None, D("20")))
    assert evaluation.limits_used == "; ".join(
        f"{m.measure} limits at most 20, version 2" for m in evaluation.measures
    )
    assert evaluation.limit_versions == {m.measure: 2 for m in evaluation.measures}
    unversioned = evaluate_measurement(
        qc_type, **inputs, limits={m: (None, D("20")) for m in timelines}
    )
    assert evaluation.as_json() == unversioned.as_json()
    assert measurement_issue_key(stored, evaluation) == measurement_issue_key(stored, unversioned)


def test_dashboards_call_qc_unconfigured_only_when_a_measure_has_no_limit_in_force(config, analyst):
    lead = config["defs"]["Lead"]
    QCLimit.objects.create(
        definition=lead,
        qc_type="matrix_spike_duplicate",
        measure="recovery",
        lower=D("75"),
        upper=D("125"),
    )  # and no RPD limit
    batch = start(config, analyst)
    msd = svc.add_qc_sample(
        actor=analyst,
        batch_id=batch.pk,
        qc_type="matrix_spike_duplicate",
        label="MSD-1",
        parent_sample=config["samples"][0],
    )
    measurement = svc.record_qc_measurement(
        actor=analyst,
        qc_sample_id=msd.pk,
        definition_id=lead.pk,
        observed_text="10.0",
        spike_value="10",
        native_value="0.5",
        reference_value="10.2",
        reporting_limit_applied="0.005",
        analysis_started_at=timezone.now() - timedelta(hours=1),
    )
    evaluation = evaluate_stored(measurement)
    assert [(m.measure, m.status, m.limit_version) for m in evaluation.measures] == [
        ("recovery", "pass", 1),
        ("rpd", "not_evaluated", None),
    ]
    assert evaluation.limits_used == "recovery limits 75 to 125, version 1"
    assert set(selectors.qc_findings().unconfigured) == {batch.pk}
    # an LCS reported ND is not evaluated either, but its limit is in force: nothing to configure
    other = start(config, analyst, samples=config["samples"][1:])
    assert judged(lcs(config, analyst, "ND", batch=other))[:2] == ("not_evaluated", 1)
    assert set(selectors.qc_findings().unconfigured) == {batch.pk}


def test_batch_page_opens_with_an_lcs_reported_nd_and_names_its_limit_version(
    config, analyst, client
):
    batch = start(config, analyst)
    measurement = lcs(config, analyst, "ND", batch=batch)
    assert judged(measurement) == ("not_evaluated", 1, None, None)
    client.force_login(analyst)
    page = client.get(reverse("analytical:batch-detail", args=[batch.pk]))
    assert page.status_code == 200
    html = page.content.decode()
    assert "Recovery cannot be computed from a non-detect." in html
    assert "Recovery limits 80 to 120, version 1" in html


def test_review_page_opens_with_an_lcs_reported_nd_and_names_its_limit_version(
    config, analyst, reviewer, admin_user, client
):
    lcs_history(config, analyst, ["10.0", "10.1"])
    adopt(config, admin_user)  # version 2, 95 to 105, in force from now
    batch = start(config, analyst)
    measurement = lcs(config, analyst, "ND", batch=batch)
    revision = entered(config, analyst, batch)
    svc.submit_result(actor=analyst, revision_id=revision.pk)
    assert judged(measurement) == ("not_evaluated", 2, None, None)
    client.force_login(reviewer)
    page = client.get(reverse("analytical:review-batch", args=[batch.pk]))
    assert page.status_code == 200
    assert [m.pk for _sample, m in page.context["qc_attention"]] == [measurement.pk]
    html = page.content.decode()
    assert "Recovery cannot be computed from a non-detect." in html
    # once under QC needing attention and once in the full QC table
    assert html.count("Recovery limits 95 to 105, version 2") == 2


def test_preparation_page_opens_with_a_duplicate_reported_nd_and_names_its_limit_version(
    lab, analyst, client
):
    prep = prep_world(lab, analyst)
    sample = lab["samples"][0]
    aliquot(prep, sample, analyst)
    lead = lab["defs"]["Lead"]
    QCLimit.objects.create(
        definition=lead, phase="preparation", qc_type="lab_duplicate", measure="rpd", upper=D("20")
    )
    duplicate = svc.add_qc_sample(
        actor=analyst,
        batch_id=prep.pk,
        qc_type="lab_duplicate",
        label="DUP-1",
        parent_sample=sample,
    )
    measurement = svc.record_qc_measurement(
        actor=analyst,
        qc_sample_id=duplicate.pk,
        definition_id=lead.pk,
        observed_text="ND",
        reference_value="0.012",
        reporting_limit_applied="0.005",
        analysis_started_at=timezone.now() - timedelta(hours=1),
    )
    assert judged(measurement) == ("not_evaluated", 1, None, None)
    client.force_login(analyst)
    page = client.get(reverse("analytical:prep-detail", args=[prep.pk]))
    assert page.status_code == 200
    html = page.content.decode()
    assert "Relative percent difference cannot be computed" in html
    assert "Rpd limits at most 20, version 1" in html


# ------------------------------------------------------------------------ conditions on adoption


def test_adoption_records_who_when_why_and_the_points_behind_it(config, analyst, admin_user):
    lcs_history(config, analyst, ["9.0", "10.0", "11.0", "13.0"])  # 90, 100, 110, 130
    points = charts.build_series(config["defs"]["Lead"], "lcs", "recovery", 0).points
    suspect = points[-1].measurement_id  # the 130% recovery
    version = adopt(config, admin_user, lower="88.5", upper="111.5", suspect_ids=[suspect])
    basis = version.basis
    assert (version.adopted_by, version.reason[:10]) == (admin_user, "Synthetic:")
    assert basis["adopted"] == {"lower": "88.5", "upper": "111.5"}  # the laboratory's choice
    assert basis["in_force"] == {"version": 1, "lower": "80", "upper": "120"}
    assert [(p["value"], p["suspect"]) for p in basis["points"]] == [
        ("90", False),
        ("100", False),
        ("110", False),
        ("130", True),
    ]
    assert basis["points"][0]["observed_text"] == "9.0" and basis["unit"] == "%"
    # exact Decimal figures, with and without the suspect point
    assert basis["without_suspect"] == {
        "n": 3,
        "mean": "100",
        "sd": "10",
        "lower": "70",
        "upper": "130",
    }
    assert basis["selected"]["n"] == 4 and D(basis["selected"]["mean"]) == D("107.5")
    event = AuditEvent.objects.get(action="config.qclimit.adopted")
    assert event.object_id == str(version.limit_id) and event.actor == admin_user
    assert (event.before["version"], event.after["version"]) == (1, 2)
    assert (event.after["points"], event.after["suspect"]) == (4, 1)


def test_adoption_is_refused_without_a_limit_in_force_a_reason_or_a_valid_time(
    config, analyst, admin_user, reviewer
):
    lcs_history(config, analyst, ["10.0", "10.1", "9.9"])
    limit = lead_limit(config)
    for role_holder in (reviewer, analyst):
        with pytest.raises(PermissionDenied):
            adopt(config, role_holder)
    with pytest.raises(ValidationError) as refused:
        adopt(config, admin_user, reason=" ", effective_at=timezone.now() - timedelta(minutes=1))
    assert set(refused.value.message_dict) == {"reason", "effective_at"}
    assert "cannot be earlier than the adoption" in refused.value.message_dict["effective_at"][0]
    with pytest.raises(ValidationError, match="lower limit cannot exceed"):
        adopt(config, admin_user, lower="105", upper="95")
    with pytest.raises(ValidationError, match="Set a lower limit"):
        adopt(config, admin_user, lower="", upper="")
    one = [QCMeasurement.objects.first().pk]
    with pytest.raises(ValidationError, match="at least 2 points"):
        adopt(config, admin_user, measurement_ids=one)
    other = QCMeasurement.objects.create(
        qc_sample=QCMeasurement.objects.first().qc_sample,
        definition=config["defs"]["Copper"],
        analyte_name="Copper",
        unit="mg/L",
        observed_text="9.9",
        kind="detected",
        observed_value=D("9.9"),
        reporting_limit_applied=D("0.01"),
        spike_value=D("10"),
        analysis_started_at=timezone.now(),
        entered_by=analyst,
    )
    with pytest.raises(ValidationError, match="no longer a current point of this chart"):
        adopt(config, admin_user, measurement_ids=[*one, other.pk])  # another test's point
    QCLimit.objects.filter(pk=limit.pk).update(is_active=False)
    with pytest.raises(ValidationError, match="No limit is in force"):
        adopt(config, admin_user)
    assert not QCLimitVersion.objects.exists()
    assert not AuditEvent.objects.filter(action="config.qclimit.adopted").exists()


def test_adoption_is_refused_when_the_limits_in_force_changed_after_the_page_showed_them(
    config, analyst, admin_user
):
    lcs_history(config, analyst, ["10.0", "10.1"])
    shown = token(lead_limit(config))  # what the adoption page showed
    limit = lead_limit(config)
    limit.upper = D("118")
    svc.save_config(actor=admin_user, instance=limit, reason="Synthetic: corrected meanwhile.")
    with pytest.raises(ValidationError, match="changed after this page showed them"):
        adopt(config, admin_user, expected_state=shown)
    assert not QCLimitVersion.objects.exists()
    assert adopt(config, admin_user).number == 2  # reviewed again: a fresh page adopts


def test_the_database_keeps_the_adoption_record_and_the_limit_it_belongs_to(
    config, analyst, admin_user
):
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    migration = import_module("analytical.migrations.0019_qc_limit_versions")
    editor = SimpleNamespace(connection=connection)
    lcs_history(config, analyst, ["10.0", "10.1"])
    migration.refuse_reversal_with_adopted_versions(apps, editor)  # nothing adopted: reversible
    version = adopt(config, admin_user)
    with pytest.raises(RuntimeError, match="Nothing was reversed"):
        migration.refuse_reversal_with_adopted_versions(apps, editor)
    limit = lead_limit(config)
    for change in (
        {"reason": "rewritten"},
        {"effective_at": version.effective_at - timedelta(days=30)},
        {"basis": {}},
        {"number": 7},
    ):
        with pytest.raises(DatabaseError), transaction.atomic():
            QCLimitVersion.objects.filter(pk=version.pk).update(**change)
    with pytest.raises(DatabaseError), transaction.atomic():
        QCLimitVersion.objects.filter(pk=version.pk).delete()
    with pytest.raises(ProtectedError):
        limit.delete()
    with pytest.raises(DatabaseError), transaction.atomic():
        QCLimit.objects.filter(pk=limit.pk).update(qc_type="matrix_spike")
    shown = limit_versions.show(lead_limit(config))
    shown.qc_type = "matrix_spike"
    with pytest.raises(ValidationError, match="cannot change"):
        svc.save_config(actor=admin_user, instance=shown, reason="Synthetic: wrong type.")
    with pytest.raises(RuntimeError):
        limit_versions.show(lead_limit(config)).save()  # never written over version 1
    version.refresh_from_db()
    assert version.number == 2 and version.reason.startswith("Synthetic")


def test_a_limit_without_adopted_versions_reads_and_saves_as_before(config, analyst, admin_user):
    """An installation that never adopts: one query for the limits of many batches, the same
    evaluation JSON and audit record as before limits had versions."""
    lcs_history(config, analyst, ["10.0", "5.0"])
    measurements = list(QCMeasurement.objects.order_by("pk"))
    assert evaluate_stored(measurements[1]).as_json() == {
        "status": "fail",
        "measures": [
            {
                "measure": "recovery",
                "status": "fail",
                "computed": "50.000000",
                "lower": "80.0000000000",
                "upper": "120.0000000000",
                "detail": "Recovery % 50 is outside limits (80 to 120)",
            }
        ],
    }
    limit = lead_limit(config)
    limit.lower = D("85")
    svc.save_config(actor=admin_user, instance=limit, reason="Synthetic: SOP revision.")
    event = AuditEvent.objects.get(action="config.qclimit.updated")
    assert "version" not in event.before and "version" not in event.after
    assert lead_limit(config).lower == D("85") and not QCLimitVersion.objects.exists()


# ------------------------------------------------------------------------------------- pages


def adopt_url(config, measure="recovery"):
    return reverse("analytical:chart-adopt", args=[config["defs"]["Lead"].pk, "lcs", measure])


def post_data(page, **changes):
    """The adoption form as the page rendered it, with the ticked points."""
    form = page.context["form"]
    data = {name: form[name].value() or "" for name in form.fields}
    data["use"] = [p.measurement_id for p in page.context["points"] if p.used]
    data["suspect"] = [p.measurement_id for p in page.context["points"] if p.suspect]
    return {**data, **changes}


def test_adoption_page_shows_figures_beside_limits_and_keeps_the_selection_on_errors(
    config, analyst, admin_user, client
):
    lcs_history(config, analyst, [f"{9 + i / 10:.1f}" for i in range(24)])  # 90 .. 113
    client.force_login(admin_user)
    url = adopt_url(config)
    page = client.get(url)
    html = page.content.decode()
    assert page.status_code == 200 and "Limits in force (version 1)" in html
    assert sum(p.used for p in page.context["points"]) == 20 and not page.context["few"]
    assert "An earlier version cannot be corrected" in html  # said before saving
    # fewer than 20 points, one marked as suspect: the figures are shown, with a notice
    chosen = [p.measurement_id for p in page.context["points"][:5]]
    page = client.post(
        url, post_data(page, use=chosen, suspect=chosen[:1], action="calculate", lower="95")
    )
    assert page.status_code == 200 and page.context["few"] and not page.context["form"].errors
    assert "Fewer than 20 points" in page.content.decode()
    rows = {row[0]: row[1:] for row in page.context["comparison"]}
    assert rows["Points"] == ("5", "4", "")
    assert rows["Mean"] == ("111", "110.5", "")  # 109 .. 113, without the 113
    assert rows["Lower: mean − 3 standard deviations"][2] == "80"
    assert rows["Upper: mean + 3 standard deviations"][2] == "120"
    assert page.context["form"]["lower"].value() == "95"  # typed values are kept
    assert not QCLimitVersion.objects.exists()
    # no reason, and an effective time before the adoption: inline errors, selection kept
    earlier = timezone.localtime(timezone.now() - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
    refused = client.post(url, post_data(page, lower="95", upper="105", effective_at=earlier))
    form = refused.context["form"]
    assert refused.status_code == 200 and "reason" in form.errors
    refused = client.post(
        url, post_data(page, lower="95", upper="105", effective_at=earlier, reason="Synthetic")
    )
    form = refused.context["form"]
    assert "cannot be earlier than the adoption" in form.errors["effective_at"][0]
    kept = [p.measurement_id for p in refused.context["points"] if p.used]
    assert kept == chosen and [p.measurement_id for p in refused.context["points"] if p.suspect]
    assert not QCLimitVersion.objects.exists()
    # ticking other points and adopting without calculating: nothing is saved, figures shown
    changed = client.post(
        url, post_data(refused, use=chosen[:3], suspect=[], effective_at="", reason="Synthetic")
    )
    assert "changed after the figures were calculated" in str(changed.context["form"].errors)
    assert changed.context["comparison"][0][1] == "3" and not QCLimitVersion.objects.exists()
    saved = client.post(url, post_data(changed, reason="Synthetic: recalculated."))
    version = QCLimitVersion.objects.get()
    assert saved.status_code == 302 and saved["Location"] == reverse(
        "analytical:qc-limit-history", args=[version.limit_id]
    )
    assert len(version.basis["points"]) == 3 and version.adopted_by == admin_user


def test_adoption_is_offered_to_administrators_only_and_only_with_a_limit_in_force(
    config, analyst, reviewer, admin_user, client
):
    from accounts.models import User
    from receipt.models import Client as ClientRecord

    lead = lcs_history(config, analyst, ["10.0", "10.1", "9.9"])
    limit = lead_limit(config)
    chart = reverse("analytical:chart-detail", args=[lead.pk, "lcs", "recovery"])
    history = reverse("analytical:qc-limit-history", args=[limit.pk])
    url = adopt_url(config)
    client.force_login(admin_user)
    page = client.get(chart).content.decode()
    assert url in page and history in page and "version 1, in force from the start" in page
    filled = post_data(client.get(url), lower="95", upper="105", reason="Synthetic")
    for user in (reviewer, analyst):  # read the chart and the history, cannot adopt
        client.force_login(user)
        page = client.get(chart)
        assert page.status_code == 200 and url not in page.content.decode()
        assert history in page.content.decode() and client.get(history).status_code == 200
        assert client.get(url).status_code == 403
        assert client.post(url, filled).status_code == 403  # also by direct request
    portal = User.objects.create_user(
        "portal", "p@example.invalid", "x", client=ClientRecord.objects.first()
    )
    client.force_login(portal)
    for address in (chart, history, url):
        assert client.get(address).status_code == 403
    assert client.post(url, filled).status_code == 403
    assert not QCLimitVersion.objects.exists()
    # no limit in force: adoption is not offered, and the page points to the configuration
    QCLimit.objects.filter(pk=limit.pk).update(is_active=False)
    client.force_login(admin_user)
    page = client.get(chart).content.decode()
    assert url not in page and "Adopting limits from this chart is not offered" in page
    direct = client.get(url)
    assert "form" not in direct.context and "Adoption is not offered" in direct.content.decode()
    assert reverse("analytical:qc-config") in direct.content.decode()
    assert client.post(url, filled).status_code == 200 and not QCLimitVersion.objects.exists()


def test_history_chart_and_batch_page_name_the_version_each_evaluation_used(
    config, analyst, reviewer, admin_user, client
):
    lead = lcs_history(config, analyst, ["9.0", "10.0", "10.1"])
    version = adopt(config, admin_user, suspect_ids=[QCMeasurement.objects.first().pk])
    after = lcs(config, analyst, "9.0")
    client.force_login(reviewer)
    history = client.get(reverse("analytical:qc-limit-history", args=[version.limit_id]))
    html = history.content.decode()
    assert [(v["version"].number, v["state"]) for v in history.context["versions"]] == [
        (2, "in_force"),
        (1, "superseded"),
    ]
    assert "95 to 105" in html and "80 to 120" in html and "admin1" in html
    assert "Synthetic: limits recalculated from the chart." in html
    assert "3 points, 1 marked as suspect" in html and "Config qclimit adopted" in html
    chart = client.get(reverse("analytical:chart-detail", args=[lead.pk, "lcs", "recovery"]))
    by_id = {p.measurement_id: p for p in chart.context["page_obj"]}
    assert (by_id[after.pk].configured_status, by_id[after.pk].limit_version) == ("fail", 2)
    assert {p.limit_version for pk, p in by_id.items() if pk != after.pk} == {1}
    assert "version 2, in force from" in chart.content.decode()
    assert chart.context["series"].configured == (D("95"), D("105"))  # the lines drawn: in force
    batch = client.get(reverse("analytical:batch-detail", args=[after.qc_sample.batch_id]))
    assert "Recovery limits 95 to 105, version 2" in batch.content.decode()


def test_the_configuration_form_and_list_show_and_change_the_version_in_force(
    config, analyst, admin_user, client
):
    lcs_history(config, analyst, ["10.0", "10.1"])
    version = adopt(config, admin_user)
    limit = lead_limit(config)
    client.force_login(admin_user)
    listing = client.get(reverse("analytical:qc-config"))
    row = next(row for row in listing.context["limits"] if row.pk == limit.pk)
    assert (row.lower, row.upper, row.shown_version.number) == (D("95"), D("105"), 2)
    assert reverse("analytical:qc-limit-history", args=[limit.pk]) in listing.content.decode()
    url = reverse("analytical:config-edit", args=["qc-limit", limit.pk])
    page = client.get(url)
    form = page.context["form"]
    assert form["lower"].value() == "95" and "This form changes version 2" in page.content.decode()
    assert form.fields["definition"].disabled and form.fields["measure"].disabled
    data = {f.name: f.value() if f.value() is not None else "" for f in form}
    stale = {**data, "lower": "96", "reason": "Synthetic: bound corrected."}
    QCLimitVersion.objects.filter(pk=version.pk).update(lower=D("94"))  # changed meanwhile
    refused = client.post(url, stale)
    assert "changed after you opened" in str(refused.context["form"].errors)
    stale["original_state"] = client.get(url).context["form"]["original_state"].value()
    assert client.post(url, stale).status_code == 302
    version.refresh_from_db()
    limit.refresh_from_db()
    assert version.lower == D("96") and (limit.lower, limit.upper) == (D("80"), D("120"))


def test_report_qc_evidence_states_the_limits_each_batch_was_judged_against(
    config, analyst, admin_user
):
    lcs_history(config, analyst, ["10.0", "10.1"])
    lead = config["defs"]["Lead"]
    earlier = QCMeasurement.objects.first()
    adopt(config, admin_user)
    after = lcs(config, analyst, "10.0")

    def printed(measurement):
        evidence = BatchQC.load(measurement.qc_sample.batch).evidence(lead)["measurements"][0]
        measure = evidence["evaluation"]["measures"][0]
        return D(measure["lower"]), D(measure["upper"]), evidence["limit_versions"]

    assert printed(earlier) == (D("80"), D("120"), {"recovery": 1})
    assert printed(after) == (D("95"), D("105"), {"recovery": 2})


def test_many_batches_read_their_limit_versions_in_one_query(
    config, analyst, admin_user, django_assert_num_queries
):
    lcs_history(config, analyst, ["10.0", "10.1", "9.9"])
    adopt(config, admin_user)
    lcs(config, analyst, "10.0")
    keys = {(config["defs"]["Lead"].pk, "lcs", "analysis")}
    with django_assert_num_queries(1):
        from analytical.qc import load_limit_timelines

        timelines = load_limit_timelines(keys)
    assert [v.number for v in timelines[keys.pop()]["recovery"].versions] == [1, 2]
