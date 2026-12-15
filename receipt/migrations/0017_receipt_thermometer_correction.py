"""The register thermometer of a receipt temperature and the correction it applied.

Additive: every earlier receipt keeps its reading and gets no thermometer, calibration or
correction, so its preservation screen finding and fingerprint are unchanged."""

import django.db.models.deletion
import django.db.models.expressions
from django.conf import settings
from django.db import migrations, models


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
                        ("temperature_calibration__isnull", False),
                        ("temperature_equipment__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="receipt_temperature_correction",
            ),
        ),
    ]
