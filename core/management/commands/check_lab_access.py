"""Read-only preflight for the runtime login before enabling several laboratories."""

from django.apps import apps
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from core.lab_access import ROLE_ERROR
from core.workspaces import isolation_ready, scoped_tables


class Command(BaseCommand):
    help = "Check laboratory policies and grants as the web login, including on a single lab."

    def handle(self, *args, **options):
        if not isolation_ready():
            raise CommandError(ROLE_ERROR)
        tables = [
            model._meta.db_table
            for model in apps.get_models(include_auto_created=True)
            if model._meta.can_migrate(connection)
        ]
        with connection.cursor() as cursor:
            cursor.execute("SELECT has_schema_privilege(current_schema(), 'CREATE')")
            if cursor.fetchone()[0]:
                raise CommandError("The web login must not have CREATE on the application schema.")
            cursor.execute(
                """SELECT t FROM unnest(%s::text[]) AS tables(t)
                   WHERE NOT EXISTS (
                       SELECT FROM pg_policy
                       WHERE polrelid = t::regclass AND polname = 'active_lab'
                             AND polcmd = '*' AND polqual IS NOT NULL AND polwithcheck IS NOT NULL
                   ) OR EXISTS (
                       SELECT FROM pg_policy WHERE polrelid = t::regclass
                       AND polname <> 'active_lab'
                       AND NOT (t = 'core_auditevent'
                                AND polname = 'shared_history' AND polcmd = 'r')
                   )""",
                [scoped_tables()],
            )
            if cursor.fetchone():
                raise CommandError(
                    "Unexpected laboratory policies. Check the installed migrations."
                )
            cursor.execute(
                """SELECT t FROM unnest(%s::text[]) AS tables(t)
                   JOIN pg_class c ON c.oid = t::regclass
                   WHERE pg_has_role(c.relowner, 'MEMBER')
                      OR has_table_privilege(c.oid, 'TRUNCATE')
                      OR EXISTS (
                        SELECT FROM unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE']) AS needs(p)
                        WHERE NOT has_table_privilege(c.oid, p)
                      )""",
                [tables],
            )
            if cursor.fetchone():
                raise CommandError("Check the web login’s table grants and owner memberships.")
            cursor.execute(
                """SELECT FROM pg_class
                   WHERE relnamespace = current_schema()::regnamespace
                     AND CASE WHEN relkind = 'S'
                              THEN NOT has_sequence_privilege(oid, 'USAGE') ELSE false END"""
            )
            if cursor.fetchone():
                raise CommandError("Grant the web login usage on application sequences.")
        self.stdout.write(self.style.SUCCESS("Laboratory policies and web login grants are ready."))
