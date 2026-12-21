import json
import os
import re
import shutil
import socket
import stat
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from hashlib import sha256
from io import StringIO
from tempfile import TemporaryFile
from types import SimpleNamespace

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.utils import timezone
from psycopg import Connection
from psycopg.conninfo import make_conninfo
from psycopg.pq import ConnStatus, PGconn

from core.audit import record_event
from core.management.commands import backup_with_inventory
from core.models import LabLogo


def _create_logo(uploader, filename, *, valid=True):
    image = filename.encode("ascii")
    return LabLogo.objects.create(
        filename=filename,
        sha256=sha256(image).hexdigest() if valid else "0" * 64,
        image=image,
        content_type="image/png",
        width=8,
        height=8,
        size=len(image),
        uploaded_by=uploader,
    )


def _live_inventory():
    stdout = StringIO()
    call_command("verify_stored_files", "--format", "manifest", stdout=stdout)
    return json.loads(stdout.getvalue())


def _write_synthetic_dump(snapshot, dump_file):
    dump_file.write(b"PGDMP synthetic archive")


@pytest.fixture
def pg_restore():
    clients = {tool: shutil.which(tool) for tool in ("pg_dump", "pg_restore")}
    versions = []
    for tool, executable in clients.items():
        if executable is None:
            pytest.skip(f"{tool} is required to verify the backup archive")
        result = subprocess.run(
            [executable, "--version"], capture_output=True, text=True, timeout=10
        )
        version = re.search(r"\(PostgreSQL\) (\d+)", result.stdout)
        if result.returncode or version is None:
            pytest.skip(f"Could not identify the installed {tool} client")
        versions.append(int(version[1]))
    dump_major, restore_major = versions
    if dump_major != connection.pg_version // 10000 or restore_major < dump_major:
        pytest.skip("Compatible pg_dump and pg_restore versions are required to verify the archive")
    return clients["pg_restore"]


@pytest.mark.django_db(transaction=True)
def test_dump_service_uses_selected_multihost_endpoint():
    connection.ensure_connection()
    current = connection.connection.pgconn
    if not current.hostaddr:
        pytest.skip("An IPv4 or IPv6 PostgreSQL connection is required for the multihost test")

    # The first endpoint refuses connections while this socket owns its port without listening.
    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        params = connection.connection.info.get_parameters()
        params.update(
            host=f"synthetic-unavailable.invalid,{current.host.decode()}",
            hostaddr=f"127.0.0.1,{current.hostaddr.decode()}",
            port=f"{unavailable.getsockname()[1]},{current.port.decode()}",
            password=current.password.decode(),
            connect_timeout=3,
        )
        # Let libpq choose the endpoint so its connection still carries the configured lists.
        raw_multihost = PGconn.connect(make_conninfo(**params).encode())
        with Connection(raw_multihost) as multihost, TemporaryFile() as service_file:
            assert raw_multihost.status == ConnStatus.OK
            endpoint_keys = {b"host", b"hostaddr", b"port"}
            configured = {
                option.keyword: option.val
                for option in raw_multihost.info
                if option.keyword in endpoint_keys
            }
            assert configured == {key: params[key.decode()].encode() for key in endpoint_keys}

            backup_with_inventory._dump_service_file(multihost, service_file)
            service_endpoint = {}
            for line in service_file:
                key, _, value = line.rstrip(b"\n").partition(b"=")
                if key in endpoint_keys:
                    service_endpoint[key] = value

    assert service_endpoint == {
        b"host": current.host,
        b"hostaddr": current.hostaddr,
        b"port": current.port,
    }


