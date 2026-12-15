"""Adopt QC limits from a control chart as a new version with an effective time.

One journey on the full synthetic seed, whose copper control sample recoveries for water have a
limit of 85 to 115 %. The administrator selects chart points, reads their figures beside the limits
in force and adopts narrower limits. QC analyzed earlier keeps its version, evaluation and
disposition and no approved result is newly held; QC analyzed from the effective time is judged
against the new version. A bound corrected on the configuration form or by the setup import still
holds an approved result whose QC then fails. Other staff read the chart and the history but
cannot adopt.
"""

import re
import secrets
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from conftest import DESKTOP, NARROW
from django.core.management import call_command
from django.utils import timezone
from helpers import field, local_input, receive_water, sign_in, sign_out
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.django_db(transaction=True)

LIMIT_KEYS = "method_code,method_version,analyte,matrix,phase,qc_type,measure"
COPPER_LCS = "DEMO-METALS-AQ,demo-1,Copper,water,analysis,lcs,recovery"
WIDE = {"width": 1440, "height": 900}


def shot(page: Page, request, name: str):
    """Desktop and 390 px, light and dark, when --screenshots-dir asks for the review set."""
    output = request.config.getoption("--screenshots-dir")
    if not output:
        return
    Path(output).mkdir(parents=True, exist_ok=True)
    desktop = page.viewport_size
    for width, size in (("desktop", desktop), ("390", NARROW)):
        page.set_viewport_size(size)
        for scheme in ("light", "dark"):
            page.emulate_media(color_scheme=scheme)
            expect(page.locator("html")).to_have_attribute("data-bs-theme", scheme)
            page.screenshot(
                path=Path(output) / f"qc-limits-{name}-{width}-{scheme}.png", full_page=True
            )
    page.emulate_media(color_scheme="light")
    page.set_viewport_size(desktop)


def copper():
    from catalog.models import TestDefinition

    return TestDefinition.objects.get(
        method__code="DEMO-METALS-AQ", matrix="water", analyte__name="Copper"
    )


def held_revisions():
    """{approved revision id: release hold messages} for every approved result held now."""
    from analytical.eligibility import release_blockers
    from analytical.models import ResultRevision

    revisions = ResultRevision.objects.filter(status="approved").select_related(
        "result__requested_test__sample",
        "batch__method",
        "definition__analyte",
        "prepared_aliquot__batch",
    )
    held = {rev.pk: [h.message for h in release_blockers(rev)] for rev in revisions}
    return {pk: messages for pk, messages in held.items() if messages}


def qc_state():
    """Every current QC evaluation and every QC finding with its disposition, lab-wide."""
    from analytical.models import Batch, QCMeasurement
    from analytical.qc import BatchQC, evaluate_stored

    evaluations = {
        m.pk: evaluate_stored(m).as_json()
        for m in QCMeasurement.objects.filter(is_current=True).select_related("qc_sample__batch")
    }
    states = BatchQC.load_many(Batch.objects.select_related("method"))
    findings = {
        pk: sorted((i.key, i.resolved, i.action.pk if i.action else None) for i in s.all_issues())
        for pk, s in states.items()
    }
    return evaluations, findings


def control_sample(analyst, text, at, *, batch=None):
    """A copper LCS (spike 100 ug/L) analyzed at `at`, in `batch` or a new water batch."""
    from analytical import services

    definition = copper()
    batch = batch or services.create_batch(actor=analyst, method=definition.method, matrix="water")
    qc = services.add_qc_sample(actor=analyst, batch_id=batch.pk, qc_type="lcs", label="LCS-E2E")
    services.record_qc_measurement(
        actor=analyst,
        qc_sample_id=qc.pk,
        definition_id=definition.pk,
        observed_text=text,
        reporting_limit_applied=format(definition.reporting_limit, "f"),
        analysis_started_at=at,
        spike_value="100",
    )
    return batch


def approved_copper_result(analyst, reviewer, lcs_text):
    """A new water sample's copper result, analyzed now with a blank and an LCS, approved."""
    from analytical import services
    from analytical.models import ResultRevision
    from receipt.models import RequestedTest

    definition = copper()
    (sample,) = receive_water("COC-E2E-QCLIMIT", analytes=("Copper",))
    requested = RequestedTest.objects.get(sample=sample, definition=definition)
    batch = services.create_batch(actor=analyst, method=definition.method, matrix="water")
    services.add_tests_to_batch(actor=analyst, batch_id=batch.pk, requested_test_ids=[requested.pk])
    now = timezone.now()
    limit = format(definition.reporting_limit, "f")
    blank = services.add_qc_sample(
        actor=analyst, batch_id=batch.pk, qc_type="method_blank", label="MB-E2E"
    )
    services.record_qc_measurement(
        actor=analyst,
        qc_sample_id=blank.pk,
        definition_id=definition.pk,
        observed_text="ND",
        reporting_limit_applied=limit,
        analysis_started_at=now,
    )
    control_sample(analyst, lcs_text, now, batch=batch)
    revision = services.enter_result(
        actor=analyst,
        result_id=requested.result.pk,
        supplied_text="12.5",
        reporting_limit_applied=limit,
        dilution_factor="1",
        analysis_started_at=now,
    )
    services.submit_result(actor=analyst, revision_id=revision.pk)
    services.approve_result(actor=reviewer, revision_id=revision.pk, note="E2E fixture review.")
    return batch, ResultRevision.objects.get(pk=revision.pk)


