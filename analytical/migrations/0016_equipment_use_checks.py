"""Evidence that equipment passed the use check when it was chosen for a batch, append-only."""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.utils import OperationalError

REVERSAL_BUSY = (
    "Reversing analytical.0016 could not lock the use-check tables: work is in progress. "
    "Stop the application or wait for work in progress, then retry."
)


def lock_for_reversal(schema_editor):
    # Lock in the order the writers do (setting, then evidence table) and give up quickly
    # instead of queueing behind a choice in flight, so a reversal attempted while staff are
    # working fails with a clear message and never deadlocks.
    schema_editor.execute("SET LOCAL lock_timeout = '5s'")
    try:
        schema_editor.execute("LOCK TABLE laboratory_equipmentsetting IN ACCESS EXCLUSIVE MODE")
        schema_editor.execute("LOCK TABLE analytical_batchequipmentcheck IN ACCESS EXCLUSIVE MODE")
    except OperationalError as exc:
        raise RuntimeError(REVERSAL_BUSY) from exc


def retain_equipment_checks(apps, schema_editor):
    # Reversing drops the evidence table. Refuse, before anything is dropped, when evidence
    # exists or when the laboratory has acted on the setting (turned checks on or changed them):
    # this migration is reversed before laboratory.0002 because it depends on it, so the setting
    # is checked here too and a refused laboratory rollback never leaves this table behind.
    # The locks are held through the reverse DDL so an in-flight choice cannot lose its evidence.
    lock_for_reversal(schema_editor)
    alias = schema_editor.connection.alias
    checks = apps.get_model("analytical", "BatchEquipmentCheck").objects
    if checks.using(alias).exists():
        raise RuntimeError(
            "Reversing analytical.0016 would discard equipment use-check evidence. "
            "Keep the schema when rolling back the application."
        )
    setting = apps.get_model("laboratory", "EquipmentSetting").objects.using(alias).filter(pk=1)
    setting = setting.first()
    if setting is not None and (setting.use_checks or setting.revision != 1):
        raise RuntimeError(
            "Reversing analytical.0016 would leave the equipment use-check setting, which was "
            "acted on, without its evidence table. Keep the schema when rolling back the "
            "application."
        )


class Migration(migrations.Migration):
    dependencies = [
        ("analytical", "0015_import_source_files"),
        ("laboratory", "0002_equipment_use_checks"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="BatchEquipmentCheck",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("asset_id", models.CharField(max_length=40)),
                ("equipment_name", models.CharField(max_length=160)),
                (
                    "equipment_status",
                    models.CharField(
                        choices=[
                            ("in_service", "In service"),
                            ("out_of_service", "Out of service"),
                            ("retired", "Retired"),
                        ],
                        max_length=14,
                    ),
                ),
                ("calibration_performed_on", models.DateField()),
                (
                    "calibration_outcome",
                    models.CharField(
                        choices=[
                            ("acceptable", "Acceptable"),
                            ("not_acceptable", "Not acceptable"),
                            ("completed", "Completed"),
                        ],
                        max_length=14,
                    ),
                ),
                ("calibration_due_on", models.DateField(blank=True, null=True)),
                ("setting_on", models.BooleanField(default=True)),
                ("setting_revision", models.PositiveIntegerField()),
                ("checked_at", models.DateTimeField()),
                (
                    "batch",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="equipment_checks",
                        to="analytical.batch",
                    ),
                ),
                (
                    "calibration",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="laboratory.equipmentevent",
                    ),
                ),
                (
                    "checked_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "equipment",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="batch_use_checks",
                        to="laboratory.equipment",
                    ),
                ),
            ],
            options={
                "ordering": ["-checked_at", "-pk"],
                "indexes": [
                    models.Index(
                        fields=["equipment", "checked_at"], name="analytical__equipme_572ad2_idx"
                    ),
                    models.Index(
                        fields=["batch", "checked_at"], name="analytical__batch_i_4caae1_idx"
                    ),
                ],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            ("calibration_outcome", "acceptable"),
                            ("equipment_status", "in_service"),
                        ),
                        name="batch_equipment_check_passed",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("setting_on", True)), name="batch_equipment_check_on"
                    ),
                ],
            },
        ),
        migrations.RunSQL(
            "CREATE TRIGGER batch_equipment_check_immutable BEFORE UPDATE OR DELETE "
            "ON analytical_batchequipmentcheck FOR EACH ROW "
            "EXECUTE FUNCTION prevent_record_mutation();",
            "DROP TRIGGER batch_equipment_check_immutable ON analytical_batchequipmentcheck;",
        ),
        migrations.RunPython(migrations.RunPython.noop, retain_equipment_checks),
    ]
