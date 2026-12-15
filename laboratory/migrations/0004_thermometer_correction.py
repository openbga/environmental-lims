"""A thermometer's correction in °C on a calibration event. Additive and empty for every event
recorded before it, so no event row is rewritten (events are append-only). Reversal is refused
once a calibration carries a correction: it would drop the correction from the calibration record."""

from django.conf import settings
from django.db import OperationalError, migrations, models


def refuse_reversal_with_corrections(apps, schema_editor):
    """Runs first when reversing. The table is locked so no calibration can be recorded with a
    correction between this check and the column being dropped; a busy system is reported, not
    waited for."""
    schema_editor.execute("SET LOCAL lock_timeout = '5s'")
    try:
        schema_editor.execute("LOCK TABLE laboratory_equipmentevent IN SHARE MODE")
    except OperationalError as exc:
        raise RuntimeError(
            "Reversing laboratory.0004 could not lock the equipment events: work is in progress. "
            "Stop the application or wait for work in progress, then retry."
        ) from exc
    events = apps.get_model("laboratory", "EquipmentEvent").objects.using(
        schema_editor.connection.alias
    )
    if events.filter(temperature_correction__isnull=False).exists():
        raise RuntimeError(
            "Reversing laboratory.0004 would discard the thermometer corrections recorded on "
            "calibrations. Keep the schema when rolling back the application."
        )


class Migration(migrations.Migration):
    dependencies = [
        ("laboratory", "0003_calibration_acceptance_and_failure_review"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="equipmentevent",
            name="temperature_correction",
            field=models.DecimalField(
                blank=True,
                decimal_places=3,
                help_text="A thermometer's correction in °C, added to each reading taken with it.",
                max_digits=6,
                null=True,
                verbose_name="Correction",
            ),
        ),
        migrations.AddConstraint(
            model_name="equipmentevent",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("temperature_correction__isnull", True),
                    ("kind", "calibration"),
                    _connector="OR",
                ),
                name="lab_equipment_correction_on_calibration",
            ),
        ),
        migrations.RunPython(migrations.RunPython.noop, refuse_reversal_with_corrections),
    ]
