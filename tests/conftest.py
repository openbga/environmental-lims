from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256

import pytest
from django.contrib.auth.models import Group
from django.db import connection
from django.utils import timezone

from accounts.models import User
from catalog.models import Analyte, Method, TestDefinition
from commercial.models import CustodySheetFile, Submission, SubmissionSnapshot
from receipt.models import Client, Project


@pytest.fixture
def export_snapshot():
    @contextmanager
    def export():
        exporter = connection.copy()
        try:
            exporter.set_autocommit(False)
            with exporter.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                cursor.execute("SELECT pg_catalog.pg_export_snapshot()")
                (snapshot,) = cursor.fetchone()
            yield snapshot
        finally:
            exporter.close()

    return export


@pytest.fixture
def staff(db):
    def make(name, role):
        user = User.objects.create_user(name, f"{name}@example.invalid", "test-password-729!")
        group, _ = Group.objects.get_or_create(name=role)
        user.groups.add(group)
        return user

    return make


@pytest.fixture
def receipt_data(db):
    client = Client.objects.create(name="Example Client")
    project = Project.objects.create(client=client, name="Example Project")
    method = Method.objects.create(code="DEMO", version="1", title="Synthetic method")
    analyte = Analyte.objects.create(name="Example analyte")
    test = TestDefinition.objects.create(
        method=method, analyte=analyte, matrix="water", unit="mg/L"
    )
    now = timezone.now() - timedelta(minutes=1)
    return dict(
        project=project,
        coc_reference="COC-001",
        tests=[test],
        container_description="Bottle",
        container_condition="Intact",
        relinquished_by="Courier",
        client_sample_id="CLIENT-001",
        matrix="water",
        collection_type="grab",
        collected_at=now - timedelta(hours=1),
        collection_started_at=None,
        collector_name="Collector",
        collection_location="Synthetic outfall north bank",
        received_at=now,
        cooler_temperature=Decimal("4.125"),
        coolant="wet_ice",
        seal_condition="Intact",
        preservation_check="Checked",
        discrepancy="",
        disposition="proceed",
        disposition_note="",
        current_location="Receipt bench",
    )


@pytest.fixture
def custody_sheet(staff, receipt_data):
    actor = staff("restore-submitter", "admin")
    project = receipt_data["project"]
    submission = Submission.objects.create(
        client_id=project.client_id,
        project=project,
        coc_reference="Synthetic custody reference",
        created_by=actor,
    )
    snapshot_fields = {
        "submission": submission,
        "submitted_at": timezone.now(),
        "submitted_by": actor,
        "data": {},
    }
    # A restored submission can have both previously downloaded and uncached versions.
    SubmissionSnapshot.objects.create(number=1, **snapshot_fields)
    snapshot = SubmissionSnapshot.objects.create(number=2, **snapshot_fields)
    content = b"%PDF-1.7 synthetic custody sheet"
    return CustodySheetFile.objects.create(
        snapshot=snapshot, content=content, sha256=sha256(content).hexdigest()
    )
