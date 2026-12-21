"""An authorized laboratory lasts for one transaction, never for a pooled connection."""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import cache

from django.apps import apps
from django.core.exceptions import PermissionDenied
from django.db import connection, models, transaction

# None outside the application, 0 for single-lab requests, otherwise the selected lab.
_active = ContextVar("active_lab", default=None)


def selected_lab_id():
    """An explicit assignment to carry across a transaction boundary, if needed."""
    return _active.get() or None


def current_lab_id():
    return _active.get() or 1


class LabRecord(models.Model):
    """Ownership is set at creation. Existing and pre-setup rows belong to lab 1."""

    workspace_id = models.PositiveSmallIntegerField(
        default=current_lab_id, db_default=1, editable=False, db_index=True
    )

    class Meta:
        abstract = True


@cache
def scoped_tables():
    tables = set()
    for model in apps.get_models():
        if issubclass(model, LabRecord):
            tables.add(model._meta.db_table)
            for field in model._meta.local_many_to_many:
                tables.add(field.remote_field.through._meta.db_table)
    return sorted(tables)


_RLS_ACTIVE = """
    SELECT current_setting('row_security') = 'on'
        AND bool_and(row_security_active(t::regclass))
    FROM unnest(%s::text[]) AS tables(t)
"""


def isolation_ready():
    """Owners and BYPASSRLS roles are suitable for backups, never multi-lab web traffic."""
    with connection.cursor() as cursor:
        cursor.execute(_RLS_ACTIVE, [scoped_tables()])
        return cursor.fetchone()[0]


def assignment_filter(user):
    """Apply the selected assignment to a role query without an extra round trip."""
    active = _active.get()
    if active is None:
        # Direct service calls in a multi-lab deployment must enter lab_scope too.
        return ~models.Exists(apps.get_model("core.Lab").objects.exclude(pk=1))
    if active:
        return models.Exists(user.labs.filter(pk=active))
    return models.Q()


def assigned(user):
    return (
        apps.get_model("accounts.User")
        .objects.filter(assignment_filter(user), pk=user.pk, is_active=True, client=None)
        .exists()
    )


def staff_choices(queryset):
    if lab_id := _active.get():
        return queryset.filter(labs=lab_id)
    return queryset


@contextmanager
def single_lab():
    token = _active.set(0)
    try:
        yield
    finally:
        _active.reset(token)


@contextmanager
def lab_scope(user, lab_id):
    """Clients share the directory. Their existing client ownership checks still apply."""
    if not user.is_active:
        raise PermissionDenied
    if user.client_id is None:
        # Concurrent requests can share a grant. Deleting it waits for authorized
        # work, including the final release check, to commit.
        table = connection.ops.quote_name(user.labs.through._meta.db_table)
        grant = f"SELECT FROM {table} WHERE user_id = %s AND lab_id = %s FOR KEY SHARE"
        params = [user.pk, lab_id]
    else:
        grant = "SELECT FROM core_lab WHERE id = %s"
        params = [lab_id]
    # One round trip for the grant, RLS check and SET LOCAL. Materialize the old
    # selection before setting a new one. A denied grant cannot set a scope.
    owns_transaction = connection.get_autocommit()
    with transaction.atomic():
        if (current := selected_lab_id()) and current != lab_id:
            _finish_lab_checks()
        with connection.cursor() as cursor:
            cursor.execute(
                f"""WITH permitted AS MATERIALIZED (
                    SELECT current_setting('lims.workspace', true) AS previous
                    WHERE ({_RLS_ACTIVE}) AND EXISTS ({grant})
                )
                SELECT previous, set_config('lims.workspace', %s, true) FROM permitted""",
                [scoped_tables(), *params, str(lab_id)],
            )
            selection = cursor.fetchone()
        if selection is None:
            raise PermissionDenied
        # SET LOCAL must stay in effect while PostgreSQL runs deferred triggers
        # at commit. Only a caller with a surrounding transaction needs a reset.
        with _selected(lab_id, selection[0], restore=not owns_transaction):
            yield


def _finish_lab_checks():
    """Run deferred row checks before a nested transaction changes laboratories."""
    # These three checks query lab-owned rows. Unrelated references must retain
    # their original timing, including corrections arriving before their parent.
    checks = (
        "kit_sealed_immutable, failure_review_sealed_immutable, "
        "calibration_acceptance_chain_immutable"
    )
    with connection.cursor() as cursor:
        cursor.execute(f"SET CONSTRAINTS {checks} IMMEDIATE")
        cursor.execute(f"SET CONSTRAINTS {checks} DEFERRED")


@contextmanager
def _database_lab(lab_id):
    """Internal transactions that already know the authorized origin of the work."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_setting('lims.workspace', true)")
        previous = cursor.fetchone()[0]
        if previous and previous != str(lab_id):
            _finish_lab_checks()
        cursor.execute("SELECT set_config('lims.workspace', %s, true)", [str(lab_id)])
    with _selected(lab_id, previous):
        yield


@contextmanager
def _selected(lab_id, previous, *, restore=True):
    token = _active.set(lab_id)
    try:
        yield
        # Rollback restores the setting automatically on errors. Restore it on
        # success too, for callers using a nested atomic block.
        if restore and not connection.needs_rollback and previous != str(lab_id):
            _finish_lab_checks()
            with connection.cursor() as cursor:
                cursor.execute("SELECT set_config('lims.workspace', %s, true)", [previous or ""])
    finally:
        _active.reset(token)
