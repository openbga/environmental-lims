import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def preserve_sheets(apps, schema_editor):
    """Keep issued numbers and their collection associations through a code rollback."""
    sheets = apps.get_model("commercial", "FieldLabelSheet")
    claims = apps.get_model("commercial", "FieldLabelClaim")
    alias = schema_editor.connection.alias
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SET LOCAL lock_timeout = '5s'")
        cursor.execute(
            "LOCK TABLE commercial_fieldlabelsheet, commercial_fieldlabelclaim "
            "IN ACCESS EXCLUSIVE MODE"
        )
    if sheets.objects.using(alias).exists() or claims.objects.using(alias).exists():
        raise RuntimeError("Keep the field label schema to preserve issued bottle numbers.")


class Migration(migrations.Migration):
    dependencies = [
        ("commercial", "0020_field_custody_file"),
        ("core", "0007_client_notices"),
        ("receipt", "0017_receipt_thermometer_correction"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="FieldLabelSheet",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("request_id", models.UUIDField(editable=False, unique=True)),
                ("quantity", models.PositiveSmallIntegerField()),
                ("issued_at", models.DateTimeField(auto_now_add=True)),
                (
                    "client",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="receipt.client"
                    ),
                ),
                (
                    "issued_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="FieldLabelClaim",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("sequence", models.PositiveSmallIntegerField()),
                ("position", models.PositiveSmallIntegerField()),
                (
                    "collection",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="field_labels",
                        to="core.auditevent",
                    ),
                ),
                (
                    "sheet",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="claims",
                        to="commercial.fieldlabelsheet",
                    ),
                ),
            ],
        ),
        migrations.AddConstraint(
            model_name="fieldlabelsheet",
            constraint=models.CheckConstraint(
                condition=models.Q(("quantity__range", (1, 200))), name="field_label_sheet_quantity"
            ),
        ),
        migrations.AddConstraint(
            model_name="fieldlabelclaim",
            constraint=models.UniqueConstraint(
                fields=("sheet", "sequence"), name="field_label_used_once"
            ),
        ),
        migrations.AddConstraint(
            model_name="fieldlabelclaim",
            constraint=models.UniqueConstraint(
                fields=("collection", "position"), name="field_label_bottle_once"
            ),
        ),
        migrations.AddConstraint(
            model_name="fieldlabelclaim",
            constraint=models.CheckConstraint(
                condition=models.Q(("sequence__range", (1, 200))), name="field_label_sequence"
            ),
        ),
        migrations.AddConstraint(
            model_name="fieldlabelclaim",
            constraint=models.CheckConstraint(
                condition=models.Q(("position__range", (1, 20))), name="field_label_position"
            ),
        ),
        migrations.RunSQL(
            "CREATE TRIGGER field_label_sheet_immutable BEFORE UPDATE OR DELETE "
            "ON commercial_fieldlabelsheet FOR EACH ROW EXECUTE FUNCTION prevent_record_mutation()",
            "DROP TRIGGER field_label_sheet_immutable ON commercial_fieldlabelsheet",
        ),
        migrations.RunSQL(
            "CREATE TRIGGER field_label_claim_immutable BEFORE UPDATE OR DELETE "
            "ON commercial_fieldlabelclaim FOR EACH ROW EXECUTE FUNCTION prevent_record_mutation()",
            "DROP TRIGGER field_label_claim_immutable ON commercial_fieldlabelclaim",
        ),
        migrations.RunPython(migrations.RunPython.noop, preserve_sheets),
    ]
