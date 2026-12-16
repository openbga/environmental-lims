from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from analytical import services as analytical
from analytical.models import Result, ResultBasis
from receipt.models import ProjectReportingLimit
from receipt.reporting_limits import compare, save_requirement
from reporting.content import assemble
from reporting.services import release_report, update_report

from .test_subcontract_release import accept, enter, subcontracted_sample

pytestmark = pytest.mark.django_db

FLAG = "Above required reporting limit"
SOURCE = "Synthetic project specification"


def requirement(world, people, **overrides):
    return save_requirement(
        actor=people["pm"],
        project_id=world["project_a"].pk,
        reason="Synthetic requirement",
        values={
            "analyte": world["definition"].analyte,
            "matrix": "water",
            "unit": "mg/L",
            "basis": "",
            "limit": Decimal("0.005"),
            "source": SOURCE,
        }
        | overrides,
    )


def test_staff_pages_recheck_requirements_without_altering_release(client, world, people):
    report = world["report_a"]
    other_report = world["report_b"]
    report_url = reverse("reporting:report-detail", args=[report.pk])
    preview_url = reverse("reporting:report-preview", args=[report.pk])
    result = Result.objects.get(requested_test__sample=world["sample_a"])
    result_url = reverse("analytical:result-detail", args=[result.pk])
    client.force_login(people["reviewer"])

    assert FLAG not in client.get(result_url).content.decode()
    original = assemble(report)
    rule = requirement(world, people)
    assert FLAG in client.get(result_url).content.decode()
    assert FLAG in client.get(report_url).content.decode()
    assert SOURCE not in client.get(preview_url).content.decode()
    assert (
        FLAG
        not in client.get(
            reverse("reporting:report-detail", args=[other_report.pk])
        ).content.decode()
    )
    assert assemble(report).fingerprint == original.fingerprint
    assert original.releasable

    correction = analytical.enter_result(
        actor=people["analyst"],
        result_id=result.pk,
        supplied_text="0.150",
        reporting_limit_applied="0.100",
        dilution_factor="10",
        analysis_started_at=timezone.now(),
        reason="Synthetic dilution correction",
        expected_revision=result.latest_number,
    )
    analytical.submit_result(actor=people["analyst"], revision_id=correction.pk)
    review_url = reverse("analytical:review-batch", args=[correction.batch_id])
    page = client.get(review_url)
    assert FLAG in page.content.decode()
    assert page.context["items"][0]["ready"]
    assert FLAG in client.get(report_url).content.decode()
    response = client.post(review_url, {"revisions": correction.pk, "action": "approve"})
    assert response.status_code == 302
    correction.refresh_from_db()
    assert correction.status == "approved"

    current = assemble(report)
    issued = release_report(
        actor=people["approver"], report_id=report.pk, expected_fingerprint=current.fingerprint
    )
    stored_pdf, stored_snapshot = bytes(issued.file.pdf), issued.file.snapshot
    save_requirement(
        actor=people["pm"],
        project_id=world["project_a"].pk,
        pk=rule.pk,
        expected_revision=rule.revision,
        reason="New contract limit",
        values={
            "analyte": rule.analyte,
            "matrix": rule.matrix,
            "basis": rule.basis,
            "unit": rule.unit,
            "limit": Decimal("0.100"),
            "source": rule.source,
        },
    )
    observed = client.get(result_url).context["revisions"]
    assert not any(revision.limit_notes for revision in observed)
    assert SOURCE not in client.get(report_url).content.decode()
    issued.file.refresh_from_db()
    assert issued.file.snapshot == stored_snapshot
    assert bytes(issued.file.pdf) == stored_pdf
    assert SOURCE not in str(stored_snapshot)
    client.force_login(world["user_a"])
    assert (
        SOURCE not in client.get(reverse("portal:report-detail", args=[report.pk])).content.decode()
    )


@pytest.mark.parametrize(
    ("matrix", "basis", "unit", "applied", "observed_basis", "message"),
    [
        ("water", "", "mg/L", "0.005", ResultBasis.UNKNOWN, None),
        ("wastewater", "", "mg/L", "0.0050000001", ResultBasis.UNKNOWN, ""),
        ("water", "", "mg/L", "0.0050000001", ResultBasis.NA, ""),
        ("water", "", "ug/L", "0.01", ResultBasis.NA, "The unit differs."),
        ("soil", "dry", "mg/L", "0.01", ResultBasis.DRY, ""),
        ("soil", "wet", "mg/L", "0.01", ResultBasis.DRY, "The soil reporting basis differs."),
        ("soil", "dry", "mg/L", "0.01", "", "The soil reporting basis is unavailable."),
    ],
)
def test_exact_limit_and_scope_comparison(matrix, basis, unit, applied, observed_basis, message):
    requirement = ProjectReportingLimit(
        matrix=matrix, basis=basis, unit="mg/L", limit=Decimal("0.005")
    )
    notes = compare([requirement], Decimal(applied), unit, observed_basis)
    assert [note.mismatch for note in notes] == ([] if message is None else [message])


def test_draft_readiness_uses_subcontract_limit(client, world, people):
    sample, contract = subcontracted_sample(world, people)
    source = enter(contract, people, "0.00021")
    accept(contract, source, people)
    report = world["report_a"]
    update_report(
        actor=people["pm"],
        report_id=report.pk,
        expected_revision=report.revision,
        title=report.title,
        samples=[sample],
    )
    client.force_login(people["approver"])
    url = reverse("reporting:report-detail", args=[report.pk])
    requirement(world, people, limit=Decimal("0.0001"))
    response = client.get(url)
    row = response.context["assembly"].samples[0].tests[0]
    assert row.limit_notes[0].applied == source.reporting_limit
    assert row.limit_notes[0].unit == source.unit
    assert response.context["assembly"].releasable
    assert FLAG in response.content.decode()


def test_calculation_unit_spellings_apply_to_requirements():
    requirement = ProjectReportingLimit(matrix="water", unit="ug/L", limit=Decimal("0.005"))
    for unit in ("ug/L", "µg/L", "μg/L"):
        (note,) = compare([requirement], Decimal("0.01"), unit, ResultBasis.NA)
        assert not note.mismatch
    (note,) = compare([requirement], Decimal("0.01"), "UG/L", ResultBasis.NA)
    assert note.mismatch == "The unit differs."
