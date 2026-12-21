"""Storage readings keep the range and thermometer evidence used for each observation."""

from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import OuterRef, Subquery
from django.utils import timezone

from analytical.parsing import parse_decimal
from core.audit import record_event
from receipt.temperature import thermometer_label

from .calibration import thermometer_correction
from .common import need_reason, state
from .models import Equipment, StorageTemperatureReading
from .permissions import STORAGE_READING_ROLES, require_role

READING_FIELDS = (
    "observed_at",
    "reading_text",
    "thermometer",
    "thermometer_name",
    "calibration",
    "evaluated_temperature",
    "minimum",
    "maximum",
    "outside_range",
    "corrects",
)


def storage_units(queryset):
    return queryset.filter(storage_temperature_min__isnull=False).exclude(
        status=Equipment.Status.RETIRED
    )


def with_latest_reading(queryset):
    latest = StorageTemperatureReading.objects.filter(
        equipment=OuterRef("pk"), corrected_by__isnull=True
    )
    return queryset.annotate(
        last_temperature_at=Subquery(latest.values("observed_at")[:1]),
        last_temperature_outside=Subquery(latest.values("outside_range")[:1]),
    )


@transaction.atomic
def record_reading(
    *,
    actor,
    equipment_id,
    observed_at,
    reading_text,
    thermometer=None,
    thermometer_name="",
    corrects_id=None,
    reason="",
):
    require_role(actor, *STORAGE_READING_ROLES)
    thermometer_id = thermometer.pk if thermometer else None
    # Equipment changes, calibration acceptance and competing corrections serialize here.
    assets = {
        item.pk: item
        for item in Equipment.objects.select_for_update()
        .filter(pk__in=[equipment_id, thermometer_id])
        .order_by("pk")
    }
    unit = assets[equipment_id]
    if unit.status == Equipment.Status.RETIRED:
        raise ValidationError("Retired equipment takes no new readings.")
    prior = None
    if corrects_id is not None:
        prior = unit.storage_readings.get(pk=corrects_id)
        if hasattr(prior, "corrected_by"):
            raise ValidationError("This reading was already corrected. Open the latest correction.")
        reason = need_reason(reason)
    if prior is None and unit.storage_temperature_min is None:
        raise ValidationError("Set the acceptable temperature range before recording readings.")
    if observed_at > timezone.now():
        raise ValidationError({"observed_at": "The reading time cannot be in the future."})

    reading_text = reading_text.strip()
    try:
        if len(reading_text) > 32:
            raise ValidationError("Enter at most 32 characters.")
        entered = parse_decimal(reading_text, "Temperature")
        evaluated = entered.quantize(Decimal("0.001"))
        if abs(entered) >= 10000 or entered != evaluated:
            raise ValidationError(
                "Enter a temperature that fits in four digits and three decimal places."
            )
    except InvalidOperation as exc:
        raise ValidationError({"reading_text": "Enter a valid decimal temperature."}) from exc
    except ValidationError as exc:
        raise ValidationError({"reading_text": exc.messages}) from exc
    thermometer_name = thermometer_name.strip()
    calibration = None
    if thermometer_id is not None:
        if thermometer_name:
            raise ValidationError(
                {"thermometer_name": "Clear this name when choosing a register thermometer."}
            )
        if prior and thermometer_id == prior.thermometer_id:
            calibration = prior.calibration
            thermometer_name = prior.thermometer_name
        else:
            thermometer = assets.get(thermometer_id)
            if (
                thermometer is None
                or not thermometer.is_thermometer
                or thermometer.status != Equipment.Status.IN_SERVICE
            ):
                raise ValidationError({"thermometer": "Choose an in-service thermometer."})
            calibration = thermometer_correction(thermometer)
            thermometer_name = thermometer_label(thermometer)
    elif not thermometer_name:
        raise ValidationError(
            {"thermometer_name": "Enter the thermometer name or choose one from the register."}
        )
    if len(thermometer_name) > 160:
        raise ValidationError({"thermometer_name": "Enter at most 160 characters."})
    if calibration is not None:
        evaluated += calibration.temperature_correction

    record = StorageTemperatureReading.objects.create(
        equipment=unit,
        observed_at=observed_at,
        reading_text=reading_text,
        thermometer_id=thermometer_id,
        thermometer_name=thermometer_name,
        calibration=calibration,
        evaluated_temperature=evaluated,
        minimum=prior.minimum if prior else unit.storage_temperature_min,
        maximum=prior.maximum if prior else unit.storage_temperature_max,
        recorded_by=actor,
        corrects=prior,
        reason=reason,
    )
    record_event(
        actor=actor,
        action="equipment.temperature_corrected" if prior else "equipment.temperature_recorded",
        obj=unit,
        before=state(prior, READING_FIELDS) if prior else {},
        after={"reading_id": record.pk, **state(record, READING_FIELDS)},
        reason=reason,
    )
    return record
