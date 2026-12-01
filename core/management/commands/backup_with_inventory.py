import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager, suppress
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import Error as DjangoDatabaseError
from django.db import connection, transaction
from psycopg import Connection as PsycopgConnection
from psycopg import Error as PsycopgError
from psycopg.pq import TransactionStatus

from core.management.commands import _backup_inventories as inventories

_DUMP = "database.dump"
_DUMP_PARTIAL = ".database.dump.partial"
_INVENTORY_PARTIAL = f".{inventories.FILES}.partial"
_RECORDS_PARTIAL = f".{inventories.RECORDS}.partial"
_TRIGGERS_PARTIAL = f".{inventories.TRIGGERS}.partial"
_DIRECTORY_ARCHIVE = f"{_DUMP_PARTIAL}/{_DUMP}"
_CONNECTION_PATHS = {b"passfile", b"sslcert", b"sslkey", b"sslrootcert", b"sslcrl", b"sslcrldir"}
# pg_dump uses the maximum C int for its POSIX worker limit.
_MAX_JOBS = 2**31 - 1

# macOS does not support traversing /dev/fd/<fd> as a directory path.
_EXEC_IN_DIRECTORY = """\
import os
import sys

directory = int(sys.argv[1])
os.fchdir(directory)
os.close(directory)
os.execv(sys.argv[2], sys.argv[2:])
"""


@contextmanager
def _exported_snapshot():
    if connection.vendor != "postgresql":
        raise CommandError("A paired backup requires PostgreSQL.")
    try:
        if connection.in_atomic_block or not connection.get_autocommit():
            raise CommandError("A paired backup requires a fresh PostgreSQL transaction.")
    except DjangoDatabaseError, ImproperlyConfigured, PsycopgError:
        raise CommandError("Could not connect to PostgreSQL for the paired backup.") from None

    raw_connection = connection.connection
    if not isinstance(raw_connection, PsycopgConnection):
        raise CommandError("A paired backup requires the Psycopg 3 PostgreSQL driver.")
    if raw_connection.info.transaction_status != TransactionStatus.IDLE:
        raise CommandError("A paired backup requires a fresh PostgreSQL transaction.")

    try:
        with transaction.atomic(durable=True):
            with raw_connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                cursor.execute("SELECT pg_catalog.pg_export_snapshot()")
                (snapshot,) = cursor.fetchone()
            yield snapshot
    except DjangoDatabaseError, PsycopgError:
        raise CommandError("A PostgreSQL error interrupted the paired backup.") from None


