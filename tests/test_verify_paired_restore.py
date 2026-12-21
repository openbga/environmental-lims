import json
from concurrent.futures import ThreadPoolExecutor
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction

from core.audit import record_event
from core.models import LabLogo

pytestmark = pytest.mark.django_db(transaction=True)

FILES = "source-files.json"
RECORDS = "source-records.json"
TRIGGERS = "source-triggers.json"


@pytest.fixture
def inventories(tmp_path):
    directory = tmp_path / "-backup"
    directory.mkdir()
    for filename, command in (
        (FILES, ("verify_stored_files", "--format", "manifest")),
        (RECORDS, ("verify_backup_records",)),
        (TRIGGERS, ("verify_history_triggers",)),
    ):
        with (directory / filename).open("w", encoding="utf-8") as output:
            call_command(*command, stdout=output)
    return directory


def _verify(inventories, stdout, stderr):
    call_command(
        "verify_paired_restore", "--inventory-dir", str(inventories), stdout=stdout, stderr=stderr
    )


def _assert_success(stdout, stderr):
    output = stdout.getvalue()
    assert "Stored file inventory matches." in output
    assert "All twenty-one recovery record groups match" in output
    assert "History trigger inventory matches." in output
    assert stderr.getvalue() == ""
    assert connection.get_autocommit()


def _assert_failure(inventories, filename, diagnostic, stderr=None):
    stdout = StringIO()
    stderr = StringIO() if stderr is None else stderr
    with pytest.raises(CommandError) as error:
        _verify(inventories, stdout, stderr)
    assert str(error.value).startswith(f"{filename}: ")
    assert diagnostic in str(error.value)
    assert stdout.getvalue() == ""
    assert connection.get_autocommit()


def test_verifies_all_three_inventories_without_an_archive(inventories, monkeypatch):
    assert {path.name for path in inventories.iterdir()} == {FILES, RECORDS, TRIGGERS}
    monkeypatch.chdir(inventories.parent)
    stdout, stderr = StringIO(), StringIO()

    call_command(
        "verify_paired_restore", f"--inventory-dir={inventories.name}", stdout=stdout, stderr=stderr
    )

    _assert_success(stdout, stderr)


@pytest.mark.parametrize("filename", [FILES, RECORDS, TRIGGERS])
def test_missing_reference_identifies_its_filename(inventories, filename):
    (inventories / filename).unlink()

    _assert_failure(inventories, filename, "Could not read")


@pytest.mark.parametrize("filename", [FILES, RECORDS, TRIGGERS])
def test_malformed_reference_is_rejected(inventories, filename):
    (inventories / filename).write_text('{"private synthetic input"', encoding="utf-8")

    _assert_failure(inventories, filename, "JSON")


@pytest.mark.parametrize(
    ("filename", "diagnostic"),
    [
        (FILES, "Laboratory logos: SHA-256 digest differs at the same count"),
        (RECORDS, "Recovery record summary differs for report_files."),
        (TRIGGERS, 'trigger "audit_immutable" (firing mode).'),
    ],
)
def test_each_inventory_mismatch_retains_its_diagnostic(inventories, filename, diagnostic):
    reference = inventories / filename
    saved = json.loads(reference.read_text(encoding="utf-8"))
    if filename == FILES:
        saved["categories"]["Laboratory logos"]["sha256"] = "0" * 64
    elif filename == RECORDS:
        saved["records"]["report_files"]["count"] += 1
    else:
        audit_trigger = next(
            row for row in saved["triggers"] if row["trigger"] == "audit_immutable"
        )
        audit_trigger["enabled"] = "D"
    reference.write_text(json.dumps(saved), encoding="utf-8")

    _assert_failure(inventories, filename, diagnostic)


def test_preserves_stored_file_failure_details(inventories, staff):
    image = b"synthetic logo bytes"
    logo = LabLogo.objects.create(
        uploaded_by=staff("restore-logo-uploader", "admin"),
        image=image,
        sha256="0" * 64,
        content_type="image/png",
        width=8,
        height=8,
        size=len(image),
    )
    stderr = StringIO()

    _assert_failure(inventories, FILES, "Stored file verification failed", stderr=stderr)

    assert f"core.LabLogo pk={logo.pk}" in stderr.getvalue()
    assert "SHA-256" in stderr.getvalue()


def test_all_checks_share_one_read_only_snapshot(inventories, staff):
    actor = staff("restore-snapshot-actor", "admin")
    stages = {
        'FROM "reporting_reportversion"': FILES,
        "SELECT 'audit', count(*)": RECORDS,
        "FROM app_relations AS relation": TRIGGERS,
    }
    observed = {}

    def commit_audit_event():
        try:
            with transaction.atomic():
                record_event(actor=actor, action="synthetic.after_file_read", obj=actor)
        finally:
            connection.close()

    def observe_stage(execute, query, params, many, context):
        result = execute(query, params, many, context)
        stage = next((name for marker, name in stages.items() if marker in query), None)
        if stage is None or stage in observed:
            return result
        # Read the transaction state without calling the query wrapper again.
        with connection.connection.cursor() as cursor:
            cursor.execute(
                "SELECT current_setting('transaction_isolation'),"
                " current_setting('transaction_read_only'), pg_catalog.pg_current_snapshot()::text"
            )
            observed[stage] = cursor.fetchone()
        if stage == FILES:
            # Commit after the first stage has taken a snapshot, ahead of the record query.
            with ThreadPoolExecutor(max_workers=1) as writer:
                writer.submit(commit_audit_event).result(timeout=30)
        return result

    stdout, stderr = StringIO(), StringIO()
    with connection.execute_wrapper(observe_stage):
        _verify(inventories, stdout, stderr)

    _assert_success(stdout, stderr)
    assert list(observed) == [FILES, RECORDS, TRIGGERS]
    _, _, snapshot = observed[FILES]
    assert all(settings == ("repeatable read", "on", snapshot) for settings in observed.values())
    _assert_failure(inventories, RECORDS, "Recovery record summary differs for audit.")


@pytest.mark.parametrize("caller_transaction", ["django", "psycopg"])
def test_rejects_an_existing_transaction(inventories, caller_transaction):
    stdout, stderr = StringIO(), StringIO()
    begin = (
        transaction.atomic if caller_transaction == "django" else connection.connection.transaction
    )

    with begin():
        with pytest.raises(CommandError, match="requires a fresh PostgreSQL transaction"):
            _verify(inventories, stdout, stderr)
        assert stdout.getvalue() == stderr.getvalue() == ""
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            assert cursor.fetchone() == (1,)

    assert connection.get_autocommit()