@pytest.mark.parametrize("working_directory", [None, b"/original"], ids=["serial", "parallel"])
def test_dump_service_preserves_connection_paths(monkeypatch, working_directory):
    params = {
        b"sslrootcert": b"system",
        b"passfile": b"connection/../pgpass",
        b"sslcert": b"",
        b"sslcrl": b"/trust/client.crl",
        b"sslkey": b"engine:key",
    }
    options = [
        SimpleNamespace(keyword=key, val=value, envvar=None) for key, value in params.items()
    ]
    raw_connection = SimpleNamespace(
        pgconn=SimpleNamespace(host=None, hostaddr=None, port=None, password=None, info=options)
    )
    monkeypatch.setenv("SSL_CERT_FILE", "trust/lab:ca.pem")
    monkeypatch.setenv("SSL_CERT_DIR", ":trust/certs::/trust/certs:other:")

    with TemporaryFile() as service_file:
        env = backup_with_inventory._dump_service_file(
            raw_connection, service_file, working_directory=working_directory
        )
        next(service_file)
        service_params = dict(line.rstrip(b"\n").split(b"=", 1) for line in service_file)

    prefix = b"/original/" if working_directory else b""
    assert env[b"SSL_CERT_FILE"] == prefix + b"trust/lab:ca.pem"
    assert env[b"SSL_CERT_DIR"] == b":".join(
        (b"", prefix + b"trust/certs", b"", b"/trust/certs", prefix + b"other", b"")
    )
    assert service_params == params | {b"passfile": prefix + params[b"passfile"]}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("jobs", [[], ["--jobs", "2"]], ids=["default-serial", "parallel"])