def _matching_pg_dump(server_version):
    executable = shutil.which("pg_dump")
    if executable is None:
        raise CommandError("Install pg_dump on the backup host and put it on PATH.")
    try:
        result = subprocess.run(
            [executable, "--version"],
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError, subprocess.CalledProcessError:
        raise CommandError("Could not run pg_dump on the backup host.") from None
    version = re.match(rb"pg_dump \(PostgreSQL\) ([0-9]+)\.", result.stdout)
    if version is None or int(version[1]) != server_version // 10000:
        raise CommandError("Use a pg_dump with the same major version as the PostgreSQL server.")
    return executable


def _dump_service_file(raw_connection, service_file, *, service_path=None, working_directory=None):
    env = os.environb.copy()
    env.pop(b"DATABASE_URL", None)
    if service_path is None:
        service_path = f"/dev/fd/{service_file.fileno()}"
    env[b"PGSERVICEFILE"] = os.fsencode(service_path)
    service_file.write(b"[openbga_backup]\n")
    pgconn = raw_connection.pgconn
    options = pgconn.info
    # Pin the selected endpoint, retaining the hostname for TLS certificate validation.
    resolved = {b"host": pgconn.host, b"hostaddr": pgconn.hostaddr, b"port": pgconn.port}
    if pgconn.password:
        # Use the password that libpq selected for this host, including from a passfile.
        resolved[b"password"] = pgconn.password
    # pg_dump supplies its own fallback name, which takes precedence over a service file.
    # Use the configured fallback as the application name when no explicit name was given.
    names = {option.keyword: option.val for option in options}
    if working_directory and names.get(b"sslrootcert") == b"system":
        # OpenSSL reads these overrides directly when libpq uses the system trust store.
        cert_file = env.get(b"SSL_CERT_FILE")
        if cert_file:
            env[b"SSL_CERT_FILE"] = os.path.join(working_directory, cert_file)
        cert_dirs = env.get(b"SSL_CERT_DIR")
        if cert_dirs:
            paths = cert_dirs.split(b":")
            if b":" in working_directory and any(
                path and not os.path.isabs(path) for path in paths
            ):
                raise CommandError(
                    "Use absolute SSL_CERT_DIR paths when the working directory contains a colon."
                )
            env[b"SSL_CERT_DIR"] = b":".join(
                os.path.join(working_directory, path) if path else path for path in paths
            )
    if not names.get(b"application_name") and names.get(b"fallback_application_name"):
        resolved[b"application_name"] = names[b"fallback_application_name"]
    for option in options:
        if option.envvar:
            env.pop(option.envvar, None)
        if option.keyword in {b"service", b"fallback_application_name"}:
            continue
        value = resolved.get(option.keyword, option.val)
        if value is None:
            continue
        if working_directory and value and option.keyword in _CONNECTION_PATHS:
            if not (option.keyword == b"sslrootcert" and value == b"system") and not (
                option.keyword == b"sslkey" and b":" in value
            ):
                value = os.path.join(working_directory, value)
        line = option.keyword + b"=" + value
        # libpq service files have a line length limit and strip trailing whitespace.
        if len(line) >= 1022 or b"\n" in value or value != value.rstrip():
            if option.keyword == b"password":
                env[b"PGPASSWORD"] = value
                continue
            raise CommandError(
                "A PostgreSQL connection setting cannot be passed safely to pg_dump."
            )
        service_file.write(line + b"\n")
    service_file.flush()
    service_file.seek(0)
    return env


def _dump_database(snapshot, dump_file=subprocess.DEVNULL, *, jobs=1, directory=None):
    raw_connection = connection.connection
    executable = _matching_pg_dump(raw_connection.info.server_version)
    args = [
        executable,
        "--no-password",
        "--dbname=service=openbga_backup",
        f"--snapshot={snapshot}",
    ]
    with raw_connection.cursor() as cursor:
        cursor.execute("SELECT current_user, session_user")
        current_user, session_user = cursor.fetchone()
        if current_user != session_user:
            args.append(f"--role={current_user}")

    parallel = jobs > 1
    if parallel:
        if not os.path.isabs(executable):
            args[0] = os.path.join(os.getcwd(), executable)
        args.extend(
            ["--format=directory", f"--jobs={jobs}", f"--file={_DIRECTORY_ARCHIVE}", "--no-sync"]
        )
        args = [sys.executable, "-I", "-S", "-c", _EXEC_IN_DIRECTORY, str(directory), *args]
    else:
        args.append("--format=custom")

    # Parallel workers must read the service independently. Linux /dev/fd opens get their
    # own offsets. On macOS they share an offset, so parallel runs need a mode-0600 named
    # file outside the backup. The context removes it, except after forced process termination.
    named_service = parallel and sys.platform != "linux"
    service = (
        tempfile.NamedTemporaryFile(prefix="openbga-backup-service-")
        if named_service
        else tempfile.TemporaryFile()
    )
    with service as service_file:
        env = _dump_service_file(
            raw_connection,
            service_file,
            service_path=service_file.name if named_service else None,
            # Relative certificate and passfile paths must survive the child changing directory.
            working_directory=os.getcwdb() if parallel else None,
        )
        pass_fds = [] if named_service else [service_file.fileno()]
        if parallel:
            pass_fds.append(directory)
        try:
            subprocess.run(
                args,
                check=True,
                env=env,
                pass_fds=pass_fds,
                stdin=subprocess.DEVNULL,
                stdout=dump_file,
                stderr=subprocess.DEVNULL,
                umask=0o077,
            )
        except OSError, subprocess.CalledProcessError:
            raise CommandError(
                "pg_dump failed. Check the PostgreSQL client, connection and backup permissions."
            ) from None
    if parallel:
        _sync_directory_archive(directory)
    else:
        dump_file.seek(0)
        if dump_file.read(5) != b"PGDMP":
            raise CommandError("pg_dump did not produce a PostgreSQL custom-format archive.")


def _sync_directory_archive(directory):
    invalid_archive = "pg_dump did not produce a PostgreSQL directory-format archive."
    try:
        archive = os.open(
            _DIRECTORY_ARCHIVE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
        )
    except FileNotFoundError:
        raise CommandError(invalid_archive) from None
    try:
        valid_toc = False
        # pg_dump's default sync reports file sync errors without failing. Require every
        # archive member and the archive directory to sync before publishing the backup.
        with os.scandir(archive) as entries:
            for entry in entries:
                if not entry.is_file(follow_symlinks=False):
                    raise CommandError(invalid_archive)
                fd = os.open(entry.name, os.O_RDWR | os.O_NOFOLLOW, dir_fd=archive)
                try:
                    if entry.name == "toc.dat":
                        valid_toc = os.read(fd, 5) == b"PGDMP"
                    os.fsync(fd)
                finally:
                    os.close(fd)
        if not valid_toc:
            raise CommandError(invalid_archive)
        os.fsync(archive)
    finally:
        os.close(archive)


@contextmanager
def _output_directory(path):
    if not path.name:
        raise CommandError("Backup output already exists. Choose a new path.")
    try:
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.mkdir(path.name, 0o700, dir_fd=parent)
            os.fsync(parent)
            fd = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        finally:
            os.close(parent)
    except FileExistsError:
        raise CommandError("Backup output already exists. Choose a new path.") from None
    except OSError:
        raise CommandError("Could not create a private backup output directory.") from None

    try:
        yield fd
    except OSError:
        raise CommandError("Could not write the paired backup. Use a new path to retry.") from None
    finally:
        os.close(fd)


def _create_file(name, mode, directory):
    fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600, dir_fd=directory)
    return os.fdopen(fd, mode, encoding=None if "b" in mode else "utf-8")


