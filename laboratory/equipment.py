"""Equipment register with append-only calibration and maintenance events.

The lab decides when the next calibration or maintenance is due and records that date on each
event; this module never proposes an interval. The current due date for a kind is the one on the
latest event that has not been corrected.
"""

from dataclasses import dataclass
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from core.audit import record_event
from core.workspaces import current_lab_id

from .calibration import (
    failure_tail,
    latest_counted_calibration,
    open_failure_review,
    pending_calibration,
    return_blockers,
    unresolved_failures,
)
from .common import active_staff, check_revision, need_reason, not_future, state
from .evidence import evidence_fields
from .models import Equipment, EquipmentEvent, EquipmentSetting
from .permissions import EQUIPMENT_MANAGER_ROLES, EQUIPMENT_ROLES, SETTING_ROLES, require_role

EQUIPMENT_FIELDS = [
    "asset_id",
    "name",
    "equipment_type",
    "manufacturer",
    "model",
    "serial_number",
    "location",
    "status",
    "notes",
    "storage_temperature_min",
    "storage_temperature_max",
]
EVENT_FIELDS = [
    "equipment",
    "kind",
    "performed_on",
    "performed_by",
    "performed_by_external",
    "outcome",
    "reference",
    "description",
    "next_due_on",
    "temperature_correction",
    "corrects",
    "correction_reason",
    "evidence_name",
    "evidence_sha256",
]
OUTCOMES = {
    EquipmentEvent.Kind.CALIBRATION: {"acceptable", "not_acceptable"},
    EquipmentEvent.Kind.MAINTENANCE: {"completed", "not_acceptable"},
}


@transaction.atomic
def save_equipment(*, actor, equipment_id=None, expected_revision=None, reason="", **data):
    """Register an asset or edit its descriptive details. Status changes use `set_status`."""
    require_role(actor, *EQUIPMENT_MANAGER_ROLES)
    data["asset_id"] = (data.get("asset_id") or "").strip()
    if (
        Equipment.objects.filter(asset_id__iexact=data["asset_id"])
        .exclude(pk=equipment_id)
        .exists()
    ):
        raise ValidationError({"asset_id": "This asset ID is already registered."})
    if equipment_id is None:
        obj = Equipment(created_by=actor, **data)
        before = {}
    else:
        obj = Equipment.objects.select_for_update().get(pk=equipment_id)
        check_revision(obj, expected_revision, "equipment record")
        if data.get("status", obj.status) != obj.status:
            raise ValidationError({"status": "Change the status with Change status."})
        reason = need_reason(reason)
        before = state(obj, EQUIPMENT_FIELDS)
        for key, value in data.items():
            setattr(obj, key, value)
        obj.revision += 1
    obj.full_clean(exclude=["created_by"])
    try:
        with transaction.atomic():
            obj.save()
    except IntegrityError as exc:  # a concurrent save took the asset ID after the check
        raise ValidationError({"asset_id": "This asset ID is already registered."}) from exc
    record_event(
        actor=actor,
        action="equipment.updated" if before else "equipment.registered",
        obj=obj,
        before=before,
        after=state(obj, EQUIPMENT_FIELDS),
        reason=reason,
    )
    return obj


@transaction.atomic
def set_status(*, actor, equipment_id, expected_revision, status, reason):
    require_role(actor, *EQUIPMENT_MANAGER_ROLES)
    reason = need_reason(reason)
    obj = Equipment.objects.select_for_update().get(pk=equipment_id)
    check_revision(obj, expected_revision, "equipment record")
    if status not in Equipment.Status.values:
        raise ValidationError({"status": "Choose a valid status."})
    if status == obj.status:
        raise ValidationError({"status": "The equipment already has this status."})
    if status == Equipment.Status.IN_SERVICE:
        blockers = return_blockers(obj)
        if blockers:
            raise ValidationError({"status": " ".join(blockers)})
    before = state(obj, EQUIPMENT_FIELDS)
    obj.status = status
    obj.revision += 1
    obj.save(update_fields=["status", "revision"])
    record_event(
        actor=actor,
        action="equipment.status_changed",
        obj=obj,
        before=before,
        after=state(obj, EQUIPMENT_FIELDS),
        reason=reason,
    )
    return obj


