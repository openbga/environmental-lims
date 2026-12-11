"""Equipment calibration and maintenance history is final in the database too, as custody is.

An event can no longer be updated or deleted: a mistake is a new event that names the one it
corrects. The trigger reuses `prevent_record_mutation` as the custody trigger does; the intent
follows `laboratory_guard_calibration` of OpenBGA QM LIMS (openbga/qm-lims, laboratory migration
0002 at commit dcf1345, AGPL-3.0-only, same copyright notice), without its acceptance transition.
Existing rows, their audit events and their stored certificates are not rewritten.

Also adds the laboratory's equipment setting (use checks, off until an admin turns them on)."""

from django.db import migrations, models
from django.db.utils import OperationalError


def create_setting(apps, schema_editor):
    # The row always exists, so a batch choice can hold a shared lock on it and a change of the
    # setting waits for choices in flight. Use checks start off.
    apps.get_model("laboratory", "EquipmentSetting").objects.using(
        schema_editor.connection.alias
    ).get_or_create(pk=1, defaults={"use_checks": False, "revision": 1})


def refuse_acted_on_setting(apps, schema_editor):
    # Reversing drops the setting table. A setting that was turned on, or changed at all, has
    # audit entries that would outlive it, and reapplying the migration would silently turn
    # checks off. Hold the lock through the reverse DDL so a change cannot slip in.
    # Fail quickly rather than queue behind a choice in flight (writers take this row first).
    schema_editor.execute("SET LOCAL lock_timeout = '5s'")
    try:
        schema_editor.execute("LOCK TABLE laboratory_equipmentsetting IN ACCESS EXCLUSIVE MODE")
    except OperationalError as exc:
        raise RuntimeError(
            "Reversing laboratory.0002 could not lock the equipment setting: work is in "
            "progress. Stop the application or wait for work in progress, then retry."
        ) from exc
    setting = (
        apps.get_model("laboratory", "EquipmentSetting")
        .objects.using(schema_editor.connection.alias)
        .filter(pk=1)
        .first()
    )
    if setting is not None and (setting.use_checks or setting.revision != 1):
        raise RuntimeError(
            "Reversing laboratory.0002 would discard the equipment use-check setting after it "
            "was acted on. Keep the schema when rolling back the application."
        )


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0002_audit_immutable"),
        ("laboratory", "0001_laboratory_records"),
    ]

    operations = [
        migrations.CreateModel(
            name="EquipmentSetting",
            fields=[
                (
                    "id",
                    models.PositiveSmallIntegerField(
                        default=1, editable=False, primary_key=True, serialize=False
                    ),
                ),
                (
                    "use_checks",
                    models.BooleanField(
                        default=False,
                        help_text="Refuse equipment that is out of service, retired, without a calibration, whose latest calibration failed or whose calibration is past due.",
                        verbose_name="Check equipment when it is chosen for a batch",
                    ),
                ),
                ("revision", models.PositiveIntegerField(default=1)),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("id", 1)), name="lab_equipment_setting_one"
                    )
                ],
            },
        ),
        migrations.RunPython(create_setting, migrations.RunPython.noop),
        migrations.RunSQL(
            "CREATE TRIGGER equipment_event_immutable BEFORE UPDATE OR DELETE "
            "ON laboratory_equipmentevent FOR EACH ROW EXECUTE FUNCTION prevent_record_mutation();",
            "DROP TRIGGER equipment_event_immutable ON laboratory_equipmentevent;",
        ),
        # Last, so that reversing runs this guard before it drops anything.
        migrations.RunPython(migrations.RunPython.noop, refuse_acted_on_setting),
    ]
