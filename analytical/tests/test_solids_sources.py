"""A dry-weight result that takes its percent solids from the sample's own approved percent
solids result: the exact text and revision it used are kept, an ineligible or stale choice is
refused at save, and a later correction of the source is shown without changing anything saved.
All data is synthetic."""

from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from analytical import services as svc
from analytical import solids_sources, worksheets
from analytical.calculations import PLACES
from analytical.models import CalculationRule, Result, ResultRevision
from core.models import AuditEvent
from receipt.models import RequestedTest, Sample

from .test_calculation_pages import grid, stamp
from .test_calculations import errors_of, rule_for
from .test_prepared_calculations import SOURCE, extract, weighed
from .test_prepared_pages import EXTRACT

pytestmark = pytest.mark.django_db

D = Decimal


@pytest.fixture
def rules(soil):
    rule_for(soil["defs"]["Nitrate"], "solid_dry_mg_l")
    # Two decimal places: 81.6039... is reported as 81.60, a trailing zero that must survive.
    return rule_for(
        soil["defs"]["Solids"], "percent_solids", rounding_mode=PLACES, rounding_digits=2
    )


def approved_solids(soil, analyst, reviewer, **kw):
    result = soil["results"]["Solids"]
    revision = svc.enter_result(actor=analyst, result_id=result.pk, **weighed(**kw))
    svc.submit_result(actor=analyst, revision_id=revision.pk)
    svc.approve_result(actor=reviewer, revision_id=revision.pk, note="Synthetic review.")
    return ResultRevision.objects.get(pk=revision.pk)


def cited(source, **kw):
    """A dry-weight entry naming the source instead of typing a value and its source."""
    return extract(
        **{"percent_solids": None, "solids_reference": "", "solids_source_id": source.pk, **kw}
    )


def another_soil_sample(soil, analyst):
    first = soil["sample"]
    sample = Sample.objects.create(
        lab_id="VR-DEMO-S2",
        order=first.order,
        client_sample_id="DB-2",
        matrix="soil",
        collected_at=first.collected_at,
        received_at=first.received_at,
        received_by=first.received_by,
        collector_name="Synthetic Collector",
        cooler_temperature=D("4.0"),
        seal_condition="intact",
        preservation_check="ok",
        current_location="Bench",
        collection_location="Synthetic drying bed 2",
    )
    tests = [
        RequestedTest.objects.create(sample=sample, definition=soil["defs"][name])
        for name in ("Solids", "Nitrate")
    ]
    svc.add_tests_to_batch(
        actor=analyst, batch_id=soil["batch"].pk, requested_test_ids=[t.pk for t in tests]
    )
    return {t.definition_id: Result.objects.get(requested_test=t) for t in tests}


def test_the_dry_weight_result_keeps_the_exact_text_and_revision_it_used(
    soil, rules, analyst, reviewer
):
    source = approved_solids(soil, analyst, reviewer)
    assert (source.supplied_text, source.value) == ("81.60", D("81.6"))
    nitrate = soil["results"]["Nitrate"]
    rev = svc.enter_result(actor=analyst, result_id=nitrate.pk, **cited(source))
    assert rev.solids_source_id == source.pk
    # The same digits as the source, trailing zero included, and no binary float on the way.
    assert rev.percent_solids == D("81.60") and isinstance(rev.percent_solids, Decimal)
    reading = rev.worksheet.readings.get(key="percent_solids")
    assert (reading.supplied_text, reading.value) == ("81.60", D("81.60"))
    assert rev.solids_reference == (
        f"VR-DEMO-S1 percent solids result, batch {source.batch.number}, revision 1"
    )
    # The calculation is the one a typed 81.6 gives: 22.4 mg/kg at a limit of 0.609 mg/kg.
    assert (rev.supplied_text, rev.reporting_limit_applied) == ("22.4", D("0.609"))
    assert worksheets.reproduce(rev.worksheet).matches
    event = AuditEvent.objects.get(action="result.entered", object_id=str(rev.pk))
    assert event.after["solids_source"] == {
        "revision_id": source.pk,
        "result_id": source.result_id,
        "revision": 1,
        "batch": source.batch.number,
        "supplied_text": "81.60",
    }
    assert event.after["percent_solids"] == "81.6"  # the snapshot reports and exports read
    assert not rev.solids_source_corrected


def test_typing_a_value_and_its_source_still_saves_without_a_source(soil, rules, analyst, reviewer):
    approved_solids(soil, analyst, reviewer)
    rev = svc.enter_result(actor=analyst, result_id=soil["results"]["Nitrate"].pk, **extract())
    assert rev.solids_source is None
    assert (rev.percent_solids, rev.solids_reference) == (D("81.6"), SOURCE)