@transaction.atomic
def record_equipment_event(
    *,
    actor,
    equipment_id,
    kind,
    performed_on,
    outcome,
    performed_by=None,
    performed_by_external="",
    reference="",
    description="",
    next_due_on=None,
    temperature_correction=None,
    evidence=None,
    corrects_id=None,
    correction_reason="",
):
    """Append a calibration/maintenance event, or a correction that supersedes an earlier one.

    A thermometer's calibration may carry its correction in °C, stored exactly as entered."""
    require_role(actor, *EQUIPMENT_ROLES)
    equipment = Equipment.objects.select_for_update().get(pk=equipment_id)
    if equipment.status == Equipment.Status.RETIRED:
        raise ValidationError(
            "This equipment is retired. Return it to service to record more events."
        )
    if kind not in OUTCOMES:
        raise ValidationError({"kind": "Choose calibration or maintenance."})
    if outcome not in OUTCOMES[kind]:
        raise ValidationError({"outcome": "This outcome does not apply to that kind of event."})
    not_future(performed_on, "performed_on", "The date performed")
    if next_due_on and next_due_on < performed_on:
        raise ValidationError({"next_due_on": "The next due date is before the date performed."})
    if temperature_correction is not None:
        check_temperature_correction(equipment, kind, temperature_correction)
    performed_by_external = (performed_by_external or "").strip()
    if performed_by is not None:
        performed_by = active_staff(performed_by, "performed_by", "performer")
    elif not performed_by_external:
        raise ValidationError(
            {"performed_by": "Name who performed it: a staff member or an outside provider."}
        )
    corrected = None
    if corrects_id:
        corrected = EquipmentEvent.objects.select_for_update().get(pk=corrects_id)
        if corrected.equipment_id != equipment.pk or corrected.kind != kind:
            raise ValidationError("A correction must be for the same equipment and kind of event.")
        if EquipmentEvent.objects.filter(corrects=corrected).exists():
            raise ValidationError("This event was already corrected. Correct the newer record.")
        correction_reason = need_reason(correction_reason, "correction_reason")
    event = EquipmentEvent(
        equipment=equipment,
        kind=kind,
        performed_on=performed_on,
        performed_by=performed_by,
        performed_by_external=performed_by_external,
        outcome=outcome,
        reference=(reference or "").strip(),
        description=(description or "").strip(),
        next_due_on=next_due_on,
        temperature_correction=temperature_correction,
        corrects=corrected,
        correction_reason=correction_reason if corrected else "",
        recorded_by=actor,
        **evidence_fields(evidence),
    )
    event.full_clean(exclude=["recorded_by"])
    event.save()
    record_event(
        actor=actor,
        action="equipment.event_corrected" if corrected else f"equipment.{kind}_recorded",
        obj=equipment,
        before={},
        after={"event": event.pk, **state(event, EVENT_FIELDS)},
        reason=correction_reason if corrected else "",
    )
    if kind == EquipmentEvent.Kind.CALIBRATION and outcome == EquipmentEvent.Outcome.NOT_ACCEPTABLE:
        _failed_calibration(actor, equipment, event)
    return event


CORRECTION_PLACES = 3
CORRECTION_LIMIT = Decimal(1000)  # max_digits 6 with 3 decimal places


def check_temperature_correction(equipment, kind, value):
    """A correction belongs to a thermometer's calibration and is an exact decimal the field
    stores without rounding; anything else is refused, never rounded."""
    field = "temperature_correction"
    if kind != EquipmentEvent.Kind.CALIBRATION:
        raise ValidationError({field: "Only a calibration carries a thermometer correction."})
    if not equipment.is_thermometer:
        raise ValidationError(
            {
                field: "Only a thermometer's calibration carries a correction. The equipment "
                "type of this asset does not name a thermometer."
            }
        )
    if (
        not isinstance(value, Decimal)
        or not value.is_finite()
        # The magnitude first: quantizing a huge value raises InvalidOperation.
        or abs(value) >= CORRECTION_LIMIT
        or value != value.quantize(Decimal(1).scaleb(-CORRECTION_PLACES))
    ):
        raise ValidationError({field: CORRECTION_MESSAGE})


CORRECTION_MESSAGE = (
    "Enter the correction as an exact decimal in °C with at most 3 decimal places, "
    "for example 0.4 or -0.25. It is never rounded."
)


