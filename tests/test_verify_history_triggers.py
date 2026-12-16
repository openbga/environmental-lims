import json
import re
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError, connection, transaction
from psycopg import sql


def _capture(*args):
    stdout = StringIO()
    call_command("verify_history_triggers", *args, stdout=stdout)
    return stdout.getvalue()


def _execute(*statements):
    with connection.cursor() as cursor:
        for statement in statements:
            cursor.execute(statement)


@pytest.fixture
def reference(db, tmp_path):
    path = tmp_path / "source-triggers.json"
    path.write_text(_capture(), encoding="utf-8")
    return str(path)


def test_inventory_matches_and_includes_auto_created_through_table(reference):
    output = _capture()
    inventory = json.loads(output)
    assert set(inventory) == {"version", "triggers"}
    assert inventory["version"] == 1
    triggers = {(row["table"], row["trigger"]): row for row in inventory["triggers"]}
    for table, name in (
        ("catalog_bottletype", "bottle_type_delete_immutable"),
        ("commercial_custodysheetfile", "custody_sheet_file_immutable"),
        ("commercial_fieldcustodyfile", "field_custody_file_immutable"),
        ("commercial_dispatchphoto", "dispatch_photo_immutable"),
        ("commercial_collectionphoto", "collection_photo_immutable"),
        ("core_auditevent", "audit_immutable"),
        ("receipt_custodyevent", "custody_immutable"),
        ("receipt_receiptphoto", "receipt_photo_immutable"),
        ("laboratory_equipmentevent", "equipment_event_immutable"),
        ("laboratory_storagetemperaturereading", "storage_temperature_reading_immutable"),
        ("analytical_batchequipmentcheck", "batch_equipment_check_immutable"),
        ("laboratory_calibrationacceptance", "calibration_acceptance_immutable"),
        ("laboratory_calibrationacceptance", "calibration_acceptance_insert_immutable"),
        ("laboratory_calibrationacceptance", "calibration_acceptance_chain_immutable"),
        ("laboratory_failurereview", "failure_review_immutable"),
        ("laboratory_failurereview", "failure_review_sealed_immutable"),
        ("laboratory_failurereviewitem", "failure_review_item_immutable"),
        ("laboratory_failurereviewitem", "failure_review_item_insert_immutable"),
        ("laboratory_failurereviewdecision", "failure_review_decision_immutable"),
        ("laboratory_failurereviewdecision", "failure_review_decision_insert_immutable"),
        ("laboratory_failurereviewclosure", "failure_review_closure_immutable"),
        ("laboratory_failurereviewclosure", "failure_review_closure_insert_immutable"),
        ("receipt_kit", "kit_immutable"),
        ("receipt_kitbottle", "kit_bottle_immutable"),
        ("receipt_kitbottle", "kit_bottle_insert_immutable"),
        ("receipt_kitline", "kit_line_immutable"),
        ("receipt_kitline", "kit_line_insert_immutable"),
        ("receipt_kit", "kit_sealed_immutable"),
        ("reporting_reportversion_result_revisions", "issued_record_immutable"),
    ):
        row = triggers[(table, name)]
        assert row["schema"] == "public"
        assert row["enabled"] == "O"
        assert re.fullmatch(r"[0-9a-f]{64}", row["trigger_sha256"])
        assert re.fullmatch(r"[0-9a-f]{64}", row["function_sha256"])
    assert "Historical records cannot be updated or deleted" not in output
    assert "History trigger inventory matches." in _capture("--compare", reference)