def refused(analyst, result, entry):
    before = ResultRevision.objects.count()
    with pytest.raises(ValidationError) as excinfo:
        svc.enter_result(actor=analyst, result_id=result.pk, **entry)
    assert ResultRevision.objects.count() == before
    return " ".join(errors_of(excinfo)["solids_source"])


def test_an_ineligible_or_stale_percent_solids_result_is_refused_at_save(
    soil, rules, analyst, reviewer, config
):
    nitrate = soil["results"]["Nitrate"]
    # Only entered: not offered, and refused when named anyway.
    solids = soil["results"]["Solids"]
    entered = svc.enter_result(actor=analyst, result_id=solids.pk, **weighed())
    assert not solids_sources.offered([soil["sample"].pk])
    assert "entered, not approved" in refused(analyst, nitrate, cited(entered))
    svc.submit_result(actor=analyst, revision_id=entered.pk)
    assert "submitted for review, not approved" in refused(analyst, nitrate, cited(entered))
    svc.approve_result(actor=reviewer, revision_id=entered.pk, note="Synthetic review.")
    source = ResultRevision.objects.get(pk=entered.pk)
    assert [r.pk for r in solids_sources.offered([soil["sample"].pk])[soil["sample"].pk]] == [
        source.pk
    ]
    # Typed beside a chosen result: one or the other.
    both = {**cited(source), "percent_solids": "81.6", "solids_reference": SOURCE}
    assert "not both" in refused(analyst, nitrate, both)
    assert "does not exist" in refused(analyst, nitrate, cited(source, solids_source_id=0))
    # Another sample's approved result.
    other = another_soil_sample(soil, analyst)
    other_solids = other[soil["defs"]["Solids"].pk]
    revision = svc.enter_result(actor=analyst, result_id=other_solids.pk, **weighed())
    svc.submit_result(actor=analyst, revision_id=revision.pk)
    svc.approve_result(actor=reviewer, revision_id=revision.pk, note="Synthetic review.")
    assert "another sample" in refused(analyst, nitrate, cited(revision))
    # A result of the sample not worked on the percent solids worksheet (the nitrate itself is
    # a dry-weight result; a test of its own cannot be its source either).
    zinc = soil["results"]["Zinc"]
    typed = svc.enter_result(
        actor=analyst,
        result_id=zinc.pk,
        supplied_text="12",
        reporting_limit_applied="5",
        dilution_factor="1",
        analysis_started_at=weighed()["analysis_started_at"],
        result_basis="wet",
    )
    svc.submit_result(actor=analyst, revision_id=typed.pk)
    svc.approve_result(actor=reviewer, revision_id=typed.pk, note="Synthetic review.")
    assert "percent solids worksheet" in refused(analyst, nitrate, cited(typed))
    # Corrected after the page was opened: the approved revision is no longer the latest.
    svc.enter_result(
        actor=analyst, result_id=solids.pk, **weighed(dry="29.5000", reason="Reweighed")
    )
    assert "corrected after this page was opened: revision 2" in refused(
        analyst, nitrate, cited(source)
    )
    assert not solids_sources.offered([soil["sample"].pk])


def test_a_qualified_percent_solids_result_is_not_a_source(soil, rules, analyst, reviewer):
    source = approved_solids(soil, analyst, reviewer, qualifier_codes=["J"])
    assert source.qualifiers and not solids_sources.offered([soil["sample"].pk])
    assert "qualified (J)" in refused(analyst, soil["results"]["Nitrate"], cited(source))


def test_a_non_detect_percent_solids_result_is_not_a_source(soil, rules, analyst, reviewer):
    # 81.60 % under a reporting limit of 99 %, reported as ND: approved, with no number to use.
    source = approved_solids(soil, analyst, reviewer, reporting_limit_applied="99", report_nd=True)
    assert (source.supplied_text, source.value) == ("ND", None)
    assert not solids_sources.offered([soil["sample"].pk])
    assert "not a number (ND)" in refused(analyst, soil["results"]["Nitrate"], cited(source))


def test_a_result_is_not_offered_or_accepted_as_its_own_source(
    soil, rules, analyst, reviewer, client
):
    source = approved_solids(soil, analyst, reviewer)
    solids, nitrate = soil["results"]["Solids"], soil["results"]["Nitrate"]
    # Its own current, approved revision passes every other check: only "itself" refuses it.
    own = weighed(solids_source_id=source.pk, reason="Synthetic: reweighed")
    assert "from itself" in refused(analyst, solids, own)
    found = solids_sources.offered([soil["sample"].pk])
    assert solids_sources.offered_to(solids, found) == []
    assert [r.pk for r in solids_sources.offered_to(nitrate, found)] == [source.pk]
    # The correction form does not list it for the percent solids result (the grid only takes
    # results that are not approved, so it never could), and lists it for the nitrate.
    client.force_login(analyst)
    form = client.get(reverse("analytical:result-detail", args=[solids.pk])).context["form"]
    assert dict(form.fields["solids_source"].widget.choices) == {
        "": "No approved percent solids result for this sample"
    }
    form = client.get(reverse("analytical:result-detail", args=[nitrate.pk])).context["form"]
    assert source.pk in dict(form.fields["solids_source"].widget.choices)


