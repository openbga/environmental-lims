import json
import re
from pathlib import Path

from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from django.core.management.base import BaseCommand, CommandError
from django.db import Error as DjangoDatabaseError
from django.db import connection, router, transaction
from psycopg import Error as PsycopgError

from core.management.commands._stored_file_manifest import _unique_keys
from core.management.commands._verification_snapshot import add_snapshot_argument, imported_snapshot

_MAX_INVENTORY_BYTES = 256 * 1024
_IDENTIFIER = re.compile(r"[^\x00\ud800-\udfff]{1,63}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_IDENTITY_FIELDS = ("schema", "table", "trigger")
_COMPARISON_FIELDS = {
    "enabled": "firing mode",
    "trigger_sha256": "trigger definition",
    "function_sha256": "function definition",
}

# Resolve ORM table names by the original search order, then fingerprint the triggers in
# the same catalog query. Only the hashes leave PostgreSQL. The deparser uses a fixed path
# so it qualifies application objects regardless of the role's default path.
_CATALOG_SQL = """
    WITH app_relations AS (
        SELECT DISTINCT ON (relation.relname)
            relation.oid, namespace.nspname, relation.relname,
            relation.relkind, relation.relpersistence
        FROM pg_catalog.unnest(%s::pg_catalog.name[]) WITH ORDINALITY AS path(name, precedence)
        JOIN pg_catalog.pg_namespace AS namespace ON namespace.nspname = path.name
        JOIN pg_catalog.pg_class AS relation ON relation.relnamespace = namespace.oid
        WHERE relation.relname = ANY(%s::pg_catalog.name[])
        ORDER BY relation.relname, path.precedence
    )
    SELECT relation.nspname, relation.relname, protection.tgname, protection.tgenabled,
        pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
            pg_catalog.pg_get_triggerdef(protection.oid, false), 'UTF8')), 'hex'),
        pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
            pg_catalog.pg_get_functiondef(protection.tgfoid), 'UTF8')), 'hex')
    FROM app_relations AS relation
    JOIN pg_catalog.pg_trigger AS protection ON protection.tgrelid = relation.oid
    WHERE relation.relkind IN ('r', 'p') AND relation.relpersistence <> 't'
      AND NOT protection.tgisinternal
      AND pg_catalog.right(protection.tgname::pg_catalog.text, 10) = '_immutable'
"""

# Canonicalize session settings that can affect how definition expressions are rendered.
_DEPARSE_SETTINGS = """
    SELECT pg_catalog.set_config('search_path', 'pg_catalog, pg_temp', true),
        pg_catalog.set_config('quote_all_identifiers', 'off', true),
        pg_catalog.set_config('standard_conforming_strings', 'on', true),
        pg_catalog.set_config('DateStyle', 'ISO, YMD', true),
        pg_catalog.set_config('IntervalStyle', 'postgres', true),
        pg_catalog.set_config('TimeZone', 'UTC', true),
        pg_catalog.set_config('extra_float_digits', '3', true),
        pg_catalog.set_config('bytea_output', 'hex', true)
"""


def _app_tables():
    return sorted(
        {
            model._meta.db_table
            for model in apps.get_models(include_auto_created=True)
            if model._meta.can_migrate(connection)
            and router.allow_migrate_model(connection.alias, model)
        }
    )


def _read_triggers(app_tables, snapshot):
    try:
        fresh = snapshot is None and connection.get_autocommit()
        with imported_snapshot(snapshot), transaction.atomic():
            with connection.cursor() as cursor:
                if fresh:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                cursor.execute("SELECT pg_catalog.current_schemas(true)")
                (search_path,) = cursor.fetchone()
                cursor.execute(_DEPARSE_SETTINGS)
                cursor.execute(_CATALOG_SQL, (search_path, app_tables))
                rows = cursor.fetchall()
            # Roll back the local settings without changing a caller's snapshot or settings.
            transaction.set_rollback(True)
    except DjangoDatabaseError, ImproperlyConfigured, PsycopgError:
        raise CommandError("Could not read the history triggers from PostgreSQL.") from None

    return {
        (schema, table, trigger): {
            "enabled": enabled,
            "trigger_sha256": trigger_hash,
            "function_sha256": function_hash,
        }
        for schema, table, trigger, enabled, trigger_hash, function_hash in rows
    }


def _valid_entry(entry, app_tables):
    return (
        isinstance(entry, dict)
        and entry.keys() == set(_IDENTITY_FIELDS) | _COMPARISON_FIELDS.keys()
        and all(
            isinstance(entry[key], str) and _IDENTIFIER.fullmatch(entry[key])
            for key in _IDENTITY_FIELDS
        )
        and entry["table"] in app_tables
        and entry["trigger"].endswith("_immutable")
        and entry["enabled"] in ("O", "D", "R", "A")
        and all(
            isinstance(entry[key], str) and _SHA256.fullmatch(entry[key])
            for key in ("trigger_sha256", "function_sha256")
        )
    )


def _load_triggers(path, app_tables):
    try:
        with Path(path).open("rb") as source:
            raw = source.read(_MAX_INVENTORY_BYTES + 1)
        if len(raw) > _MAX_INVENTORY_BYTES:
            raise CommandError("The saved history trigger inventory exceeds 256 KiB.")
        inventory = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
    except OSError:
        raise CommandError("Could not read the saved history trigger inventory.") from None
    except ValueError, RecursionError:
        raise CommandError(
            "The saved history trigger inventory must be UTF-8 JSON with unique keys."
        ) from None

    if (
        not isinstance(inventory, dict)
        or inventory.keys() != {"version", "triggers"}
        or type(inventory["version"]) is not int
        or inventory["version"] != 1
        or not isinstance(inventory["triggers"], list)
    ):
        raise CommandError("Expected a version 1 history trigger inventory.")
    if not inventory["triggers"]:
        raise CommandError("The saved history trigger inventory is empty.")

    triggers = {}
    for entry in inventory["triggers"]:
        if not _valid_entry(entry, app_tables):
            raise CommandError("Invalid entry in the saved history trigger inventory.")
        identity = tuple(entry[key] for key in _IDENTITY_FIELDS)
        if identity in triggers:
            raise CommandError("Duplicate trigger in the saved history trigger inventory.")
        triggers[identity] = {field: entry[field] for field in _COMPARISON_FIELDS}
    return triggers


def _differences(expected, actual):
    for identity in sorted(expected.keys() | actual.keys()):
        # Render identifiers as JSON strings to escape terminal controls and line breaks.
        schema, table, trigger = (json.dumps(part) for part in identity)
        name = f"{schema}.{table} trigger {trigger}"
        if identity not in actual:
            yield f"Missing {name}."
        elif identity not in expected:
            yield f"Added {name}."
        elif expected[identity] != actual[identity]:
            changed = ", ".join(
                label
                for key, label in _COMPARISON_FIELDS.items()
                if expected[identity][key] != actual[identity][key]
            )
            yield f"Changed {name} ({changed})."


class Command(BaseCommand):
    help = "Inventory PostgreSQL history triggers or compare them with a saved inventory."
    requires_system_checks = []

    def add_arguments(self, parser):
        add_snapshot_argument(parser)
        parser.add_argument(
            "--compare", metavar="PATH", help="Compare a saved version 1 inventory."
        )

    def handle(self, *args, **options):
        if connection.vendor != "postgresql":
            raise CommandError("History trigger verification requires PostgreSQL.")

        app_tables = _app_tables()
        path = options["compare"]
        expected = _load_triggers(path, set(app_tables)) if path is not None else None
        actual = _read_triggers(app_tables, options["snapshot"])
        if expected is not None:
            differences = list(_differences(expected, actual))
            if differences:
                raise CommandError("\n".join(["History trigger inventory differs.", *differences]))
            return f"History trigger inventory matches. Triggers checked: {len(actual)}."

        if not actual:
            raise CommandError("No history triggers found on the application's PostgreSQL tables.")
        triggers = [
            dict(zip(_IDENTITY_FIELDS, identity, strict=True)) | fields
            for identity, fields in sorted(actual.items())
        ]
        output = json.dumps({"version": 1, "triggers": triggers}, indent=2, sort_keys=True)
        if len(output) + 1 > _MAX_INVENTORY_BYTES:
            raise CommandError("The history trigger inventory exceeds 256 KiB.")
        return output