class Command(BaseCommand):
    help = "Save a PostgreSQL dump with matching file, record and history trigger inventories."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("--output", required=True, metavar="PATH", help="New backup directory.")
        parser.add_argument(
            "--jobs",
            type=int,
            default=1,
            metavar="N",
            help="Number of pg_dump jobs. The default of 1 writes a custom-format file. "
            "More than 1 writes a directory-format archive.",
        )

    def handle(self, *args, **options):
        jobs = options["jobs"]
        if type(jobs) is not int or jobs < 1:
            raise CommandError("--jobs must be a positive integer.")
        if jobs > _MAX_JOBS:
            raise CommandError(f"--jobs cannot exceed {_MAX_JOBS}.")
        if os.name != "posix" or not Path("/dev/fd").is_dir():
            raise CommandError("Run the paired backup on a Linux or macOS backup host.")
        with _output_directory(Path(options["output"])) as directory:
            created = []
            try:
                with _exported_snapshot() as snapshot:
                    # All three checks use the transaction that supplies the dump snapshot.
                    for partial, command in (
                        (_INVENTORY_PARTIAL, ("verify_stored_files", "--format", "manifest")),
                        (_RECORDS_PARTIAL, ("verify_backup_records",)),
                        (_TRIGGERS_PARTIAL, ("verify_history_triggers",)),
                    ):
                        with _create_file(partial, "w", directory) as output:
                            created.append(partial)
                            call_command(*command, stdout=output, stderr=self.stderr)
                            output.flush()
                            os.fsync(output.fileno())
                    if jobs > 1:
                        os.mkdir(_DUMP_PARTIAL, 0o700, dir_fd=directory)
                        created.append(_DUMP_PARTIAL)
                        _dump_database(snapshot, jobs=jobs, directory=directory)
                    else:
                        with _create_file(_DUMP_PARTIAL, "w+b", directory) as dump:
                            created.append(_DUMP_PARTIAL)
                            _dump_database(snapshot, dump)
                            os.fsync(dump.fileno())

                # Hard links keep an existing destination intact. The manifest appears last.
                files = [
                    (_RECORDS_PARTIAL, inventories.RECORDS),
                    (_TRIGGERS_PARTIAL, inventories.TRIGGERS),
                    (_INVENTORY_PARTIAL, inventories.FILES),
                ]
                if jobs > 1:
                    # Reserve the destination exclusively before renaming the staged archive.
                    os.mkdir(_DUMP, 0o700, dir_fd=directory)
                    created.append(_DUMP)
                    os.rename(_DIRECTORY_ARCHIVE, _DUMP, src_dir_fd=directory, dst_dir_fd=directory)
                    os.rmdir(_DUMP_PARTIAL, dir_fd=directory)
                    created.remove(_DUMP_PARTIAL)
                else:
                    files.insert(0, (_DUMP_PARTIAL, _DUMP))
                for partial, final in files:
                    os.link(partial, final, src_dir_fd=directory, dst_dir_fd=directory)
                    created.append(final)
                    os.unlink(partial, dir_fd=directory)
                    created.remove(partial)
                os.fsync(directory)
            except BaseException:
                for filename in reversed(created):
                    with suppress(OSError):
                        if jobs > 1 and filename in {_DUMP, _DUMP_PARTIAL}:
                            shutil.rmtree(filename, dir_fd=directory)
                        else:
                            os.unlink(filename, dir_fd=directory)
                raise