def test_backup_pairs_dump_and_inventory_at_export_time(
    staff, tmp_path, monkeypatch, pg_restore, jobs, custody_sheet
):
    uploader = staff("synthetic-backup-uploader", "admin")
    original = _create_logo(uploader, "synthetic-before-snapshot.png")
    later_filename = "synthetic-after-snapshot.png"
    before = _live_inventory()
    assert before["categories"]["Laboratory logos"]["count"] == 1
    assert before["categories"]["Custody sheet PDFs"]["count"] == 1
    record_output = StringIO()
    call_command("verify_backup_records", stdout=record_output)
    records_before = json.loads(record_output.getvalue())
    export_snapshot = backup_with_inventory._exported_snapshot

    def commit_later_logo():
        try:
            with transaction.atomic():
                later = _create_logo(uploader, later_filename)
                record_event(actor=uploader, action="synthetic.logo.added", obj=later)
        finally:
            connection.close()

    @contextmanager
    def export_then_commit():
        with export_snapshot() as snapshot:
            with connection.cursor() as cursor:
                cursor.execute("SHOW transaction_isolation")
                assert cursor.fetchone() == ("repeatable read",)
                cursor.execute("SHOW transaction_read_only")
                assert cursor.fetchone() == ("on",)
            # Commit the new row after export and before either consumer reads.
            with ThreadPoolExecutor(max_workers=1) as writer:
                writer.submit(commit_later_logo).result(timeout=30)
            yield snapshot

    monkeypatch.setattr(backup_with_inventory, "_exported_snapshot", export_then_commit)
    output = tmp_path / "backup"
    call_command("backup_with_inventory", "--output", str(output), *jobs)

    assert stat.S_IMODE(output.stat().st_mode) == 0o700
    assert {path.name for path in output.iterdir()} == {
        "database.dump",
        "source-files.json",
        "source-records.json",
        "source-triggers.json",
    }
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in output.glob("*.json"))
    inventory = json.loads((output / "source-files.json").read_text(encoding="utf-8"))
    assert inventory["version"] == 1
    assert inventory == before
    records = output / "source-records.json"
    assert json.loads(records.read_text()) == records_before
    with pytest.raises(CommandError, match="audit"):
        call_command("verify_backup_records", "--compare", str(records))

    call_command("verify_history_triggers", "--compare", str(output / "source-triggers.json"))

    dump = output / "database.dump"
    if jobs:
        assert dump.is_dir()
        assert stat.S_IMODE(dump.stat().st_mode) == 0o700
        assert (dump / "toc.dat").is_file()
        assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in dump.iterdir())
    else:
        assert stat.S_IMODE(dump.stat().st_mode) == 0o600
        with dump.open("rb") as archive:
            assert archive.read(5) == b"PGDMP"
    restore_sql = subprocess.run(
        [
            pg_restore,
            "--data-only",
            "--table=core_lablogo",
            "--table=commercial_custodysheetfile",
            "--file=-",
            str(dump),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout
    assert original.filename in restore_sql
    assert original.sha256 in restore_sql
    assert later_filename not in restore_sql
    assert str(custody_sheet.pk) in restore_sql
    assert custody_sheet.content.hex() in restore_sql
    assert connection.get_autocommit()
    assert _live_inventory()["categories"]["Laboratory logos"]["count"] == 2


@pytest.mark.parametrize(
    "jobs, message",
    [
        ("0", "positive integer"),
        ("-1", "positive integer"),
        ("two", "invalid int value"),
        (str(2**31), "cannot exceed"),
    ],
)
def test_backup_rejects_invalid_jobs_before_creating_output(tmp_path, jobs, message):
    output = tmp_path / "backup"
    with pytest.raises(CommandError, match=message):
        call_command("backup_with_inventory", "--jobs", jobs, "--output", str(output))
    assert not output.exists()


@pytest.mark.parametrize("existing", ["directory", "file", "dangling symlink"])
def test_backup_rejects_existing_output_without_changing_it(tmp_path, existing):
    output = tmp_path / "backup"
    original = b"original synthetic bytes"
    preserved = output
    if existing == "directory":
        output.mkdir()
        preserved = output / "database.dump"
        preserved.write_bytes(original)
    elif existing == "file":
        output.write_bytes(original)
    else:
        preserved = tmp_path / "missing-target"
        output.symlink_to(preserved)

    with pytest.raises(CommandError, match="already exists"):
        call_command("backup_with_inventory", output=str(output))

    if existing == "dangling symlink":
        assert output.readlink() == preserved
        assert not preserved.exists()
    else:
        assert preserved.read_bytes() == original
        if existing == "directory":
            assert list(output.iterdir()) == [preserved]


@pytest.mark.django_db(transaction=True)
def test_backup_resolves_parent_after_following_symlink(tmp_path, monkeypatch):
    physical_parent = tmp_path / "physical-parent"
    physical_child = physical_parent / "child"
    physical_child.mkdir(parents=True)
    symlink = tmp_path / "link"
    symlink.symlink_to(physical_child, target_is_directory=True)
    lexical_output = tmp_path / "backup"
    lexical_output.mkdir()
    original = lexical_output / "database.dump"
    original.write_bytes(b"existing synthetic archive")
    monkeypatch.setattr(backup_with_inventory, "_dump_database", _write_synthetic_dump)

    call_command("backup_with_inventory", output=str(symlink / ".." / "backup"))

    physical_output = physical_parent / "backup"
    output_files = {path.name for path in physical_output.iterdir()}
    assert output_files == {
        "database.dump",
        "source-files.json",
        "source-records.json",
        "source-triggers.json",
    }
    assert list(lexical_output.iterdir()) == [original]
    assert original.read_bytes() == b"existing synthetic archive"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("jobs", [1, 2], ids=["serial", "parallel"])
def test_backup_removes_partial_dump_without_exposing_diagnostics(tmp_path, monkeypatch, jobs):
    fake_dump = tmp_path / "pg_dump"
    server_major = connection.pg_version // 10000
    fake_dump.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = --version ]; then\n'
        f"    printf 'pg_dump (PostgreSQL) {server_major}.0\\n'\n"
        "    exit 0\n"
        "fi\n"
        'printf "dump called" > "$0.attempted"\n'
        'for arg in "$@"; do\n'
        '    case "$arg" in\n'
        '        --jobs=2) printf " with 2 jobs" >> "$0.attempted" ;;\n'
        "        --file=*)\n"
        '            mkdir "${arg#--file=}" || exit 2\n'
        '            printf "PGDMP partial archive" > "${arg#--file=}/toc.dat" ;;\n'
        "    esac\n"
        "done\n"
        "printf 'PGDMP partial archive'\n"
        "printf 'synthetic private diagnostic' >&2\n"
        "exit 1\n",
        encoding="ascii",
    )
    fake_dump.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    monkeypatch.setattr(backup_with_inventory.tempfile, "tempdir", str(tmp_path))
    output = tmp_path / "backup"
    stdout, stderr = StringIO(), StringIO()

    with pytest.raises(CommandError, match="pg_dump failed") as error:
        call_command(
            "backup_with_inventory", output=str(output), jobs=jobs, stdout=stdout, stderr=stderr
        )

    assert "synthetic private diagnostic" not in str(error.value)
    assert "synthetic private diagnostic" not in stdout.getvalue() + stderr.getvalue()
    attempted = tmp_path / "pg_dump.attempted"
    assert attempted.read_text(encoding="ascii") == (
        "dump called with 2 jobs" if jobs == 2 else "dump called"
    )
    assert set(tmp_path.iterdir()) == {fake_dump, attempted, output}
    assert list(output.iterdir()) == []
    assert connection.get_autocommit()


