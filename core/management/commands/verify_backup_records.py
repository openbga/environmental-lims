import json
import re
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from django.core.management.base import BaseCommand, CommandError
from django.db import Error as DatabaseError
from django.db import connection
from psycopg import Error as PsycopgError

from core.management.commands._stored_file_manifest import _unique_keys
from core.management.commands._verification_snapshot import add_snapshot_argument, imported_snapshot

# One statement gives every aggregate the same snapshot even in autocommit mode.
_SUMMARY_SQL = """
    SELECT 'restricted', 0, NULL WHERE row_security_active('core_auditevent')
    UNION ALL SELECT 'audit', count(*), max(id::text COLLATE "C") FROM core_auditevent
    UNION ALL SELECT 'custody', count(*), max(id::text COLLATE "C") FROM receipt_custodyevent
    UNION ALL SELECT 'result_revisions', count(*), max(id)::text FROM analytical_resultrevision
    UNION ALL SELECT 'report_versions', count(*), max(id)::text FROM reporting_reportversion
    UNION ALL SELECT 'report_files', count(*), NULL FROM reporting_reportfile
    UNION ALL SELECT 'issued_invoices', count(*), max(id)::text FROM commercial_issuedinvoice
    UNION ALL SELECT 'kits', count(*), max(id)::text FROM receipt_kit
    UNION ALL SELECT 'kit_lines', count(*), max(id)::text FROM receipt_kitline
    UNION ALL SELECT 'kit_bottles', count(*), max(id)::text FROM receipt_kitbottle
    UNION ALL SELECT 'equipment_events', count(*), max(id)::text FROM laboratory_equipmentevent
    UNION ALL SELECT 'batch_equipment_checks', count(*), max(id)::text
        FROM analytical_batchequipmentcheck
    UNION ALL SELECT 'calibration_acceptances', count(*), max(id)::text
        FROM laboratory_calibrationacceptance
    UNION ALL SELECT 'failure_reviews', count(*), max(id)::text FROM laboratory_failurereview
    UNION ALL SELECT 'failure_review_items', count(*), max(id)::text
        FROM laboratory_failurereviewitem
    UNION ALL SELECT 'failure_review_decisions', count(*), max(id)::text
        FROM laboratory_failurereviewdecision
    UNION ALL SELECT 'failure_review_closures', count(*), max(id)::text
        FROM laboratory_failurereviewclosure
    UNION ALL SELECT 'kit_custody_links', count(*), max(id)::text FROM commercial_submissionkit
    UNION ALL SELECT 'kit_custody_bottles', count(*), max(id)::text
      FROM commercial_submissionbottle
    UNION ALL SELECT 'field_label_sheets', count(*), max(id)::text FROM commercial_fieldlabelsheet
    UNION ALL SELECT 'field_label_claims', count(*), max(id)::text FROM commercial_fieldlabelclaim
    UNION ALL SELECT 'storage_temperature_readings', count(*), max(id)::text
        FROM laboratory_storagetemperaturereading
"""
_UUID_GROUPS = {"audit", "custody"}
# Known generations of the version 1 summary, oldest first. A saved summary holds exactly the
# groups of one generation; anything else, including a current summary missing a group, is
# incomplete. Groups of later generations are "not recorded" by an earlier version's summary.
# Adding a generation is one entry: the previous groups plus the new ones (and their SQL above).
_GENERATIONS = (
    ("audit", "custody", "result_revisions", "report_versions", "report_files", "issued_invoices"),
)
_GENERATIONS += (_GENERATIONS[-1] + ("kits", "kit_lines", "kit_bottles"),)
_GENERATIONS += (_GENERATIONS[-1] + ("equipment_events", "batch_equipment_checks"),)
_GENERATIONS += (
    _GENERATIONS[-1]
    + (
        "calibration_acceptances",
        "failure_reviews",
        "failure_review_items",
        "failure_review_decisions",
        "failure_review_closures",
    ),
)
# The custody records started from kits: which kit each draft came from and the kit bottles
# assigned to its samples.
_GENERATIONS += (_GENERATIONS[-1] + ("kit_custody_links", "kit_custody_bottles"),)
_GENERATIONS += (_GENERATIONS[-1] + ("field_label_sheets", "field_label_claims"),)
_GENERATIONS += (_GENERATIONS[-1] + ("storage_temperature_readings",),)
_GROUPS = set(_GENERATIONS[-1])
_NUMBER_WORDS = {
    6: "six",
    9: "nine",
    11: "eleven",
    16: "sixteen",
    18: "eighteen",
    20: "twenty",
    21: "twenty-one",
}
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_MAX_BIGINT = 2**63 - 1