@pytest.mark.parametrize(
    ("table", "trigger"),
    [
        ("laboratory_equipmentevent", "equipment_event_immutable"),
        ("laboratory_storagetemperaturereading", "storage_temperature_reading_immutable"),
        ("analytical_batchequipmentcheck", "batch_equipment_check_immutable"),
        ("laboratory_calibrationacceptance", "calibration_acceptance_insert_immutable"),
        ("laboratory_calibrationacceptance", "calibration_acceptance_chain_immutable"),
        ("laboratory_failurereview", "failure_review_sealed_immutable"),
        ("laboratory_failurereviewitem", "failure_review_item_insert_immutable"),
        ("laboratory_failurereviewdecision", "failure_review_decision_insert_immutable"),
        ("laboratory_failurereviewclosure", "failure_review_closure_insert_immutable"),
    ],
)
def test_a_restore_missing_an_equipment_history_protection_is_reported(reference, table, trigger):
    """The saved inventory names both equipment protections; a database without one fails."""
    saved = json.loads(open(reference, encoding="utf-8").read())
    assert trigger in {row["trigger"] for row in saved["triggers"]}
    _execute(f"DROP TRIGGER {trigger} ON {table}")
    with pytest.raises(CommandError) as error:
        call_command("verify_history_triggers", "--compare", reference, stdout=StringIO())
    assert f'Missing "public"."{table}" trigger "{trigger}".' in str(error.value)


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        (
            "ALTER TABLE core_auditevent DISABLE TRIGGER audit_immutable",
            'Changed "public"."core_auditevent" trigger "audit_immutable" (firing mode).',
        ),
        (
            "ALTER TABLE core_auditevent ENABLE REPLICA TRIGGER audit_immutable",
            'Changed "public"."core_auditevent" trigger "audit_immutable" (firing mode).',
        ),
        (
            "ALTER TABLE core_auditevent ENABLE ALWAYS TRIGGER audit_immutable",
            'Changed "public"."core_auditevent" trigger "audit_immutable" (firing mode).',
        ),
        (
            "DROP TRIGGER audit_immutable ON core_auditevent",
            'Missing "public"."core_auditevent" trigger "audit_immutable".',
        ),
        (
            "CREATE TRIGGER extra_immutable BEFORE UPDATE ON core_auditevent "
            "FOR EACH ROW EXECUTE FUNCTION prevent_record_mutation()",
            'Added "public"."core_auditevent" trigger "extra_immutable".',
        ),
        (
            "CREATE OR REPLACE TRIGGER audit_immutable BEFORE UPDATE ON core_auditevent "
            "FOR EACH ROW EXECUTE FUNCTION prevent_record_mutation()",
            'Changed "public"."core_auditevent" trigger "audit_immutable" (trigger definition).',
        ),
        (
            "CREATE OR REPLACE FUNCTION prevent_record_mutation() RETURNS trigger "
            "LANGUAGE plpgsql AS $$BEGIN RAISE EXCEPTION 'private function body'; END;$$",
            'Changed "public"."core_auditevent" trigger "audit_immutable" (function definition).',
        ),
    ],
    ids=["disabled", "replica", "always", "missing", "added", "trigger-only", "function-only"],
)
def test_compare_names_drift_without_sql_output(reference, statement, expected):
    _execute(statement)
    stdout = StringIO()
    with pytest.raises(CommandError) as error:
        call_command("verify_history_triggers", "--compare", reference, stdout=stdout)
    assert expected in str(error.value)
    assert "private function body" not in str(error.value)
    assert "private function body" not in _capture()
    assert stdout.getvalue() == ""


def test_scope_excludes_unrelated_and_shadowed_relations(reference):
    _execute(
        "CREATE TABLE core_retired_record (id integer)",
        "CREATE TRIGGER retired_immutable BEFORE UPDATE ON core_retired_record "
        "FOR EACH ROW EXECUTE FUNCTION prevent_record_mutation()",
        "CREATE SCHEMA shadow",
        "CREATE TABLE shadow.core_auditevent (id integer)",
        "CREATE TRIGGER shadow_immutable BEFORE UPDATE ON shadow.core_auditevent "
        "FOR EACH ROW EXECUTE FUNCTION prevent_record_mutation()",
        "SET LOCAL search_path = public, shadow",
    )
    assert "History trigger inventory matches." in _capture("--compare", reference)