def _failed_calibration(actor, equipment, event):
    """A failed calibration takes effect at once, in the transaction that records it: the
    equipment goes out of service and the review of the batches that used it opens."""
    if equipment.status == Equipment.Status.IN_SERVICE:
        before = state(equipment, EQUIPMENT_FIELDS)
        equipment.status = Equipment.Status.OUT_OF_SERVICE
        equipment.revision += 1
        equipment.save(update_fields=["status", "revision"])
        record_event(
            actor=actor,
            action="equipment.status_changed",
            obj=equipment,
            before=before,
            after=state(equipment, EQUIPMENT_FIELDS),
            reason=f"The calibration performed on {event.performed_on:%Y-%m-%d} failed. The "
            "equipment is out of use until its review is closed and a later passing "
            "calibration is accepted.",
        )
    open_failure_review(actor=actor, equipment=equipment, failed_event=event)


# ------------------------------------------------------------------ use checks

# The refusal reasons and the evidence follow `equipment_eligibility` in OpenBGA QM LIMS
# (openbga/qm-lims, laboratory/eligibility.py at commit dcf1345, AGPL-3.0-only, same copyright
# notice). Not carried over: independent acceptance (a later increment), signatures, qualification.


def latest_calibration(equipment):
    """The calibration event the use check relies on: the latest uncorrected one by date
    performed among those that count, a failure at once and a passing one once a second person
    accepted it (`laboratory.calibration`). The use-check evidence names the event and its
    acceptance."""
    return latest_counted_calibration(equipment)


@dataclass(frozen=True)
class UseCheck:
    equipment: Equipment
    calibration: EquipmentEvent | None
    reasons: tuple[str, ...]

    @property
    def acceptance(self):
        """The acceptance of the calibration used, when it was a passing one."""
        return getattr(self.calibration, "acceptance", None) if self.calibration else None

    @property
    def passed(self):
        return not self.reasons


def check_use(equipment, *, today):
    """Whether `equipment` may be chosen for a batch today. Call it with the equipment row
    locked (`select_for_update`): recording a calibration and changing the status lock the same
    row, so a calibration recorded at the same moment is either seen here or comes after.

    Every reason that applies is returned. A calibration without a due date passes."""
    asset = equipment.asset_id
    reasons = []
    if equipment.status == Equipment.Status.OUT_OF_SERVICE:
        reasons.append(f"{asset} is out of service.")
    elif equipment.status == Equipment.Status.RETIRED:
        reasons.append(f"{asset} is retired.")
    calibration = latest_calibration(equipment)
    pending = pending_calibration(equipment)
    awaiting = (
        f" The calibration performed on {pending.performed_on:%Y-%m-%d} awaits acceptance."
        if pending and (calibration is None or pending.performed_on >= calibration.performed_on)
        else ""
    )
    if calibration is None and pending:
        reasons.append(f"{asset} has no accepted calibration.{awaiting}")
    elif calibration is None:
        reasons.append(f"{asset} has no calibration recorded.")
    elif calibration.outcome != EquipmentEvent.Outcome.ACCEPTABLE:
        reasons.append(
            f"The latest calibration of {asset}, performed on {calibration.performed_on:%Y-%m-%d}, "
            "was not acceptable."
        )
    elif calibration.next_due_on and calibration.next_due_on < today:
        reasons.append(
            f"The calibration of {asset} was due on {calibration.next_due_on:%Y-%m-%d} and is "
            f"past due.{awaiting}"
        )
    for failed in unresolved_failures(equipment):
        if calibration is not None and failure_tail(failed).pk == calibration.pk:
            continue  # the failure itself is the calibration that decides, said above
        reasons.append(
            f"The calibration of {asset} that failed on {failed.performed_on:%Y-%m-%d} has not "
            "been followed by a passing calibration accepted by someone else."
        )
    return UseCheck(equipment, calibration, tuple(reasons))


@transaction.atomic
def set_use_checks(*, actor, use_checks, expected_revision, reason=""):
    """Turn the batch equipment use check on or off. Returns (setting, changed)."""
    require_role(actor, *SETTING_ROLES)
    EquipmentSetting.ensure()
    setting = EquipmentSetting.objects.select_for_update().get(pk=current_lab_id())
    if expected_revision is None or setting.revision != expected_revision:
        raise ValidationError("This setting changed since you opened it. Reload it and try again.")
    use_checks = bool(use_checks)
    if setting.use_checks == use_checks:
        return setting, False
    reason = need_reason(reason)
    before = {"use_checks": setting.use_checks, "revision": setting.revision}
    setting.use_checks = use_checks
    setting.revision += 1
    setting.save(update_fields=["use_checks", "revision"])
    record_event(
        actor=actor,
        action="equipment.use_checks_changed",
        obj=setting,
        before=before,
        after={"use_checks": setting.use_checks, "revision": setting.revision},
        reason=reason,
    )
    return setting, True
