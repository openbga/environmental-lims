"""A thermometer's correction in °C on a calibration event. Additive and empty for every event
recorded before it, so no event row is rewritten (events are append-only)."""

from django.conf import settings
from django.db import migrations, models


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
    ]
