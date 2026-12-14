"""Percent solids taken from a result recorded here, for a soil result on a dry-weight basis.

An analyst can choose the sample's own percent solids result instead of typing the number and
where it came from. The choice is checked when the entry is saved (`cite`): a current, approved,
unqualified, numeric result of the same soil sample, worked on the percent solids worksheet, in
%, within the range the dry-weight correction accepts. The new revision keeps the exact text that
result reported and names its revision (ResultRevision.solids_source). Typing a value and its
source stays available for a determination recorded outside the system.

A later correction of the cited result changes nothing already saved: the citing revision keeps
its value and source revision, and the pages show that the source has a newer revision
(ResultRevision.solids_source_corrected). Choosing which recorded result applies is the
project's design (docs/product.md), not part of a method.
"""

from dataclasses import dataclass

from django.core.exceptions import ValidationError
from django.db.models import F

from .models import Result, ResultKind, ResultRevision
from .parsing import parse_decimal

FIELD = "solids_source"
CALCULATION = "percent_solids"  # the worksheet a source must have been worked on
UNIT = "%"


def eligible():
    """Revisions an entry may cite, for any sample: narrow it by sample."""
    return ResultRevision.objects.filter(
        status=ResultRevision.Status.APPROVED,
        number=F("result__latest_number"),
        result__status=Result.Status.APPROVED,
        matrix="soil",
        unit=UNIT,
        kind=ResultKind.DETECTED,
        value__gt=0,
        value__lte=100,
        qualifiers=[],
        worksheet__calculation=CALCULATION,
    )


def offered(sample_ids):
    """{sample id: [revision, …]} the entry pages offer, newest approval first."""
    found = {}
    for revision in (
        eligible()
        .filter(result__requested_test__sample_id__in=set(sample_ids))
        .select_related("batch", "result__requested_test")
        .order_by("-reviewed_at", "-pk")
    ):
        found.setdefault(revision.result.requested_test.sample_id, []).append(revision)
    return found


def offered_to(result, found):
    """What `offered` found for one result: its sample's revisions without its own, which
    `cite` would refuse (a result is never its own source)."""
    return [
        revision
        for revision in found.get(result.requested_test.sample_id, ())
        if revision.result_id != result.pk
    ]


def label(revision):
    """How a page names a source: its exact reported text, batch and revision."""
    approved = revision.reviewed_at.strftime("%Y-%m-%d") if revision.reviewed_at else ""
    return (
        f"{revision.supplied_text} % · batch {revision.batch.number} · revision "
        f"{revision.number}{f', approved {approved}' if approved else ''}"
    )


def kept_label(source_id, sample_id):
    """The label a posted choice had when it is no longer offered, so a refused entry shows the
    analyst the result they chose. None for an id that names no approved percent solids
    result of the sample, which no page ever offered."""
    pk = _pk(source_id)
    if pk is None:
        return None
    revision = (
        ResultRevision.objects.select_related("batch")
        .filter(
            pk=pk,
            result__requested_test__sample_id=sample_id,
            status=ResultRevision.Status.APPROVED,
            unit=UNIT,
            worksheet__calculation=CALCULATION,
        )
        .first()
    )
    return label(revision) if revision else None


def reference(revision, lab_id):
    """The source reference stored with the citing revision. Reports and exports show it as
    they show a typed one."""
    return (
        f"{lab_id} percent solids result, batch {revision.batch.number}, revision {revision.number}"
    )


def source_result_id(source_id):
    """The result a posted source names, or None: for taking locks before the checks."""
    pk = _pk(source_id)
    if pk is None:
        return None
    return ResultRevision.objects.filter(pk=pk).values_list("result_id", flat=True).first()


def _pk(source_id):
    if source_id in (None, ""):
        return None
    try:
        return int(str(source_id).strip())
    except ValueError:
        return None


@dataclass
class Cited:
    revision: ResultRevision
    percent_solids: str  # the exact text the source reported
    reference: str


def _refuse(message):
    raise ValidationError({FIELD: [message]})


def cite(*, result, source_id, percent_solids=None, solids_reference=""):
    """Check the percent solids result an entry names, at save. The caller holds the entry's
    transaction and has locked the source's Result row, so a correction cannot land between
    these checks and the commit. Every refusal is a ValidationError under the form field."""
    if source_id in (None, ""):
        return None
    pk = _pk(source_id)
    if pk is None:
        _refuse("Choose a percent solids result from the list.")
    # A typed zero is typed (the test clean_basis uses): it must not let the choice win quietly.
    typed = percent_solids is not None and str(percent_solids).strip() != ""
    if typed or str(solids_reference or "").strip():
        _refuse(
            "Choose a recorded result or type a value and its source, not both. Clear the "
            "typed value and source to use the recorded result."
        )
    source = (
        ResultRevision.objects.select_related("result__requested_test__sample", "batch")
        .filter(pk=pk)
        .first()
    )
    if source is None:
        _refuse("That percent solids result does not exist. Reload the page and choose again.")
    sample = result.requested_test.sample
    if source.result_id == result.pk:
        _refuse("A result cannot take its percent solids from itself.")
    if source.result.requested_test.sample_id != sample.pk:
        _refuse(
            f"That percent solids result is for another sample. Choose one recorded for "
            f"{sample.lab_id}."
        )
    worksheet = getattr(source, "worksheet", None)  # the reverse accessor raises AttributeError
    if worksheet is None or worksheet.calculation != CALCULATION or source.unit != UNIT:
        _refuse(
            "That result was not worked on the percent solids worksheet in %, so it cannot be "
            "used as the percent solids."
        )
    if source.number != source.result.latest_number:
        _refuse(
            f"That percent solids result was corrected after this page was opened: revision "
            f"{source.result.latest_number} is now its latest. Reload the page and choose again."
        )
    if source.status != ResultRevision.Status.APPROVED or source.result.status != (
        Result.Status.APPROVED
    ):
        _refuse(
            f"That percent solids result is {source.get_status_display().lower()}, not "
            "approved. Use it once a reviewer approves it, or type a value and its source."
        )
    if source.qualifiers:
        codes = ", ".join(q.get("code", "") for q in source.qualifiers)
        _refuse(
            f"That percent solids result is qualified ({codes}). Only an unqualified result "
            "can be used."
        )
    if source.kind != ResultKind.DETECTED or source.value is None:
        _refuse("That percent solids result is not a number (ND), so it cannot be used.")
    if not 0 < source.value <= 100:
        _refuse(
            f"That percent solids result is {source.supplied_text} %; the percent solids must be "
            "greater than 0 and at most 100."
        )
    try:
        exact = parse_decimal(source.supplied_text, "Percent solids")
    except ValidationError:
        exact = None
    if exact != source.value:
        _refuse("That percent solids result's text and value differ, so it cannot be used.")
    return Cited(source, source.supplied_text, reference(source, sample.lab_id))


def audit(cited):
    return {
        "revision_id": cited.revision.pk,
        "result_id": cited.revision.result_id,
        "revision": cited.revision.number,
        "batch": cited.revision.batch.number,
        "supplied_text": cited.percent_solids,
    }
