"""Staff advisory checks and audited project reporting requirements."""

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction

from accounts.roles import require_role
from analytical.calculations import same_unit, unit_spelling
from analytical.models import ResultBasis
from core.audit import record_event, snapshot

from .models import Project, ProjectReportingLimit, Sample

FIELDS = ("analyte", "matrix", "unit", "basis", "limit", "source")


@transaction.atomic
def save_requirement(*, actor, project_id, reason, values=None, pk=None, expected_revision=None):
    require_role(actor, "project_manager")
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError({"reason": "Enter a reason."})

    # Serialize changes and new requirements within the project, including duplicate checks.
    project = Project.objects.select_for_update().get(pk=project_id)
    requirement = ProjectReportingLimit(project=project)
    before = {}
    if pk is not None:
        requirement = project.reporting_limits.get(pk=pk)
        if not requirement.is_active or requirement.revision != expected_revision:
            raise ValidationError("This requirement changed. Reload and review the current values.")
        before = _audit_values(requirement)
        requirement.revision += 1

    if values is None:
        requirement.is_active = False
        action = "ended"
    else:
        for name in FIELDS:
            setattr(requirement, name, values[name])
        requirement.unit = unit_spelling(requirement.unit)
        action = "changed" if pk is not None else "added"

    requirement.full_clean()
    requirement.save()
    record_event(
        actor=actor,
        action=f"project_reporting_limit.{action}",
        obj=requirement,
        before=before,
        after=_audit_values(requirement),
        reason=reason,
    )
    return requirement


def _audit_values(requirement):
    return {
        **snapshot(requirement),
        "analyte_name": requirement.analyte.name,
        "matrix_label": requirement.get_matrix_display(),
        "basis_label": requirement.get_basis_display(),
    }


@dataclass(frozen=True)
class LimitNote:
    requirement: ProjectReportingLimit
    applied: Decimal | None
    unit: str
    mismatch: str = ""


def active_requirements(project_ids):
    grouped = defaultdict(list)
    for requirement in ProjectReportingLimit.objects.filter(
        project_id__in=project_ids, is_active=True
    ).order_by("unit", "basis", "pk"):
        grouped[requirement.project_id, requirement.analyte_id, requirement.matrix].append(
            requirement
        )
    return grouped


def result_notes(requirements, project_id, revision):
    return compare(
        requirements.get((project_id, revision.definition.analyte_id, revision.matrix), ()),
        revision.reporting_limit_applied,
        revision.unit,
        revision.result_basis,
    )


def compare(requirements, applied, unit, basis):
    matches, mismatches = [], []
    for requirement in requirements:
        mismatch = ""
        if not same_unit(unit, requirement.unit):
            mismatch = "The unit differs."
        elif requirement.matrix == Sample.Matrix.SOIL and basis != requirement.basis:
            mismatch = (
                "The soil reporting basis differs."
                if basis in (ResultBasis.WET, ResultBasis.DRY)
                else "The soil reporting basis is unavailable."
            )
        elif applied is None:
            mismatch = "The result has no reporting limit."

        note = LimitNote(requirement, applied, unit, mismatch)
        if mismatch:
            mismatches.append(note)
        else:
            matches.append(note)

    if matches:
        return [note for note in matches if note.applied > note.requirement.limit]
    return mismatches
