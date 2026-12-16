import uuid

import django.db.models.deletion
from django.db import migrations, models


def preserve_records(apps, schema_editor):
    """A delivered copy must remain available after a code rollback."""
    copies = apps.get_model("commercial", "FieldCustodyFile")
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SET LOCAL lock_timeout = '5s'")
        cursor.execute("LOCK TABLE commercial_fieldcustodyfile IN ACCESS EXCLUSIVE MODE")
    if copies.objects.using(schema_editor.connection.alias).exists():
        raise RuntimeError("Keep the field custody record schema to preserve downloaded copies.")


class Migration(migrations.Migration):
    dependencies = [
        ("commercial", "0019_collection_photo"),
    ]

    operations = [
        migrations.CreateModel(
            name="FieldCustodyFile",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("action_count", models.PositiveIntegerField()),
                ("event_ids", models.JSONField()),
                ("content", models.BinaryField()),
                ("sha256", models.CharField(max_length=64)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "snapshot",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="field_custody_files",
                        to="commercial.submissionsnapshot",
                    ),
                ),
            ],
            options={
                "ordering": ["-action_count"],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("action_count__gte", 1)), name="field_record_actions"
                    ),
                    models.UniqueConstraint(
                        fields=("snapshot", "action_count"), name="field_record_version"
                    ),
                ],
            },
        ),
        migrations.RunSQL(
            "CREATE TRIGGER field_custody_file_immutable BEFORE UPDATE OR DELETE "
            "ON commercial_fieldcustodyfile FOR EACH ROW EXECUTE FUNCTION prevent_record_mutation()",
            "DROP TRIGGER field_custody_file_immutable ON commercial_fieldcustodyfile",
        ),
        migrations.RunPython(migrations.RunPython.noop, preserve_records),
    ]
