from io import StringIO
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import Error as DjangoDatabaseError
from django.db import connection
from psycopg import Error as PsycopgError

from core.management.commands import _backup_inventories as inventories
from core.management.commands._verification_snapshot import verification_snapshot


class Command(BaseCommand):
    help = "Compare a restored database with all three inventories saved with its backup."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument(
            "--inventory-dir",
            required=True,
            metavar="PATH",
            help="Directory of source inventories.",
        )

    def handle(self, *args, **options):
        directory = Path(options["inventory_dir"])
        if connection.vendor != "postgresql":
            raise CommandError("Paired restore verification requires PostgreSQL.")

        checks = (
            (inventories.FILES, "verify_stored_files", "--compare-manifest"),
            (inventories.RECORDS, "verify_backup_records", "--compare"),
            (inventories.TRIGGERS, "verify_history_triggers", "--compare"),
        )
        # Report success only after every comparison and the transaction have finished.
        summary = StringIO()
        try:
            with verification_snapshot(None, require_fresh=True):
                for filename, command, option in checks:
                    try:
                        call_command(
                            command,
                            f"{option}={directory / filename}",
                            stdout=summary,
                            stderr=self.stderr,
                        )
                    except CommandError as exc:
                        raise CommandError(f"{filename}: {exc}") from None
        except DjangoDatabaseError, ImproperlyConfigured, PsycopgError:
            raise CommandError(
                "A PostgreSQL error interrupted paired restore verification."
            ) from None
        return summary.getvalue().rstrip()