@pytest.mark.django_db(transaction=True)
def test_parallel_dump_stays_in_open_output_after_parent_symlink_changes(
    tmp_path, monkeypatch, pg_restore
):
    physical_parent = tmp_path / "physical-parent"
    physical_parent.mkdir()
    alternate_parent = tmp_path / "alternate-parent"
    alternate_parent.mkdir()
    symlink = tmp_path / "link"
    symlink.symlink_to(physical_parent, target_is_directory=True)
    original_dump = backup_with_inventory._dump_database

    def retarget_before_dump(*args, **kwargs):
        symlink.unlink()
        symlink.symlink_to(alternate_parent, target_is_directory=True)
        original_dump(*args, **kwargs)

    monkeypatch.setattr(backup_with_inventory, "_dump_database", retarget_before_dump)

    call_command("backup_with_inventory", output=str(symlink / "backup"), jobs=2)

    assert (physical_parent / "backup" / "database.dump" / "toc.dat").is_file()
    assert (physical_parent / "backup" / "source-files.json").is_file()
    assert list(alternate_parent.iterdir()) == []


@pytest.mark.django_db(transaction=True)
def test_parallel_dump_does_not_replace_existing_archive_directory(tmp_path, monkeypatch):
    output = tmp_path / "backup"
    final = output / "database.dump"

    def write_staged_dump_and_create_destination(snapshot, *, jobs, directory):
        staged = output / ".database.dump.partial" / "database.dump"
        staged.mkdir()
        (staged / "toc.dat").write_bytes(b"PGDMP synthetic archive")
        final.mkdir()

    monkeypatch.setattr(
        backup_with_inventory, "_dump_database", write_staged_dump_and_create_destination
    )

    with pytest.raises(CommandError, match="Could not write the paired backup"):
        call_command("backup_with_inventory", output=str(output), jobs=2)

    assert list(output.iterdir()) == [final]
    assert list(final.iterdir()) == []
    assert connection.get_autocommit()


@pytest.mark.django_db(transaction=True)
def test_parallel_dump_sync_failure_discards_partial_backup(tmp_path, monkeypatch, pg_restore):
    output = tmp_path / "backup"
    sync = os.fsync

    def fail_toc_sync(fd):
        if stat.S_ISREG(os.fstat(fd).st_mode) and os.pread(fd, 5, 0) == b"PGDMP":
            raise OSError("synthetic archive sync failure")
        sync(fd)

    monkeypatch.setattr(backup_with_inventory.os, "fsync", fail_toc_sync)

    with pytest.raises(CommandError, match="Could not write the paired backup"):
        call_command("backup_with_inventory", output=str(output), jobs=2)

    assert list(output.iterdir()) == []
    assert connection.get_autocommit()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("failing_command", ["verify_backup_records", "verify_history_triggers"])
