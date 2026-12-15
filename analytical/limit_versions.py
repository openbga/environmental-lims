"""QC limit versions: the version in force, changing it, and adopting one from a control chart.

Two ways change a limit, and they differ on purpose:

* The configuration form and the CSV setup import change the version in force now (`change`).
  Evaluation reads limits when it is asked, so every current QC measurement that version covers,
  on open and closed batches, is judged against the changed bounds from then on, and a failure
  holds release of approved results (analytical.eligibility.release_blockers).
* Adopting from a control chart (`adopt`) adds a version with an effective time no earlier than
  the adoption. QC analyzed before that time keeps the version then in force, its evaluation and
  any recorded disposition. A version that is no longer in force cannot be changed.

While an adopted version waits for a future effective time, the form and the import keep changing
the version in force until then; the waiting version takes effect as adopted.
"""

import copy
import json
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from accounts.roles import require_role
from catalog.models import Method
from core.audit import record_event
from core.concurrency import check_original_state

from . import charts
from .models import QCLimit, QCLimitVersion
from .qc import LimitTimeline, LimitVersion, plain, trim

# Fewest selected points an adoption is saved from: a standard deviation needs two values. Fewer
# than charts.MIN_BASELINE_POINTS is shown with a notice, never refused.
MIN_ADOPTION_POINTS = 2
STALE = (
    "The limits in force changed after this page showed them. Nothing was saved. Review the "
    "limits in force and the figures below, then adopt again."
)


def timeline_of(row, versions=None):
    """The versions of `row`, an unchanged QCLimit row (not one returned by `show`)."""
    versions = row.versions.all() if versions is None else versions
    return LimitTimeline(
        (
            LimitVersion(row.pk, 1, row.lower, row.upper, row.is_active),
            *(
                LimitVersion(row.pk, v.number, v.lower, v.upper, v.is_active, v.effective_at, v.pk)
                for v in sorted(versions, key=lambda v: v.number)
            ),
        )
    )


def waiting(timeline, now):
    """Adopted versions that take effect after `now`, earliest first."""
    return sorted(
        (
            v
            for v in timeline.versions
            if v.effective_at is not None
            and v.effective_at > now
            and not timeline.never_in_force(v)
        ),
        key=lambda v: v.effective_at,
    )


def show(row, now=None, versions=None):
    """Give `row` the bounds and active switch of the version in force now, for a form or a list,
    and return it. Sets `shown_version`, `timeline` and `waiting`. The configuration form and the
    import edit this copy and save it through analytical.services.save_config, which writes the
    change to the version in force; QCLimit.save refuses the copy of an adopted version."""
    now = now or timezone.now()
    row.timeline = timeline_of(row, versions)
    row.shown_version = row.timeline.at(now)
    row.waiting = waiting(row.timeline, now)
    row.version_text = str(row.shown_version.number)
    row.lower, row.upper = row.shown_version.bounds
    row.is_active = row.shown_version.is_active
    return row


def state_token(timeline, now):
    """Opaque token of everything an adoption depends on: every version's bounds, active switch
    and effective time, and which version is in force."""
    payload = [
        [v.limit_id, v.number, _text(v.lower), _text(v.upper), v.is_active, str(v.effective_at)]
        for v in timeline.versions
    ] + [timeline.at(now).number]
    return salted_hmac(
        "analytical.qc_limit_versions", json.dumps(payload), algorithm="sha256"
    ).hexdigest()


def _text(value):
    """Exact Decimal text without storage-only zeros; the numeric value is unchanged."""
    return None if value is None else trim(value)


def _figures(figures):
    if figures is None:
        return None
    control = figures["control"]
    return {
        "n": figures["n"],
        "mean": _text(figures["mean"]),
        "sd": _text(figures["sd"]),
        "lower": _text(control[0]) if control else None,
        "upper": _text(control[1]) if control else None,
    }


def figures_json(figures):
    """charts.selection_statistics as exact text, the form kept with an adopted version."""
    return {
        "selected": _figures(figures["selected"]),
        "without_suspect": _figures(figures["without_suspect"]),
    }


