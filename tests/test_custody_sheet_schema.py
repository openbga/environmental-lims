from importlib import import_module
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.db import DatabaseError, connection, transaction

from commercial.models import CustodySheetFile


@pytest.mark.django_db
def test_stored_sheet_survives_edits_deletion_and_schema_rollback(custody_sheet):
    files = CustodySheetFile.objects.filter(pk=custody_sheet.pk)
    with pytest.raises(DatabaseError, match="Historical records"), transaction.atomic():
        files.update(content=b"changed")
    with pytest.raises(DatabaseError, match="Historical records"), transaction.atomic():
        files.delete()

    migration = import_module("commercial.migrations.0015_custody_sheet_file")
    with pytest.raises(RuntimeError, match="Keep the custody sheet schema"):
        migration.preserve_custody_sheets(apps, SimpleNamespace(connection=connection))
