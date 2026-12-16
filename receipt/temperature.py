"""The thermometer behind a receipt temperature and the correction applied to its reading.

At receipt the custodian may choose an in-service thermometer from the equipment register. The
receipt then keeps the reading exactly as read, the correction of the calibration that counts for
the equipment check when that is an accepted passing calibration carrying one
(`laboratory.calibration.thermometer_correction`), that calibration, and the corrected temperature:
reading plus correction, exact and never rounded. A thermometer typed by name, or one whose
counted calibration failed or has no correction, applies none and the reading is used as before.

A receipt keeps the correction it applied: a later calibration, or a correction of the calibration
record, does not change it. A receipt correction that changes the thermometer takes the
correction that counts for the newly chosen thermometer at that moment; one that keeps the
thermometer keeps the correction already on the receipt.
"""

from django.core.exceptions import ValidationError
from django.db import connection

DERIVED_FIELDS = ("temperature_calibration", "temperature_correction", "corrected_temperature")
EQUIPMENT_FIELDS = ("temperature_equipment", *DERIVED_FIELDS)


def plain_number(value):
    """Exact decimal without storage padding: 4.200 -> 4.2."""
    if value is None:
        return None
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def signed_number(value):
    """A correction with its sign, without storage padding: 0.400 -> +0.4, -0.250 -> -0.25."""
    if value is None:
        return None
    text = plain_number(value)
    return text if text.startswith("-") or text == "0" else f"+{text}"


def register_thermometers(keep=None):
    """In-service thermometers of the equipment register, the ones offered at receipt, and the
    one with id `keep` (already on a receipt being corrected) whatever its state now."""
    from django.db.models import Q

    from laboratory.models import THERMOMETER_TYPE, Equipment  # laboratory imports receipt.models

    offered = Q(status=Equipment.Status.IN_SERVICE, equipment_type__icontains=THERMOMETER_TYPE)
    if keep is not None:
        offered |= Q(pk=keep)
    return Equipment.objects.filter(offered).order_by("asset_id")


def thermometer_label(equipment):
    """The name a receipt keeps for a register thermometer (`Sample.temperature_instrument`)."""
    return f"{equipment.asset_id} {equipment.name}"[:160]


def _locked_thermometer(equipment_id):
    """The thermometer, read under a shared row lock to the end of the transaction. Recording and
    accepting a calibration lock the same row for update, so the calibration that counts cannot
    change between reading it here and saving the receipt that names it."""
    from laboratory.models import Equipment

    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT id FROM {Equipment._meta.db_table} WHERE id = %s FOR SHARE", [equipment_id]
        )
        if cursor.fetchone() is None:
            raise ValidationError(
                {"temperature_equipment": "This thermometer is not in the register."}
            )
    return Equipment.objects.get(pk=equipment_id)


def _clear(sample):
    sample.temperature_calibration = None
    sample.temperature_correction = None
    sample.corrected_temperature = None


def apply_thermometer(sample, *, previous=None):
    """Set the thermometer name and the correction fields of an unsaved receipt from its chosen
    register thermometer. Call it inside the transaction that saves the sample.

    `previous` is None at receipt. For a receipt correction it is the sample as recorded,
    `{"temperature_equipment": id, "temperature_instrument": text}`: keeping the thermometer keeps
    the correction on the receipt (the corrected value follows a corrected reading); choosing
    another takes the correction that counts for it now. Choosing none clears the correction."""
    from laboratory.calibration import thermometer_correction

    equipment_id = sample.temperature_equipment_id
    typed = (sample.temperature_instrument or "").strip()
    sample.temperature_instrument = typed
    if equipment_id is None:
        _clear(sample)
        return
    equipment = _locked_thermometer(equipment_id)
    label = thermometer_label(equipment)
    kept = previous is not None and previous.get("temperature_equipment") == equipment_id
    recorded = (previous or {}).get("temperature_instrument") if kept else None
    if typed and typed not in (label, recorded):
        raise ValidationError(
            {
                "temperature_instrument": "A register thermometer is chosen. Clear this name, or "
                "choose “Not in the register” to record a thermometer by name."
            }
        )
    if kept:
        # The thermometer on the receipt stays, with its name and correction as recorded.
        sample.temperature_instrument = recorded or label
        if sample.temperature_correction is not None:
            sample.corrected_temperature = sample.cooler_temperature + sample.temperature_correction
        return
    if not equipment.is_thermometer or equipment.status != equipment.Status.IN_SERVICE:
        raise ValidationError(
            {"temperature_equipment": "Choose an in-service thermometer from the register."}
        )
    sample.temperature_instrument = label
    calibration = thermometer_correction(equipment)
    if calibration is None:
        _clear(sample)
        return
    correction = calibration.temperature_correction
    sample.temperature_calibration = calibration
    sample.temperature_correction = correction
    sample.corrected_temperature = sample.cooler_temperature + correction


def screened_temperature(sample):
    """The value the preservation screen judges: the unrounded corrected temperature when a
    correction applied, else the reading."""
    if sample.corrected_temperature is not None:
        return sample.corrected_temperature
    return sample.cooler_temperature


def correction_state(sample):
    """The correction fields of a receipt for its audit history (`snapshot()` leaves them out:
    they are not editable), with the calibration they came from named in words."""
    calibration = sample.temperature_calibration if sample.temperature_calibration_id else None
    return {
        "temperature_calibration": sample.temperature_calibration_id,
        "temperature_correction": _text(sample.temperature_correction),
        "corrected_temperature": _text(sample.corrected_temperature),
        "temperature_correction_source": correction_source(calibration),
    }


def _text(value):
    return None if value is None else str(value)


def correction_source(calibration):
    """How a receipt names the calibration its correction came from."""
    if calibration is None:
        return ""
    text = f"calibration of {calibration.performed_on:%Y-%m-%d}"
    return f"{text} ({calibration.reference})" if calibration.reference else text