def test_a_typed_zero_beside_a_chosen_result_is_typed(soil, rules, analyst, reviewer):
    """A percent solids of zero is a typed value, as text or as a number: the entry is refused
    as "not both" rather than the chosen result quietly replacing it."""
    source = approved_solids(soil, analyst, reviewer)
    nitrate = soil["results"]["Nitrate"]
    for zero in (D("0"), 0, "0"):
        assert "not both" in refused(analyst, nitrate, cited(source, percent_solids=zero))
    assert not ResultRevision.objects.filter(result=nitrate).exists()


def test_a_file_import_cannot_name_a_source(soil, rules, analyst, reviewer):
    source = approved_solids(soil, analyst, reviewer)
    with pytest.raises(ValidationError, match="file import cannot name"):
        svc.enter_result(
            actor=analyst,
            result_id=soil["results"]["Nitrate"].pk,
            source=ResultRevision.Source.IMPORT,
            **cited(source),
        )


def test_eligibility_reads_the_stored_worksheet_not_the_current_rule(
    soil, rules, analyst, reviewer
):
    """A percent solids result stays a source when its test's rule is later withdrawn: what
    counts is the worksheet it was worked on."""
    source = approved_solids(soil, analyst, reviewer)
    CalculationRule.objects.filter(definition=soil["defs"]["Solids"]).update(is_active=False)
    # Eligibility reads the stored worksheet, not today's rule: still a source.
    assert solids_sources.offered([soil["sample"].pk])
    rev = svc.enter_result(actor=analyst, result_id=soil["results"]["Nitrate"].pk, **cited(source))
    assert rev.solids_source_id == source.pk


def test_a_later_correction_of_the_source_is_flagged_and_changes_nothing_saved(
    soil, rules, analyst, reviewer, client
):
    source = approved_solids(soil, analyst, reviewer)
    nitrate = soil["results"]["Nitrate"]
    rev = svc.enter_result(actor=analyst, result_id=nitrate.pk, **cited(source))
    svc.submit_result(actor=analyst, revision_id=rev.pk)
    saved = ResultRevision.objects.values().get(pk=rev.pk)
    svc.enter_result(
        actor=analyst,
        result_id=soil["results"]["Solids"].pk,
        **weighed(dry="29.5000", reason="Synthetic: reweighed the dried dish"),
    )
    rev = ResultRevision.objects.select_related("solids_source__result").get(pk=rev.pk)
    assert ResultRevision.objects.values().get(pk=rev.pk) == saved
    assert rev.solids_source_corrected and rev.percent_solids == D("81.60")
    assert worksheets.reproduce(rev.worksheet).matches
    # The reviewer sees it on the review grid and the result page; the source page says who
    # uses it.
    client.force_login(reviewer)
    review = client.get(reverse("analytical:review-batch", args=[soil["batch"].pk]))
    page = review.content.decode()
    assert "Source corrected" in page and "now has revision 2" in page
    assert f"/analytical/results/{source.result_id}/#revision-1" in page
    page = client.get(reverse("analytical:result-detail", args=[nitrate.pk])).content.decode()
    assert "Source corrected" in page and "81.60% solids" in page
    page = client.get(reverse("analytical:result-detail", args=[source.result_id])).content.decode()
    assert "Used as percent solids by" in page
    assert f"/analytical/results/{nitrate.pk}/#revision-1" in page
    # Approval is not held by the flag: the existing review and amendment process applies.
    svc.approve_result(actor=reviewer, revision_id=rev.pk, note="Source correction checked.")