def _valid_max_id(group, count, value):
    if count == 0 or group == "report_files":
        return value is None
    if not isinstance(value, str):
        return False
    if group in _UUID_GROUPS:
        return _UUID.fullmatch(value) is not None
    if not re.fullmatch(r"0|-?[1-9][0-9]{0,18}", value):
        return False
    return -(2**63) <= int(value) <= _MAX_BIGINT


def _load_counts(path):
    # Catch a dump selected by mistake before loading it.
    limit = 64 * 1024
    try:
        with Path(path).open("rb") as source:
            raw = source.read(limit + 1)
        if len(raw) > limit:
            raise CommandError("The saved record summary exceeds 64 KiB.")
        summary = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
    except OSError:
        raise CommandError("Could not read the saved record summary.") from None
    except ValueError, RecursionError:
        raise CommandError(
            "The saved record summary must be UTF-8 JSON with unique keys."
        ) from None

    if (
        not isinstance(summary, dict)
        or set(summary) != {"version", "records"}
        or type(summary["version"]) is not int
        or summary["version"] != 1
        or not isinstance(summary["records"], dict)
        or summary["records"].keys() not in [set(groups) for groups in _GENERATIONS]
    ):
        raise CommandError(
            "Expected a version 1 record summary with every record group of one known "
            "generation of this summary."
        )
    for group, fields in summary["records"].items():
        if (
            not isinstance(fields, dict)
            or set(fields) != {"count", "max_id"}
            or type(fields["count"]) is not int
            or not 0 <= fields["count"] <= _MAX_BIGINT
            or not _valid_max_id(group, fields["count"], fields["max_id"])
        ):
            raise CommandError(f"Invalid count or maximum identifier for {group}.")
    return summary["records"]


class Command(BaseCommand):
    help = "Summarize recovery record counts and maximum identifiers, or compare a saved summary."
    requires_system_checks = []

    def add_arguments(self, parser):
        add_snapshot_argument(parser)
        parser.add_argument("--compare", metavar="PATH", help="Compare a saved version 1 summary.")

    def handle(self, *args, **options):
        path = options["compare"]
        expected = _load_counts(path) if path is not None else None
        if connection.vendor != "postgresql":
            raise CommandError("The recovery record summary requires PostgreSQL.")
        try:
            with imported_snapshot(options["snapshot"]), connection.cursor() as cursor:
                cursor.execute(_SUMMARY_SQL)
                records = {group: {"count": n, "max_id": key} for group, n, key in cursor}
        except DatabaseError, ImproperlyConfigured, PsycopgError:
            raise CommandError("Could not read the recovery records from PostgreSQL.") from None

        if "restricted" in records:
            raise CommandError("Verify all labs using the database owner, not the web login.")
        if expected is None:
            return json.dumps({"version": 1, "records": records}, sort_keys=True, indent=2)
        differences = [
            group for group in records if group in expected and expected[group] != records[group]
        ]
        if differences:
            raise CommandError(
                "Recovery record summary differs for " + ", ".join(differences) + "."
            )
        not_recorded = [group for group in records if group not in expected]
        words = _NUMBER_WORDS.get(len(expected), str(len(expected)))
        if not_recorded:
            return (
                f"All {words} recovery record groups match the saved summary. Not recorded in "
                "it (an earlier version saved it): " + ", ".join(not_recorded) + "."
            )
        return f"All {words} recovery record groups match the saved summary."