def comparison(basis, lower, upper):
    """Rows of the table that sets the calculation beside limits: (label, all selected points,
    without the suspect points, limit). `basis` holds figures_json; `lower` and `upper` are the
    limits to compare with. Figures are shown to six decimal places; the stored text is exact."""

    def shown(figures, key):
        if figures is None:
            return ""
        if figures[key] is None:
            return "needs two points" if figures["n"] < 2 else "—"
        return plain(Decimal(figures[key]))

    selected, without = basis["selected"], basis["without_suspect"]
    rows = [
        ("Points", str(selected["n"]), str(without["n"]) if without else "", ""),
        ("Mean", shown(selected, "mean"), shown(without, "mean"), ""),
        ("Sample standard deviation", shown(selected, "sd"), shown(without, "sd"), ""),
        (
            "Lower: mean − 3 standard deviations",
            shown(selected, "lower"),
            shown(without, "lower"),
            "none" if lower is None else trim(Decimal(lower)),
        ),
        (
            "Upper: mean + 3 standard deviations",
            shown(selected, "upper"),
            shown(without, "upper"),
            "none" if upper is None else trim(Decimal(upper)),
        ),
    ]
    return rows


def _snapshot(row, version):
    """Audit snapshot of a limit as in force: the fields the form shows, with the version."""
    from .services import _snapshot as fields

    return {**fields(row), "version": version.number}


@transaction.atomic
def change(*, actor, old, instance, reason, expected_state):
    """Change an existing limit from the configuration form or the import: the version in force
    now. `old` is the locked row and `instance` the row as it should read. Called by
    analytical.services.save_config, which has authorized the actor and locked the methods."""
    from .services import _snapshot as fields

    now = timezone.now()
    versions = list(QCLimitVersion.objects.select_for_update().filter(limit=old).order_by("number"))
    before_row = show(copy.copy(old), now, versions)
    current = before_row.shown_version
    check_original_state(before_row, expected_state)
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError({"reason": "Give the reason for this change."})
    if versions and any(
        getattr(instance, name) != getattr(old, name)
        for name in ("definition_id", "phase", "qc_type", "measure")
    ):
        raise ValidationError(
            "This limit has versions adopted from its control chart, so its test, phase, QC type "
            "and measure cannot change. Add a separate limit instead."
        )
    instance.full_clean()
    if current.pk is None:
        # Version 1 is the row itself: saved as before limits had versions.
        instance.shown_version = None
        before = fields(old)
        instance.save()
        after = fields(instance)
        if versions:
            before, after = {**before, "version": 1}, {**after, "version": 1}
    else:
        shown = getattr(instance, "shown_version", None)
        if shown is None or shown.pk != current.pk:
            raise ValidationError(
                "The version in force changed. Reload and compare the current values before "
                "saving again."
            )
        before = _snapshot(before_row, current)
        version = next(v for v in versions if v.pk == current.pk)
        version.lower, version.upper, version.is_active = (
            instance.lower,
            instance.upper,
            instance.is_active,
        )
        version.save(update_fields=["lower", "upper", "is_active"])
        if instance.basis != old.basis:
            QCLimit.objects.filter(pk=old.pk).update(basis=instance.basis)
        after = _snapshot(instance, current)
    record_event(
        actor=actor,
        action="config.qclimit.updated",
        obj=old,
        before=before,
        after=after,
        reason=reason,
    )
    return instance


