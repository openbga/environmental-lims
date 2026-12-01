import re
from contextlib import contextmanager, nullcontext

from django.core.management.base import CommandError
from django.db import Error as DjangoDatabaseError
from django.db import connection, transaction
from psycopg import Error as PsycopgError
from psycopg import sql
from psycopg.pq import TransactionStatus


def add_snapshot_argument(parser):
    parser.add_argument(
        "--snapshot",
        metavar="ID",
        help="Use a PostgreSQL snapshot whose exporting transaction is still open.",
    )


def imported_snapshot(snapshot):
    """Keep the command's usual transaction when no external snapshot was requested."""
    return verification_snapshot(snapshot) if snapshot is not None else nullcontext()


@contextmanager
def verification_snapshot(snapshot, *, require_fresh=False):
    """Read at repeatable read, or reuse the caller's transaction when permitted."""
    # PostgreSQL 17 exports two hexadecimal fields and a decimal counter.
    if snapshot is not None and (
        not isinstance(snapshot, str)
        or not re.fullmatch(r"[0-9A-F]{8}-[0-9A-F]{8}-[1-9][0-9]{0,9}", snapshot)
    ):
        raise CommandError("--snapshot requires a PostgreSQL snapshot ID.")

    try:
        autocommit = connection.get_autocommit()
    except DjangoDatabaseError:
        raise CommandError("Could not connect to PostgreSQL for snapshot verification.") from None
    if not autocommit or connection.connection.info.transaction_status != TransactionStatus.IDLE:
        if require_fresh or snapshot is not None:
            raise CommandError("Snapshot verification requires a fresh PostgreSQL transaction.")
        yield
        return

    with transaction.atomic(durable=True):
        with connection.connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            if snapshot is not None:
                # SET needs a literal. Use the driver cursor to keep it out of Django's query logs.
                try:
                    cursor.execute(
                        sql.SQL("SET TRANSACTION SNAPSHOT {}").format(sql.Literal(snapshot))
                    )
                except PsycopgError:
                    raise CommandError(
                        "Could not import the PostgreSQL snapshot. Use the same database "
                        "and keep the exporting transaction open during import."
                    ) from None
        yield
