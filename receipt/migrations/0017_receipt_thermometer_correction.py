"""The register thermometer of a receipt temperature and the correction it applied.

Additive: every earlier receipt keeps its reading and gets no thermometer, calibration or
correction, so its preservation screen finding and fingerprint are unchanged. Reversal is refused
once a receipt names a register thermometer: it would drop which thermometer, calibration and
correction gave its corrected temperature, and the preservation screen would then judge the reading."""

import django.db.models.deletion
import django.db.models.expressions
from django.conf import settings
from django.db import OperationalError, migrations, models


def refuse_reversal_with_thermometers(apps, schema_editor):
    """Runs first when reversing. The table is locked so no receipt can name a thermometer between
    this check and the columns being dropped; a busy system is reported, not waited for."""
    schema_editor.execute("SET LOCAL lock_timeout = '5s'")
    try:
        schema_editor.execute("LOCK TABLE receipt_sample IN SHARE MODE")
    except OperationalError as exc:
        raise RuntimeError(
            "Reversing receipt.0017 could not lock the samples: work is in progress. Stop the "
            "application or wait for work in progress, then retry."
        ) from exc
    samples = apps.get_model("receipt", "Sample").objects.using(schema_editor.connection.alias)
    recorded = (
        models.Q(temperature_equipment__isnull=False)
        | models.Q(temperature_calibration__isnull=False)
        | models.Q(temperature_correction__isnull=False)
        | models.Q(corrected_temperature__isnull=False)
    )
    if samples.filter(recorded).exists():
        raise RuntimeError(
            "Reversing receipt.0017 would discard the register thermometers, calibrations, "
            "corrections and corrected temperatures recorded at receipt. Keep the schema when "
            "rolling back the application."
        )


class Migration(migrations.Migration):
    dependencies = [
        ("laboratory", "0004_thermometer_correction"),
        ("receipt", "0016_receipt_photo"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="sample",
            name="corrected_temperature",
            field=models.DecimalField(
                blank=True, decimal_places=3, editable=False, max_digits=8, null=True
            ),
        ),
        migrations.AddField(
            model_name="sample",
            name="temperature_calibration",
            field=models.ForeignKey(
                blank=True,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="laboratory.equipmentevent",
            ),
        ),
        migrations.AddField(
            model_name="sample",
            name="temperature_correction",
            field=models.DecimalField(
                blank=True, decimal_places=3, editable=False, max_digits=6, null=True
            ),
        ),
        migrations.AddField(
            model_name="sample",
            name="temperature_equipment",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="laboratory.equipment",
                verbose_name="Thermometer from the register",
            ),
        ),
        migrations.AddConstraint(
            model_name="sample",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("corrected_temperature__isnull", True),
                        ("temperature_calibration__isnull", True),
                        ("temperature_correction__isnull", True),
                    ),
                    models.Q(
                        (
                            "corrected_temperature",
                            django.db.models.expressions.CombinedExpression(
                                models.F("cooler_temperature"),
                                "+",
                                models.F("temperature_correction"),
                            ),
                        ),
                        ("corrected_temperature__isnull", False),
                        ("temperature_calibration__isnull", False),
                        ("temperature_correction__isnull", False),
                        ("temperature_equipment__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="receipt_temperature_correction",
            ),
        ),
        migrations.RunPython(migrations.RunPython.noop, refuse_reversal_with_thermometers),
    ]