def test_the_grid_offers_the_approved_result_and_saves_the_choice(
    soil, rules, analyst, reviewer, client
):
    source = approved_solids(soil, analyst, reviewer)
    nitrate = soil["results"]["Nitrate"]
    # Another sample's approved percent solids result, in the same batch.
    other_solids = another_soil_sample(soil, analyst)[soil["defs"]["Solids"].pk]
    other_source = svc.enter_result(actor=analyst, result_id=other_solids.pk, **weighed())
    svc.submit_result(actor=analyst, revision_id=other_source.pk)
    svc.approve_result(actor=reviewer, revision_id=other_source.pk, note="Synthetic review.")
    client.force_login(analyst)
    url = reverse("analytical:batch-entry", args=[soil["batch"].pk])
    response = client.get(url)
    forms = {f.initial["result_id"]: f for f in response.context["formset"]}
    choices = dict(forms[nitrate.pk].fields["solids_source"].widget.choices)
    assert choices[source.pk].startswith(f"81.60 % · batch {source.batch.number} · revision 1")
    assert "None: type the value and its source" in choices.values()
    typed = {k: v for k, v in EXTRACT.items() if k not in ("percent_solids", "solids_reference")}
    row = {**typed, "solids_source": str(source.pk)}
    # Corrected between opening the grid and saving: refused inline, the input is kept.
    svc.enter_result(
        actor=analyst,
        result_id=soil["results"]["Solids"].pk,
        **weighed(dry="29.5000", reason="Synthetic: reweighed"),
    )
    stale = client.post(url, grid(soil["batch"], [(nitrate, row)]))
    page = stale.content.decode()
    assert stale.status_code == 200 and "corrected after this page was opened" in page
    assert "1.84" in page and f'value="{source.pk}" selected' in page
    # The choice kept is named as the analyst saw it, never by its database id.
    kept = dict(stale.context["formset"][0].fields["solids_source"].widget.choices)[str(source.pk)]
    assert kept == f"{solids_sources.label(source)} (no longer offered)"
    assert kept.startswith(f"81.60 % · batch {source.batch.number} · revision 1")
    assert f"Percent solids result {source.pk}" not in page
    # A posted id no page offered for this sample is not described from the database.
    for crafted in (other_source.pk, 0):
        row["solids_source"] = str(crafted)
        refusal = client.post(url, grid(soil["batch"], [(nitrate, row)]))
        choices = dict(refusal.context["formset"][0].fields["solids_source"].widget.choices)
        assert choices[str(crafted)] == "A result that was not offered"
    assert not ResultRevision.objects.filter(result=nitrate).exists()
    # Approve the correction; the new revision is offered and saves.
    correction = ResultRevision.objects.get(result=soil["results"]["Solids"], number=2)
    svc.submit_result(actor=analyst, revision_id=correction.pk)
    svc.approve_result(actor=reviewer, revision_id=correction.pk, note="Synthetic review.")
    row["solids_source"] = str(correction.pk)
    assert client.post(url, grid(soil["batch"], [(nitrate, row)])).status_code == 302
    rev = ResultRevision.objects.get(result=nitrate)
    assert rev.solids_source_id == correction.pk and rev.percent_solids == D(
        correction.supplied_text
    )


def test_the_correction_form_takes_a_recorded_source(soil, rules, analyst, reviewer, client):
    source = approved_solids(soil, analyst, reviewer)
    nitrate = soil["results"]["Nitrate"]
    svc.enter_result(actor=analyst, result_id=nitrate.pk, **extract())
    client.force_login(analyst)
    url = reverse("analytical:result-detail", args=[nitrate.pk])
    form = client.get(url).context["form"]
    assert source.pk in dict(form.fields["solids_source"].widget.choices)
    assert not form.fields["percent_solids"].required  # a chosen result supplies it
    data = {
        **{k: v for k, v in EXTRACT.items() if k not in ("percent_solids", "solids_reference")},
        "analysis_started_at": stamp(),
        "reason": "Synthetic: use the recorded percent solids",
        "expected_revision": 1,
    }
    missing = client.post(url, data)
    assert "Percent solids is required by this calculation." in missing.content.decode()
    assert client.post(url, {**data, "solids_source": source.pk}).status_code == 302
    latest = ResultRevision.objects.get(result=nitrate, number=2)
    assert latest.solids_source_id == source.pk
    page = client.get(url).content.decode()
    assert f"/analytical/results/{source.result_id}/#revision-1" in page


def test_a_water_result_has_no_source_field(config, analyst, client):
    from .test_workflow import result_for, start

    batch = start(config, analyst)
    client.force_login(analyst)
    url = reverse("analytical:result-detail", args=[result_for(batch, "Lead").pk])
    assert "solids_source" not in client.get(url).context["form"].fields


def test_locks_take_the_cited_result_in_primary_key_order(soil, rules, analyst, reviewer):
    """Release locks results in primary-key order; entry locks the cited one with its own."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    source = approved_solids(soil, analyst, reviewer)
    nitrate = soil["results"]["Nitrate"]
    with CaptureQueriesContext(connection) as queries:
        svc.enter_result(actor=analyst, result_id=nitrate.pk, **cited(source))
    locks = [
        q["sql"]
        for q in queries.captured_queries
        if "FOR UPDATE" in q["sql"] and 'FROM "analytical_result"' in q["sql"]
    ]
    assert any(
        str(source.result_id) in sql and str(nitrate.pk) in sql and "ORDER BY" in sql
        for sql in locks
    )