def figure(page: Page, label: str):
    """The cells of one row of the calculation table."""
    rows = page.locator("table[aria-labelledby='figures-heading'] tbody tr")
    cells = rows.filter(has_text=label).first.locator("td")
    return [text.strip() for text in cells.all_text_contents()]


def test_adopt_limits_from_a_chart_as_a_version_with_an_effective_time(
    page: Page, request, monkeypatch
):
    from accounts.models import User
    from analytical import services
    from analytical.eligibility import release_blockers
    from analytical.models import QCCorrectiveAction, QCLimit, QCLimitVersion, QCMeasurement
    from analytical.qc import BatchQC, evaluate_stored

    password = secrets.token_urlsafe(18)
    monkeypatch.setenv("DEMO_PASSWORD", password)
    monkeypatch.delenv("DEMO_ADMIN_PASSWORD", raising=False)
    call_command("seed_demo", full=True, verbosity=0)
    analyst, reviewer, admin = (
        User.objects.get(username=f"demo_{role}") for role in ("analyst", "reviewer", "admin")
    )
    definition = copper()
    limit = QCLimit.objects.get(definition=definition, qc_type="lcs", measure="recovery")
    assert (limit.lower, limit.upper) == (Decimal("85"), Decimal("115"))
    recoveries = QCMeasurement.objects.filter(
        definition=definition, qc_sample__qc_type="lcs", is_current=True
    )
    assert recoveries.count() >= 30
    held_before, state_before = held_revisions(), qc_state()
    dispositions = QCCorrectiveAction.objects.count()
    assert held_before and dispositions  # the seed has held results and recorded dispositions

    # ---- 1. the chart: select points, mark one as suspect, read the figures beside 85 to 115 %
    sign_in(page, "demo_admin", password)
    chart_path = f"/analytical/charts/{definition.pk}/lcs/recovery/"
    page.goto(chart_path)
    facts = page.locator("dl.vr-facts").first
    expect(facts).to_contain_text(re.compile(r"85 to 115 %\s+· version 1, in force from the start"))
    shot(page, request, "chart")
    page.get_by_role("link", name="Adopt limits", exact=True).click()
    expect(page.get_by_role("heading", level=1, name="Adopt limits")).to_be_visible()
    expect(page.get_by_text("An earlier version cannot be corrected")).to_be_visible()
    total = recoveries.count()
    count = page.locator("[data-vr-select-count='use']")
    expect(count).to_have_text(f"20 of {total} selected")
    expect(page.get_by_text("Limits in force (version 1)")).to_be_visible()
    assert figure(page, "Points")[:2] == ["20", "none marked"]
    assert (
        figure(page, "Lower: mean − 3")[2] == "85" and figure(page, "Upper: mean + 3")[2] == "115"
    )
    page.get_by_role("checkbox", name=re.compile(r"^Mark .* as suspect$")).first.check()
    page.get_by_role("button", name="Calculate").click()
    assert figure(page, "Points")[:2] == ["20", "19"]
    assert all(figure(page, "Mean")[:2]) and all(figure(page, "Sample standard deviation")[:2])
    shot(page, request, "adopt-figures")
    # fewer than 20 points: the figures are still shown, with a notice
    use = page.get_by_role("checkbox", name=re.compile(r"^Use .* of batch"))
    everything = page.get_by_role("checkbox", name="Use every point listed")
    everything.check()
    everything.uncheck()
    for index in range(5):
        use.nth(index).check()
    page.get_by_role("button", name="Calculate").click()
    expect(page.get_by_text("Fewer than 20 points")).to_be_visible()
    assert figure(page, "Points")[0] == "5" and figure(page, "Mean")[0]
    assert not QCLimitVersion.objects.exists()
    page.get_by_role("checkbox", name="Use every point listed").check()
    page.get_by_role("button", name="Calculate").click()
    expect(count).to_have_text(f"{total} of {total} selected")
    assert page.console_errors == []

    # ---- 2. no reason, then an earlier effective time: refused inline, the selection is kept
    adopt = page.get_by_role("button", name="Adopt limits as version 2")
    field(page, "Lower limit").fill("97.2")
    field(page, "Upper limit").fill("102.8")
    adopt.click()
    expect(page.get_by_text("Give the reason for adopting these limits.").first).to_be_visible()
    expect(count).to_have_text(f"{total} of {total} selected")
    field(page, "Reason").fill("Synthetic: limits recalculated from the control chart.")
    field(page, "Effective time").fill(local_input(timedelta(hours=-3)))
    adopt.click()
    expect(
        page.get_by_text("The effective time cannot be earlier than the adoption.", exact=False)
    ).to_be_visible()
    expect(count).to_have_text(f"{total} of {total} selected")
    expect(
        page.get_by_role("checkbox", name=re.compile(r"^Mark .* as suspect$")).first
    ).to_be_checked()
    expect(field(page, "Lower limit")).to_have_value("97.2")
    shot(page, request, "adopt-refused")
    assert not QCLimitVersion.objects.exists()
    field(page, "Effective time").fill("")
    adopt.click()
    expect(
        page.get_by_text(re.compile(r"Limits adopted as version 2, in force from"))
    ).to_be_visible()

    # ---- 6. the limit history: both versions and the points behind the new one
    expect(page.get_by_role("heading", level=1, name="Limit history")).to_be_visible()
    versions = page.locator("table[aria-labelledby='versions-heading'] tbody tr")
    expect(versions.nth(0)).to_contain_text(re.compile(r"Version 2\s*97\.2 to 102\.8\s*In force"))
    expect(versions.nth(0)).to_contain_text(
        "Synthetic: limits recalculated from the control chart."
    )
    expect(versions.nth(1)).to_contain_text(re.compile(r"Version 1\s*85 to 115\s*Superseded"))
    expect(page.get_by_text(f"{total} points, 1 marked as suspect")).to_be_visible()
    expect(page.get_by_text("Config qclimit adopted")).to_be_visible()
    history_path = page.url
    shot(page, request, "history")
    version = QCLimitVersion.objects.get()
    assert (version.number, version.adopted_by) == (2, admin)
    assert len(version.basis["points"]) == total

    # ---- 3. earlier QC keeps its evaluation, version and dispositions; nothing new is held
    assert qc_state() == state_before and held_revisions() == held_before
    assert QCCorrectiveAction.objects.count() == dispositions
    outside_new = next(  # passed 85 to 115 and lies outside 97.2 to 102.8
        m
        for m in recoveries.select_related("qc_sample__batch")
        if (measure := evaluate_stored(m).measures[0]).status == "pass"
        and not Decimal("97.2") <= measure.computed <= Decimal("102.8")
    )
    page.goto(f"/analytical/batches/{outside_new.qc_sample.batch_id}/")
    expect(page.get_by_text("Recovery limits 85 to 115, version 1").first).to_be_visible()

    # ---- 4. QC analyzed after the effective time is judged against the new version
    after = control_sample(analyst, "97", timezone.now())  # 97 %: inside 85-115, outside 97.2-102.8
    page.goto(f"/analytical/batches/{after.pk}/")
    row = page.get_by_role("row").filter(has_text="Recovery limits 97.2 to 102.8, version 2")
    expect(row).to_contain_text("Fail")
    shot(page, request, "batch-version")
    late = control_sample(analyst, "97", version.effective_at - timedelta(hours=1))
    page.goto(f"/analytical/batches/{late.pk}/")
    row = page.get_by_role("row").filter(has_text="Recovery limits 85 to 115, version 1")
    expect(row).to_contain_text("Pass")
    # a control sample reported as a non-detect has no recovery to compare: the batch and review
    # pages still open, say why and name the version in force, at desktop and phone widths
    not_computed = control_sample(analyst, "ND", timezone.now())
    page.set_viewport_size(WIDE)
    for path in (
        f"/analytical/review/batches/{not_computed.pk}/",
        f"/analytical/batches/{not_computed.pk}/",
    ):
        page.goto(path)
        row = page.get_by_role("row").filter(
            has_text="Recovery cannot be computed from a non-detect."
        )
        expect(row.first).to_contain_text("Not evaluated")
        expect(row.first).to_contain_text("Recovery limits 97.2 to 102.8, version 2")
    shot(page, request, "batch-not-computed")
    page.set_viewport_size(NARROW)
    expect(row.first).to_contain_text("Recovery limits 97.2 to 102.8, version 2")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    page.set_viewport_size(DESKTOP)

    # ---- 5. correcting a bound of the version in force still holds an approved result
    batch, approved = approved_copper_result(analyst, reviewer, "100")  # 100 %: passes version 2
    assert release_blockers(approved) == []
    held_before = held_revisions()
    page.goto("/analytical/config/")
    page.goto(f"/analytical/config/qc-limit/{limit.pk}/")
    expect(page.get_by_text("This form changes version 2")).to_be_visible()
    expect(field(page, "Lower")).to_have_value("97.2")
    shot(page, request, "limit-form")
    field(page, "Lower").fill("100.5")
    field(page, "Reason for change").fill("Synthetic: lower bound corrected.")
    page.get_by_role("button", name="Save changes").click()
    expect(page.get_by_text("QC limit saved.")).to_be_visible()
    held = release_blockers(approved)
    assert [h.code for h in held] == ["qc_hold"] and "100.5 to 102.8" in held[0].message
    limit.refresh_from_db()
    assert (limit.lower, limit.upper) == (Decimal("85"), Decimal("115"))  # version 1 is as it was
    # QC analyzed before the adoption keeps its evaluation; only QC of version 2 changed
    before_adoption = {pk: ev for pk, ev in qc_state()[0].items() if pk in state_before[0]}
    assert before_adoption == state_before[0]
    assert set(held_revisions()) == set(held_before) | {approved.pk}
    key = next(i.key for i in BatchQC.load(batch).issues(definition) if i.blocking)
    services.record_corrective_action(
        actor=reviewer,
        batch_id=batch.pk,
        target_key=key,
        disposition="accept_qualified",
        note="Synthetic: accepted after the bound correction.",
    )
    assert release_blockers(approved) == []
    # the same bound change through the CSV setup import
    page.goto("/setup/import/qc-limits/")
    page.get_by_label(re.compile("^CSV file")).set_input_files(
        files=[
            {
                "name": "limits.csv",
                "mimeType": "text/csv",
                "buffer": f"{LIMIT_KEYS},lower\r\n{COPPER_LCS},101\r\n".encode(),
            }
        ]
    )
    page.get_by_role("button", name="Check file").click()
    expect(page.get_by_text("100.5", exact=True)).to_be_visible()  # the version in force, struck
    page.get_by_label(re.compile("^Reason for changing existing records")).fill(
        "Synthetic: lower bound corrected again."
    )
    page.get_by_role("button", name="Import 1 row").click()
    expect(
        page.get_by_text("Imported limits.csv: 0 created, 1 changed, 0 unchanged.")
    ).to_be_visible()
    version.refresh_from_db()
    assert version.lower == Decimal("101")
    assert [h.code for h in release_blockers(approved)] == ["qc_hold"]  # held again, as before

    # ---- 7. a chart with no limit in force: adoption is not offered
    wastewater = QCLimit.objects.get(
        definition__method__code="DEMO-METALS-AQ",
        definition__matrix="wastewater",
        definition__analyte__name="Copper",
        qc_type="lcs",
        measure="recovery",
    )
    wastewater.is_active = False
    services.save_config(actor=admin, instance=wastewater, reason="Synthetic: switched off.")
    no_limit = f"/analytical/charts/{wastewater.definition_id}/lcs/recovery/"
    page.goto(no_limit)
    expect(page.get_by_text("Adopting limits from this chart is not offered")).to_be_visible()
    expect(page.get_by_role("link", name="Adopt limits", exact=True)).to_have_count(0)
    page.goto(no_limit + "adopt/")
    expect(page.get_by_text("Adoption is not offered for this chart")).to_be_visible()
    expect(page.get_by_role("button", name=re.compile("^Adopt limits"))).to_have_count(0)

    # narrow screen: the adoption page keeps its figures and form within the viewport
    page.goto(chart_path + "adopt/")
    page.set_viewport_size(NARROW)
    expect(page.get_by_role("button", name="Adopt limits as version 3")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    page.set_viewport_size(DESKTOP)

    # ---- 6. a reviewer and an analyst read the chart and the history but cannot adopt
    for role in ("reviewer", "analyst"):
        sign_out(page)
        sign_in(page, f"demo_{role}", password)
        page.goto(chart_path)
        expect(page.get_by_role("link", name="Limit history")).to_be_visible()
        expect(page.get_by_role("link", name="Adopt limits", exact=True)).to_have_count(0)
        page.goto(history_path)
        expect(page.get_by_text(re.compile(r"Version 2\s*101 to 102\.8"))).to_be_visible()
        assert page.goto(chart_path + "adopt/").status == 403
    sign_out(page)
    sign_in(page, "demo_client", password)
    for path in (chart_path, chart_path + "adopt/", history_path):
        assert page.goto(path).status == 403
    assert QCLimitVersion.objects.count() == 1
