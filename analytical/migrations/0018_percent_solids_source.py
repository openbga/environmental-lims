"""A result revision can name the percent solids result revision its percent solids came from.

Additive: a nullable column, empty on every existing revision, and a check that a named source
comes with the percent solids it gave. The revision history trigger compares whole rows, so the
new column is protected like the others once a revision is reviewed. Reversal is refused once a
revision names a source: it would drop which result a saved percent solids came from."""

import django.db.models.deletion
from django.db import OperationalError, migrations, models


def refuse_reversal_with_sources(apps, schema_editor):
    """Runs first when reversing. The table is locked so no entry can name a source between
    this check and the column being dropped; a busy system is reported, not waited for."""
    schema_editor.execute("SET LOCAL lock_timeout = '5s'")
    try:
        schema_editor.execute("LOCK TABLE analytical_resultrevision IN SHARE MODE")
    except OperationalError as exc:
        raise RuntimeError(
            "Reversing analytical.0018 could not lock the result revisions: work is in "
            "progress. Stop the application or wait for work in progress, then retry."
        ) from exc
    revisions = apps.get_model("analytical", "ResultRevision").objects.using(
        schema_editor.connection.alias
    )
    if revisions.filter(solids_source__isnull=False).exists():
        raise RuntimeError(
            "Reversing analytical.0018 would discard which percent solids result saved results "
            "took their percent solids from. Keep the schema when rolling back the application."
        )


class Migration(migrations.Migration):
    dependencies = [("analytical", "0017_use_check_names_acceptance")]

    operations = [
        migrations.AddField(
            model_name="resultrevision",
            name="solids_source",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="solids_uses",
                to="analytical.resultrevision",
            ),
        ),
        migrations.AddConstraint(
            model_name="resultrevision",
            constraint=models.CheckConstraint(
                condition=models.Q(solids_source__isnull=True)
                | models.Q(percent_solids__isnull=False),
                name="analytical_solids_source_value",
            ),
        ),
        migrations.RunPython(migrations.RunPython.noop, refuse_reversal_with_sources),
    ]