def test_summary_failure_discards_partial_files(tmp_path, monkeypatch, failing_command):
    def fail_summary(name, *args, **kwargs):
        if name == failing_command:
            kwargs["stdout"].write("partial summary")
            raise CommandError("Could not read the inventory")
        return call_command(name, *args, **kwargs)

    monkeypatch.setattr(backup_with_inventory, "call_command", fail_summary)
    output = tmp_path / "backup"
    with pytest.raises(CommandError, match="Could not read the inventory"):
        call_command("backup_with_inventory", output=str(output))

    assert list(output.iterdir()) == []
    assert connection.get_autocommit()


@pytest.mark.django_db(transaction=True)
def test_backup_leaves_no_output_when_inventory_verification_fails(staff, tmp_path, monkeypatch):
    uploader = staff("synthetic-corrupt-logo-uploader", "admin")
    _create_logo(uploader, "synthetic-incorrect-digest.png", valid=False)
    monkeypatch.setattr(backup_with_inventory, "_dump_database", _write_synthetic_dump)
    output = tmp_path / "backup"

    with pytest.raises(CommandError, match="verification failed"):
        call_command("backup_with_inventory", output=str(output))

    assert list(tmp_path.iterdir()) == [output]
    assert list(output.iterdir()) == []
    assert connection.get_autocommit()


def _packed_kit(staff):
    from decimal import Decimal

    from catalog.models import Analyte, BottleType, BottleTypeTest, Method, TestDefinition
    from receipt.kits import pack_kit, save_kit_template
    from receipt.models import Client, Project

    project = Project.objects.create(client=Client.objects.create(name="Restore"), name="P")
    test = TestDefinition.objects.create(
        method=Method.objects.create(code="RST", version="1", title="t"),
        analyte=Analyte.objects.create(name="Restore analyte"),
        matrix="water",
        unit="mg/L",
    )
    bottle = BottleType.objects.create(
        code="RST-1",
        name="b",
        container_type="c",
        preservative="None",
        nominal_volume=Decimal("500.125"),
        volume_unit="mL",
    )
    BottleTypeTest.objects.create(bottle_type=bottle, test=test)
    manager = staff("restore-kit-pm", "project_manager")
    template, _ = save_kit_template(
        actor=manager,
        project=project,
        name="T",
        lines=[{"bottle_type": bottle, "quantity": 3, "tests": [test]}],
    )
    return pack_kit(actor=manager, template=template)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("jobs", [[], ["--jobs", "2"]], ids=["default-serial", "parallel"])
