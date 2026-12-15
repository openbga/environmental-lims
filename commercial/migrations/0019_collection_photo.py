import django.db.models.deletion
from django.db import migrations, models


def preserve_photos(apps, schema_editor):
    """Reversal would drop collection evidence while the audit events that name it stay."""
    photos = apps.get_model("commercial", "CollectionPhoto")
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("LOCK TABLE commercial_collectionphoto IN ACCESS EXCLUSIVE MODE")
    if photos.objects.using(schema_editor.connection.alias).exists():
        raise RuntimeError("Keep the collection photo schema to preserve collection evidence.")


class Migration(migrations.Migration):
    dependencies = [
        ("commercial", "0018_custody_record_from_kit"),
        ("core", "0002_audit_immutable"),
    ]

    operations = [
        migrations.CreateModel(
            name="CollectionPhoto",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("sampling_point", "Sampling point"),
                            ("sample", "Sample"),
                            ("label", "Bottle label"),
                        ],
                        max_length=16,
                    ),
                ),
                ("content", models.BinaryField()),
                ("content_type", models.CharField(max_length=16)),
                ("size", models.PositiveIntegerField()),
                ("sha256", models.CharField(max_length=64)),
                ("uploaded_at", models.DateTimeField(auto_now_add=True)),
                (
                    "collection",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="collection_photos",
                        to="core.auditevent",
                    ),
                ),
                (
                    "device",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="commercial.fielddevice"
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("collection", "sha256"), name="collection_photo_unique"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("size__gt", 0), ("size__lte", 10485760)),
                        name="collection_photo_size",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("content_type__in", ("image/jpeg", "image/png"))),
                        name="collection_photo_type",
                    ),
                ],
            },
        ),
        migrations.RunSQL(
            "CREATE TRIGGER collection_photo_immutable BEFORE UPDATE OR DELETE "
            "ON commercial_collectionphoto FOR EACH ROW EXECUTE FUNCTION prevent_record_mutation()",
            "DROP TRIGGER collection_photo_immutable ON commercial_collectionphoto",
        ),
        migrations.RunPython(migrations.RunPython.noop, preserve_photos),
    ]
