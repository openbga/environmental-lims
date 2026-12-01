import json
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from core.audit import record_event

INVENTORY_COMMANDS = ("verify_backup_records", "verify_history_triggers")


def _capture(command, *args):
    stdout = StringIO()
    call_command(command, *args, stdout=stdout)
    return stdout.getvalue()


@pytest.mark.django_db(transaction=True)
def test_capture_and_compare_use_an_open_external_snapshot(staff, tmp_path, export_snapshot):
    actor = staff("manual-snapshot-actor", "admin")
    with transaction.atomic():
        original = record_event(actor=actor, action="synthetic.before_export", obj=actor)
    baseline = {command: _capture(command) for command in INVENTORY_COMMANDS}
    references = {}

    with export_snapshot() as snapshot:
        with transaction.atomic():
            record_event(actor=actor, action="synthetic.after_export", obj=actor)

        for command in INVENTORY_COMMANDS:
            captured = _capture(command, "--snapshot", snapshot)
            assert captured == baseline[command]
            assert json.loads(captured)["version"] == 1
            reference = tmp_path / f"{command}.json"
            reference.write_text(captured, encoding="utf-8")
            references[command] = str(reference)
            assert "match" in _capture(command, "--snapshot", snapshot, "--compare", str(reference))

        audit = json.loads(baseline["verify_backup_records"])["records"]["audit"]
        assert audit == {"count": 1, "max_id": str(original.pk)}
        live = json.loads(_capture("verify_backup_records"))
        assert live["records"]["audit"]["count"] == 2
        with pytest.raises(CommandError, match="audit"):
            _capture("verify_backup_records", "--compare", references["verify_backup_records"])

    assert connection.get_autocommit()


@pytest.mark.parametrize("command", INVENTORY_COMMANDS)
@pytest.mark.parametrize("snapshot", ["", "synthetic invalid snapshot"])
def test_malformed_snapshot_fails_without_output(command, snapshot):
    stdout, stderr = StringIO(), StringIO()
    with pytest.raises(CommandError, match=r"^--snapshot requires a PostgreSQL snapshot ID\.$"):
        call_command(command, "--snapshot", snapshot, stdout=stdout, stderr=stderr)
    assert stdout.getvalue() == stderr.getvalue() == ""


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("command", INVENTORY_COMMANDS)
def test_expired_snapshot_fails_without_output_or_exposing_id(command, export_snapshot):
    with export_snapshot() as snapshot:
        pass

    stdout, stderr = StringIO(), StringIO()
    with CaptureQueriesContext(connection) as captured:
        with pytest.raises(CommandError, match="Could not import the PostgreSQL snapshot") as error:
            call_command(command, "--snapshot", snapshot, stdout=stdout, stderr=stderr)

    assert snapshot not in str(error.value)
    assert all(snapshot not in query["sql"] for query in captured)
    assert stdout.getvalue() == stderr.getvalue() == ""
    assert connection.get_autocommit()
    assert _capture(command)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("command", INVENTORY_COMMANDS)
@pytest.mark.parametrize("caller_transaction", ["django", "psycopg"])
def test_snapshot_rejects_caller_transaction(command, caller_transaction, export_snapshot):
    connection.ensure_connection()
    begin = (
        transaction.atomic if caller_transaction == "django" else connection.connection.transaction
    )
    with export_snapshot() as snapshot, begin():
        stdout, stderr = StringIO(), StringIO()
        with pytest.raises(CommandError, match="requires a fresh PostgreSQL transaction"):
            call_command(command, "--snapshot", snapshot, stdout=stdout, stderr=stderr)
        assert stdout.getvalue() == stderr.getvalue() == ""
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            assert cursor.fetchone() == (1,)