def test_a_backup_with_packed_kits_restores_into_an_empty_database_and_verifies(
    staff, tmp_path, pg_restore, jobs
):
    """The documented path: backup_with_inventory, restore into an empty database (the loaded
    kits are sealed, their children load before the guards exist), then verify_paired_restore."""
    import psycopg

    from accounts.models import User
    from commercial import kit_custody

    kit = _packed_kit(staff)
    # A client starts a custody record from the kit: the link and the assigned bottles are data
    # a restore must bring back.
    sampler = User.objects.create_user(
        "restore-sampler", "restore-sampler@example.invalid", "x" * 14, client=kit.project.client
    )
    submission = kit_custody.start_custody_record(actor=sampler, reference=kit.number)
    output = tmp_path / "backup"
    call_command("backup_with_inventory", "--output", str(output), *jobs)

    source = connection.settings_dict
    restored = f"{source['NAME']}_restore"
    endpoint = {"host": source["HOST"], "port": source["PORT"], "user": source["USER"]}
    with psycopg.connect(
        dbname="postgres", password=source["PASSWORD"], autocommit=True, **endpoint
    ) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{restored}"')
        admin.execute(f'CREATE DATABASE "{restored}"')
        try:
            subprocess.run(
                [
                    pg_restore,
                    "--no-owner",
                    "--exit-on-error",
                    f"--host={endpoint['host']}",
                    f"--port={endpoint['port']}",
                    f"--username={endpoint['user']}",
                    f"--dbname={restored}",
                    *jobs,
                    str(output / "database.dump"),
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=240,
                env={**os.environ, "PGPASSWORD": source["PASSWORD"]},
            )
            original = source["NAME"]
            connection.close()
            source["NAME"] = restored
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT count(*), bool_and(sealed) FROM receipt_kit")
                    assert cursor.fetchone() == (1, True)
                    cursor.execute("SELECT count(*) FROM receipt_kitline")
                    assert cursor.fetchone() == (1,)
                    cursor.execute("SELECT count(*) FROM receipt_kitbottle")
                    assert cursor.fetchone() == (3,)
                    cursor.execute("SELECT submission_id, kit_id FROM commercial_submissionkit")
                    assert cursor.fetchall() == [(submission.pk, kit.pk)]
                    cursor.execute(
                        "SELECT array_agg(b.code ORDER BY b.code) "
                        "FROM commercial_submissionbottle a "
                        "JOIN receipt_kitbottle b ON b.id = a.kit_bottle_id"
                    )
                    assert cursor.fetchone()[0] == sorted(b.code for b in kit.bottles.all())
                stdout = StringIO()
                call_command("verify_paired_restore", "--inventory-dir", str(output), stdout=stdout)
                assert "All twenty-one recovery record groups match" in stdout.getvalue()
                assert "History trigger inventory matches." in stdout.getvalue()
                # The restored database still seals the kit and refuses an unsealed commit.
                with pytest.raises(Exception, match="before it is sealed"):
                    with transaction.atomic(), connection.cursor() as cursor:
                        cursor.execute(
                            "INSERT INTO receipt_kitbottle (kit_id, line_id, sequence, code) "
                            "SELECT kit_id, line_id, 99, 'KIT-RESTORED-099' FROM receipt_kitbottle "
                            "LIMIT 1"
                        )
            finally:
                connection.close()
                source["NAME"] = original
        finally:
            admin.execute(f'DROP DATABASE IF EXISTS "{restored}" WITH (FORCE)')
    assert kit.pk


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("jobs", [[], ["--jobs", "2"]], ids=["default-serial", "parallel"])
def test_a_backup_with_calibration_reviews_restores_and_keeps_its_guards(
    staff, tmp_path, pg_restore, jobs
):
    """Acceptances, a closed failure review, its items and decisions load into an empty database
    (their guards are created after the data) and the restored database still refuses a late
    item or decision."""
    import psycopg

    from laboratory.tests.test_calibration import closed_review_scenario

    review = closed_review_scenario(
        staff("bk-analyst", "analyst"), staff("bk-reviewer", "reviewer"), staff("bk-admin", "admin")
    )
    # a calibration counted as accepted by the migration, as an upgraded database holds
    from laboratory import equipment as equipment_service
    from laboratory.storage_temperatures import record_reading
    from laboratory.tests.test_calibration import legacy_acceptance

    legacy_acceptance(
        equipment_service.record_equipment_event(
            actor=review.opened_by,
            equipment_id=review.equipment_id,
            kind="calibration",
            performed_on=timezone.localdate() - timedelta(days=30),
            performed_by=review.opened_by,
            outcome="acceptable",
        )
    )
    cooler = equipment_service.save_equipment(
        actor=staff("bk-equipment-admin", "admin"),
        asset_id="SYN-BK-COOLER",
        name="Synthetic cooler",
        location="Sample storage",
        storage_temperature_min=0,
        storage_temperature_max=6,
    )
    reading = record_reading(
        actor=review.opened_by,
        equipment_id=cooler.pk,
        observed_at=timezone.now(),
        reading_text="7.10",
        thermometer_name="Synthetic thermometer",
    )
    correction = record_reading(
        actor=review.opened_by,
        equipment_id=cooler.pk,
        observed_at=reading.observed_at,
        reading_text="1.70",
        thermometer_name=reading.thermometer_name,
        corrects_id=reading.pk,
        reason="Transcription corrected",
    )
    output = tmp_path / "backup"
    call_command("backup_with_inventory", "--output", str(output), *jobs)
    records = json.loads((output / "source-records.json").read_text(encoding="utf-8"))["records"]
    assert records["storage_temperature_readings"] == {"count": 2, "max_id": str(correction.pk)}
    source = connection.settings_dict
    restored = f"{source['NAME']}_restore"
    endpoint = {"host": source["HOST"], "port": source["PORT"], "user": source["USER"]}
    with psycopg.connect(
        dbname="postgres", password=source["PASSWORD"], autocommit=True, **endpoint
    ) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{restored}"')
        admin.execute(f'CREATE DATABASE "{restored}"')
        try:
            subprocess.run(
                [
                    pg_restore,
                    "--no-owner",
                    "--exit-on-error",
                    f"--host={endpoint['host']}",
                    f"--port={endpoint['port']}",
                    f"--username={endpoint['user']}",
                    f"--dbname={restored}",
                    *jobs,
                    str(output / "database.dump"),
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=240,
                env={**os.environ, "PGPASSWORD": source["PASSWORD"]},
            )
            original = source["NAME"]
            connection.close()
            source["NAME"] = restored
            try:
                with connection.cursor() as cursor:
                    for table, expected in (
                        ("laboratory_failurereview", 1),
                        ("laboratory_failurereviewitem", 1),
                        ("laboratory_failurereviewdecision", 1),
                        ("laboratory_failurereviewclosure", 1),
                        ("laboratory_calibrationacceptance", 2),
                    ):
                        cursor.execute(f"SELECT count(*) FROM {table}")
                        assert cursor.fetchone() == (expected,), table
                    cursor.execute(
                        "SELECT reading_text, corrects_id, outside_range "
                        "FROM laboratory_storagetemperaturereading ORDER BY id"
                    )
                    assert cursor.fetchall() == [("7.10", None, True), ("1.70", reading.pk, False)]
                stdout = StringIO()
                call_command("verify_paired_restore", "--inventory-dir", str(output), stdout=stdout)
                assert "All twenty-one recovery record groups match" in stdout.getvalue()
                assert "History trigger inventory matches." in stdout.getvalue()
                with pytest.raises(Exception, match="Legacy acceptances were created"):
                    with transaction.atomic(), connection.cursor() as cursor:
                        cursor.execute(
                            "INSERT INTO laboratory_calibrationacceptance "
                            "(event_id, basis, accepted_by_id, accepted_at, note) "
                            "SELECT id, 'legacy', NULL, now(), '' FROM laboratory_equipmentevent "
                            "WHERE outcome = 'acceptable' LIMIT 1"
                        )
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT count(*) FROM laboratory_calibrationacceptance "
                        "WHERE basis = 'legacy'"
                    )
                    assert cursor.fetchone() == (1,)  # the restored legacy row survived
                with pytest.raises(Exception, match="no more decisions"):
                    with transaction.atomic(), connection.cursor() as cursor:
                        cursor.execute(
                            "INSERT INTO laboratory_failurereviewdecision "
                            "(item_id, decision, reason, decided_by_id, decided_at) "
                            "SELECT id, 'affected', 'late', %s, now() "
                            "FROM laboratory_failurereviewitem LIMIT 1",
                            [review.opened_by_id],
                        )
                with pytest.raises(Exception, match="only in the transaction that opens it"):
                    with transaction.atomic(), connection.cursor() as cursor:
                        cursor.execute(
                            "INSERT INTO laboratory_failurereviewitem "
                            "(review_id, batch_id, source, used_at, assignment) "
                            "SELECT review_id, batch_id, 'batch_equipment', now(), 'late:1' "
                            "FROM laboratory_failurereviewitem LIMIT 1"
                        )
            finally:
                connection.close()
                source["NAME"] = original
        finally:
            admin.execute(f'DROP DATABASE IF EXISTS "{restored}" WITH (FORCE)')
