"""New report versions print the QC limits each batch was judged against; issued ones stay."""

import copy
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from analytical import limit_versions
from analytical import services as analytical
from analytical.models import QCLimit, Result
from analytical.qc import BatchQC
from reporting import services
from reporting.content import assemble, qc_measure_text
from reporting.models import ReportVersion
from reporting.pdf import render_html
from reporting.services import release_report

from .conftest import make_sample, make_user


def control(people, batch, definition, text, at):
    sample = analytical.add_qc_sample(
        actor=people["analyst"], batch_id=batch.pk, qc_type="lcs", label="LCS-1"
    )
    analytical.record_qc_measurement(
        actor=people["analyst"],
        qc_sample_id=sample.pk,
        definition_id=definition.pk,
        observed_text=text,
        reporting_limit_applied="0.010",
        analysis_started_at=at,
        spike_value="1.00",
    )


def approve_now(sample, people, definition):
    """A batch analyzed now: its LCS (96 %) and its result, approved."""
    batch = analytical.create_batch(
        actor=people["analyst"], method=definition.method, matrix="water"
    )
    analytical.add_tests_to_batch(
        actor=people["analyst"],
        batch_id=batch.pk,
        requested_test_ids=[rt.pk for rt in sample.requested_tests.all()],
    )
    now = timezone.now()
    control(people, batch, definition, "0.96", now)
    result = Result.objects.get(requested_test__sample=sample)
    revision = analytical.enter_result(
        actor=people["analyst"],
        result_id=result.pk,
        supplied_text="0.050",
        reporting_limit_applied="0.010",
        dilution_factor="1",
        analysis_started_at=now,
    )
    analytical.submit_result(actor=people["analyst"], revision_id=revision.pk)
    analytical.approve_result(actor=people["reviewer"], revision_id=revision.pk)
    return batch


def recovery(content, number):
    batch = next(b for b in content["batches"] if b["number"] == number)
    (measurement,) = batch["qc"]["Lead (synthetic)"]["measurements"]
    (measure,) = measurement["evaluation"]["measures"]
    return Decimal(measure["lower"]), Decimal(measure["upper"]), measurement["limit_versions"]


def test_new_report_versions_print_the_limits_each_batch_was_judged_against(world, people):
    definition, approver = world["definition"], people["approver"]
    limit = QCLimit.objects.create(
        definition=definition,
        qc_type="lcs",
        measure="recovery",
        lower=Decimal("80"),
        upper=Decimal("120"),
    )
    earlier = timezone.now() - timedelta(minutes=30)
    batches = {
        key: Result.objects.get(requested_test__sample=world[key]).batch
        for key in ("sample_a", "sample_b")
    }
    for batch in batches.values():
        control(people, batch, definition, "0.96", earlier)  # 96 %: passes 80 to 120
    before = batches["sample_a"]
    fingerprint = assemble(world["report_a"], actor=approver).fingerprint
    issued = release_report(
        actor=approver, report_id=world["report_a"].pk, expected_fingerprint=fingerprint
    )
    stored = copy.deepcopy(issued.file.snapshot), bytes(issued.file.pdf)
    assert recovery(issued.file.snapshot["content"], before.number) == (80, 120, {"recovery": 1})

    points = limit_versions.charts.build_series(definition, "lcs", "recovery", 0).points
    limit_versions.adopt(
        actor=make_user("admin1", "admin"),
        limit_id=limit.pk,
        lower=Decimal("95"),
        upper=Decimal("105"),
        reason="Synthetic: limits recalculated from the chart.",
        effective_at=None,
        measurement_ids=[p.measurement_id for p in points],
        suspect_ids=[],
        expected_state=limit_versions.state_token(
            limit_versions.timeline_of(limit), timezone.now()
        ),
    )
    later_sample = make_sample(world["project_a"], "VR-A2", [definition], people["custodian"])
    after = approve_now(later_sample, people, definition)
    report = services.create_report(
        actor=people["pm"],
        project=world["project_a"],
        title="Outfall report, two batches",
        samples=[world["sample_a"], later_sample],
    )
    assembly = assemble(report, actor=approver)
    assert assembly.releasable  # the adoption held nothing that was approved before it
    content = assembly.content
    assert recovery(content, before.number) == (80, 120, {"recovery": 1})
    assert recovery(content, after.number) == (95, 105, {"recovery": 2})
    html = render_html(
        {"content": content, "content_sha256": assembly.fingerprint, "release": None},
        preview=True,
    )
    summary = html[html.index("Batch quality control summary") :]
    assert "Recovery % 96 is within limits (80 to 120)" in summary
    assert "Recovery % 96 is within limits (95 to 105)" in summary
    # the version issued before the adoption is the record it was
    issued = ReportVersion.objects.get(pk=issued.pk)
    assert (issued.file.snapshot, bytes(issued.file.pdf)) == stored


def test_a_measure_outside_or_without_limits_prints_its_stored_detail_only():
    outside = {
        "status": "fail",
        "lower": "80.0000000000",
        "upper": "120.0000000000",
        "detail": "Recovery % 50 is outside limits (80 to 120)",
    }
    assert qc_measure_text(outside) == outside["detail"]  # the detail already states them
    blank = {
        "status": "pass",
        "lower": None,
        "upper": "2.0000000000",
        "detail": "Non-detect with reporting limit within the limit.",
    }
    assert qc_measure_text(blank) == "Non-detect with reporting limit within the limit (at most 2)"
    missing = {"status": "not_evaluated", "lower": None, "upper": None, "detail": "No limit."}
    assert qc_measure_text(missing) == "No limit."


def test_a_report_prints_qc_that_cannot_be_computed_with_a_limit_in_force(world, people):
    """An LCS reported ND has a limit version in force and no recovery to compare with it: the
    evidence names the version, carries no bounds, and the summary prints the stored detail."""
    definition = world["definition"]
    QCLimit.objects.create(
        definition=definition,
        qc_type="lcs",
        measure="recovery",
        lower=Decimal("80"),
        upper=Decimal("120"),
    )
    batch = Result.objects.get(requested_test__sample=world["sample_a"]).batch
    control(people, batch, definition, "ND", timezone.now() - timedelta(minutes=30))
    held = assemble(world["report_a"], actor=people["approver"])
    assert any("Recovery cannot be computed" in blocker for blocker in held.blockers)
    (issue,) = BatchQC.load(batch).issues(definition)
    analytical.record_corrective_action(
        actor=people["reviewer"],
        batch_id=batch.pk,
        target_key=issue.key,
        disposition="accept_qualified",
        note="Synthetic: LCS reported ND, accepted with a narrative.",
    )
    assembly = assemble(world["report_a"], actor=people["approver"])
    assert assembly.releasable
    (found,) = (b for b in assembly.content["batches"] if b["number"] == batch.number)
    (measurement,) = found["qc"]["Lead (synthetic)"]["measurements"]
    (measure,) = measurement["evaluation"]["measures"]
    assert (measure["status"], measure["lower"], measure["upper"]) == ("not_evaluated", None, None)
    assert measurement["limit_versions"] == {"recovery": 1}
    html = render_html(
        {"content": assembly.content, "content_sha256": assembly.fingerprint, "release": None},
        preview=True,
    )
    summary = html[html.index("Batch quality control summary") :]
    assert "Recovery cannot be computed from a non-detect." in summary
    assert "80 to 120" not in summary  # no limits are printed beside QC that was not compared
