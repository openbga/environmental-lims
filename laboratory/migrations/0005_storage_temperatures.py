"""Add optional ranges and an append-only record of storage readings."""

import django.db.models.deletion
from django.conf import settings
from django.db import OperationalError, migrations, models


def protect_readings(apps, schema_editor):
    # On rollback, freeze writers before checking whether the new schema holds lab evidence.
    schema_editor.execute("SET LOCAL lock_timeout = '5s'")
    try:
        schema_editor.execute(
            "LOCK TABLE laboratory_equipment, laboratory_storagetemperaturereading "
            "IN ACCESS EXCLUSIVE MODE"
        )
    except OperationalError as exc:
        raise RuntimeError(
            "Reversing laboratory.0005 could not lock storage temperature records. "
            "Stop the application or wait for work in progress, then retry."
        ) from exc
    alias = schema_editor.connection.alias
    readings = apps.get_model("laboratory", "StorageTemperatureReading")
    equipment = apps.get_model("laboratory", "Equipment")
    if (
        readings.objects.using(alias).exists()
        or equipment.objects.using(alias).filter(storage_temperature_min__isnull=False).exists()
    ):
        raise RuntimeError(
            "Reversing laboratory.0005 would discard storage temperatures. "
            "Keep the schema when rolling back the application."
        )


class Migration(migrations.Migration):
    dependencies = [
        ("laboratory", "0004_thermometer_correction"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="StorageTemperatureReading",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("observed_at", models.DateTimeField()),
                ("reading_text", models.CharField(max_length=32)),
                ("thermometer_name", models.CharField(max_length=160)),
                ("evaluated_temperature", models.DecimalField(decimal_places=3, max_digits=8)),
                ("minimum", models.DecimalField(decimal_places=3, max_digits=7)),
                ("maximum", models.DecimalField(decimal_places=3, max_digits=7)),
                (
                    "outside_range",
                    models.GeneratedField(
                        db_persist=True,
                        expression=models.Case(
                            models.When(
                                models.Q(
                                    ("evaluated_temperature__lt", models.F("minimum")),
                                    ("evaluated_temperature__gt", models.F("maximum")),
                                    _connector="OR",
                                ),
                                then=True,
                            ),
                            default=False,
                        ),
                        output_field=models.BooleanField(),
                    ),
                ),
                ("recorded_at", models.DateTimeField(auto_now_add=True)),
                ("reason", models.TextField(blank=True)),
            ],
            options={
                "ordering": ["-observed_at", "-pk"],
            },
        ),
        migrations.AddField(
            model_name="equipment",
            name="storage_temperature_max",
            field=models.DecimalField(blank=True, decimal_places=3, max_digits=7, null=True),
        ),
        migrations.AddField(
            model_name="equipment",
            name="storage_temperature_min",
            field=models.DecimalField(blank=True, decimal_places=3, max_digits=7, null=True),
        ),
        migrations.AddConstraint(
            model_name="equipment",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("storage_temperature_max__isnull", True),
                        ("storage_temperature_min__isnull", True),
                    ),
                    models.Q(
                        ("storage_temperature_max__isnull", False),
                        ("storage_temperature_min__isnull", False),
                        ("storage_temperature_min__lte", models.F("storage_temperature_max")),
                    ),
                    _connector="OR",
                ),
                name="lab_storage_temperature_range",
            ),
        ),
        migrations.AddField(
            model_name="storagetemperaturereading",
            name="calibration",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="laboratory.equipmentevent",
            ),
        ),
        migrations.AddField(
            model_name="storagetemperaturereading",
            name="corrects",
            field=models.OneToOneField(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="corrected_by",
                to="laboratory.storagetemperaturereading",
            ),
        ),
        migrations.AddField(
            model_name="storagetemperaturereading",
            name="equipment",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="storage_readings",
                to="laboratory.equipment",
            ),
        ),
        migrations.AddField(
            model_name="storagetemperaturereading",
            name="recorded_by",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="storagetemperaturereading",
            name="thermometer",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="laboratory.equipment",
            ),
        ),
        migrations.AddIndex(
            model_name="storagetemperaturereading",
            index=models.Index(
                fields=["equipment", "-observed_at", "-id"], name="laboratory__equipme_d49ff1_idx"
            ),
        ),
        migrations.AddConstraint(
            model_name="storagetemperaturereading",
            constraint=models.CheckConstraint(
                condition=models.Q(("minimum__lte", models.F("maximum"))), name="lab_reading_range"
            ),
        ),
        migrations.AddConstraint(
            model_name="storagetemperaturereading",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("corrects__isnull", True),
                    models.Q(("reason", ""), _negated=True),
                    _connector="OR",
                ),
                name="lab_reading_correction_reason",
            ),
        ),
        migrations.RunSQL(
            "CREATE TRIGGER storage_temperature_reading_immutable BEFORE UPDATE OR DELETE "
            "ON laboratory_storagetemperaturereading FOR EACH ROW EXECUTE FUNCTION prevent_record_mutation();",
            "DROP TRIGGER storage_temperature_reading_immutable ON laboratory_storagetemperaturereading;",
        ),
        migrations.RunPython(migrations.RunPython.noop, protect_readings),
    ]
