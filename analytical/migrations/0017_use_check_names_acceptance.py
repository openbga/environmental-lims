"""Use-check evidence names the acceptance that made its calibration count.

The column is empty on evidence kept before acceptance existed. This migration reverses before
the others of the change, so its reversal guard refuses on behalf of all of them."""

import django.db.models.deletion
from django.db import OperationalError, migrations, models

BUSY = (
    "Reversing analytical.0017 could not lock the use-check tables: work is in progress. "
    "Stop the application or wait for work in progress, then retry."
)


def lock_for_reversal(schema_editor):
    # Reversal needs the application stopped. The tables are locked, in the order the writers
    # take them, with a short timeout so a busy system is reported instead of waited for.
    schema_editor.execute("SET LOCAL lock_timeout = '5s'")
    try:
        for table in (
            "laboratory_equipmentsetting",
            "analytical_batchequipmentcheck",
            "laboratory_calibrationacceptance",
            "laboratory_failurereview",
        ):
            schema_editor.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
    except OperationalError as exc:
        raise RuntimeError(BUSY) from exc


def refuse_reversal_with_history(apps, schema_editor):
    """This migration reverses first, so its guard holds every condition that would stop a later
    reversal of the same change (laboratory.0003, analytical.0016, laboratory.0002): a refused
    reversal then leaves every table, trigger and setting in place. Refuse while any use-check
    evidence exists, while any acceptance or failure review exists, or once the
    setting was turned on or changed. Stop the application before reversing any migration."""
    lock_for_reversal(schema_editor)
    alias = schema_editor.connection.alias
    keep = "Keep the schema when rolling back the application."
    if apps.get_model("analytical", "BatchEquipmentCheck").objects.using(alias).exists():
        raise RuntimeError(
            f"Reversing analytical.0017 would discard equipment use-check evidence. {keep}"
        )
    if (
        apps.get_model("laboratory", "CalibrationAcceptance").objects.using(alias).exists()
        or apps.get_model("laboratory", "FailureReview").objects.using(alias).exists()
    ):
        raise RuntimeError(
            "Reversing analytical.0017 would discard calibration acceptances (including those "
            f"counted as accepted when acceptance was introduced) and failure reviews. {keep}"
        )
    setting = apps.get_model("laboratory", "EquipmentSetting").objects.using(alias).filter(pk=1)
    setting = setting.first()
    if setting is not None and (setting.use_checks or setting.revision != 1):
        raise RuntimeError(
            "Reversing analytical.0017 would leave the equipment use-check setting, which was "
            f"acted on, without its tables. {keep}"
        )


class Migration(migrations.Migration):
    dependencies = [
        ("analytical", "0016_equipment_use_checks"),
        ("laboratory", "0003_calibration_acceptance_and_failure_review"),
    ]

    operations = [
        migrations.AddField(
            model_name="batchequipmentcheck",
            name="calibration_acceptance",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="laboratory.calibrationacceptance",
            ),
        ),
        # Last, so that reversing runs this guard before it drops anything.
        migrations.RunPython(migrations.RunPython.noop, refuse_reversal_with_history),
    ]