def test_resolves_an_app_table_in_its_configured_schema(db):
    _execute(
        'CREATE SCHEMA "app.history"',
        'ALTER TABLE core_auditevent SET SCHEMA "app.history"',
        'SET LOCAL search_path = "app.history", public',
    )
    inventory = json.loads(_capture())
    assert {
        row["schema"] for row in inventory["triggers"] if row["trigger"] == "audit_immutable"
    } == {"app.history"}


@pytest.mark.django_db(transaction=True)
def test_inventory_preserves_settings_in_readonly_repeatable_read():
    original = _capture()
    with transaction.atomic():
        _execute(
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY",
            "SET LOCAL search_path = pg_catalog, public",
            "SET LOCAL quote_all_identifiers = on",
        )
        assert _capture() == original
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT current_setting('transaction_isolation'), "
                "current_setting('transaction_read_only'), current_setting('search_path'), "
                "current_setting('quote_all_identifiers')"
            )
            assert cursor.fetchone() == ("repeatable read", "on", "pg_catalog, public", "on")
    assert connection.get_autocommit()


def test_empty_target_fails_inventory_and_compare(db, reference):
    for row in json.loads(_capture())["triggers"]:
        _execute(
            sql.SQL("DROP TRIGGER {} ON {}.{}").format(
                sql.Identifier(row["trigger"]),
                sql.Identifier(row["schema"]),
                sql.Identifier(row["table"]),
            )
        )
    with pytest.raises(CommandError, match="No history triggers found"):
        _capture()
    with pytest.raises(CommandError, match='Missing "public"."core_auditevent"'):
        _capture("--compare", reference)


_VALID_ENTRY = {
    "schema": "public",
    "table": "core_auditevent",
    "trigger": "audit_immutable",
    "enabled": "O",
    "trigger_sha256": "0" * 64,
    "function_sha256": "0" * 64,
}


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (b"\xff", "must be UTF-8 JSON"),
        (b"x" * (256 * 1024 + 1), "exceeds 256 KiB"),
        (b'{"version":true,"triggers":[]}', "Expected a version 1"),
        (b'{"version":1,"version":1,"triggers":[]}', "with unique keys"),
        (b'{"version":1,"triggers":[{"enabled":"D","enabled":"O"}]}', "with unique keys"),
        (b'{"version":1,"triggers":[]}', "is empty"),
        (
            json.dumps({"version": 1, "triggers": [_VALID_ENTRY, _VALID_ENTRY]}).encode(),
            "Duplicate trigger",
        ),
        (
            json.dumps(
                {"version": 1, "triggers": [_VALID_ENTRY | {"trigger_sha256": "private detail"}]}
            ).encode(),
            "Invalid entry",
        ),
    ],
)
def test_invalid_saved_inventory_fails_before_querying(tmp_path, payload, message):
    path = tmp_path / "invalid.json"
    path.write_bytes(payload)
    with pytest.raises(CommandError, match=message) as error:
        _capture("--compare", str(path))
    assert "private detail" not in str(error.value)


def test_escapes_catalog_names_in_comparison(reference):
    name = "unsafe\n\x1b[31m_immutable"
    _execute(
        sql.SQL(
            "CREATE TRIGGER {} BEFORE UPDATE ON core_auditevent "
            "FOR EACH ROW EXECUTE FUNCTION prevent_record_mutation()"
        ).format(sql.Identifier(name))
    )
    with pytest.raises(CommandError) as error:
        _capture("--compare", reference)
    message = str(error.value)
    assert json.dumps(name) in message
    assert name not in message


def test_database_error_hides_connection_details(monkeypatch):
    def unavailable():
        raise OperationalError("private connection detail")

    monkeypatch.setattr(connection, "get_autocommit", unavailable)
    stdout = StringIO()
    with pytest.raises(CommandError, match="Could not read the history triggers") as error:
        call_command("verify_history_triggers", stdout=stdout)
    assert "private connection detail" not in str(error.value)
    assert stdout.getvalue() == ""