@transaction.atomic
def adopt(
    *,
    actor,
    limit_id,
    lower,
    upper,
    reason,
    effective_at,
    measurement_ids,
    suspect_ids,
    expected_state,
):
    """Adopt limits from selected control chart points as a new version of a limit.

    The bounds are the laboratory's choice and may differ from the calculation. The version takes
    effect at `effective_at` (None: now), never earlier than the adoption, so it changes nothing
    for QC analyzed before it. Refused when no limit is in force, or when the limits in force
    changed after the page showed them (`expected_state` from `state_token`)."""
    from .services import CONFIG_ROLES

    require_role(actor, *CONFIG_ROLES)
    found = QCLimit.objects.select_related("definition").filter(pk=limit_id).first()
    if found is None:
        raise ValidationError("This QC limit no longer exists.")
    # The lock order of analytical.services.save_config: the method, then the limit.
    list(Method.objects.select_for_update().filter(pk=found.definition.method_id))
    limit = (
        QCLimit.objects.select_for_update(of=("self",))
        .select_related("definition__analyte")
        .get(pk=limit_id)
    )
    versions = list(QCLimitVersion.objects.filter(limit=limit).order_by("number"))
    now = timezone.now()
    timeline = timeline_of(limit, versions)
    if not constant_time_compare(state_token(timeline, now), expected_state or ""):
        raise ValidationError(STALE)
    current = timeline.at(now)
    if not current.is_active:
        raise ValidationError(
            "No limit is in force for this chart. Set one on the QC configuration page first."
        )
    errors = {}
    reason = (reason or "").strip()
    if not reason:
        errors["reason"] = ["Give the reason for adopting these limits."]
    effective_at = effective_at or now
    if effective_at < now:
        errors["effective_at"] = [
            "The effective time cannot be earlier than the adoption. Leave it blank to take "
            "effect when you save."
        ]
    if lower is None and upper is None:
        errors["lower"] = ["Set a lower limit, an upper limit or both."]
    elif lower is not None and upper is not None and lower > upper:
        errors["lower"] = ["The lower limit cannot exceed the upper limit."]
    series = charts.build_series(
        limit.definition, limit.qc_type, limit.measure, baseline=0, phase=limit.phase
    )
    plotted = {p.measurement_id: p for p in series.points}
    selected_ids = list(dict.fromkeys(measurement_ids))
    selection = []
    if any(pk not in plotted for pk in selected_ids):
        selection.append(
            "A selected point is no longer a current point of this chart: its QC measurement was "
            "corrected or cannot be plotted. Select the points again."
        )
    elif len(selected_ids) < MIN_ADOPTION_POINTS:
        selection.append(
            f"Select at least {MIN_ADOPTION_POINTS} points: a standard deviation needs two."
        )
    if selection:
        errors["__all__"] = selection
    if errors:
        raise ValidationError(errors)
    suspects = set(suspect_ids) & set(selected_ids)
    points = sorted((plotted[pk] for pk in selected_ids), key=lambda p: (p.when, p.measurement_id))
    figures = charts.selection_statistics(points, suspects)
    version = QCLimitVersion.objects.create(
        limit=limit,
        number=timeline.versions[-1].number + 1,
        lower=lower,
        upper=upper,
        effective_at=effective_at,
        adopted_at=now,
        adopted_by=actor,
        reason=reason,
        basis={
            "adopted": {"lower": _text(lower), "upper": _text(upper)},
            "in_force": {
                "version": current.number,
                "lower": _text(current.lower),
                "upper": _text(current.upper),
            },
            "unit": series.unit,
            "points": [
                {
                    "measurement_id": p.measurement_id,
                    "qc_sample": p.qc_sample,
                    "batch": p.batch,
                    "analysed_at": p.when.isoformat(),
                    "observed_text": p.observed_text,
                    "value": _text(p.value),
                    "suspect": p.measurement_id in suspects,
                }
                for p in points
            ],
            **figures_json(figures),
        },
    )
    record_event(
        actor=actor,
        action="config.qclimit.adopted",
        obj=limit,
        before={
            "version": current.number,
            "lower": _text(current.lower),
            "upper": _text(current.upper),
        },
        after={
            "version": version.number,
            "lower": _text(lower),
            "upper": _text(upper),
            "effective_at": effective_at.isoformat(),
            "points": len(points),
            "suspect": len(suspects),
        },
        reason=reason,
    )
    return version


def range_text(lower, upper, unit=""):
    """Limits as people read them: "85 to 115 %", "at most 0.005 mg/L"."""
    if lower is not None and upper is not None:
        text = f"{trim(lower)} to {trim(upper)}"
    elif lower is not None:
        text = f"at least {trim(lower)}"
    elif upper is not None:
        text = f"at most {trim(upper)}"
    else:
        return ""
    return f"{text} {unit}".strip()


def history(limit, now=None):
    """Every version of `limit`, newest first, as the limit history shows it: its bounds, when it
    is or was in force, and for an adopted version who adopted it, when, why and from which
    points. `limit` is an unchanged QCLimit row."""
    now = now or timezone.now()
    rows = {v.pk: v for v in limit.versions.select_related("adopted_by")}
    timeline = timeline_of(limit, rows.values())
    in_force = timeline.at(now)
    out = []
    for version in reversed(timeline.versions):
        until = timeline.until(version)
        if timeline.never_in_force(version):
            state = "never"
        elif version.number == in_force.number:
            state = "in_force"
        elif version.effective_at is not None and version.effective_at > now:
            state = "waiting"
        else:
            state = "superseded"
        row = rows.get(version.pk)
        replaced_by = (
            min(
                (v for v in timeline.versions if v.number > version.number),
                key=lambda v: (v.effective_at, v.number),
            )
            if until is not None
            else None
        )
        out.append(
            {
                "version": version,
                "state": state,
                "until": until,
                "replaced_by": replaced_by.number if replaced_by else None,
                "row": row,
                "points": row.basis["points"] if row else [],
                "basis": row.basis if row else None,
            }
        )
    return out
