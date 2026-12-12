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


@pytest.fixture
def figures_match_lists():
    """Prove a dashboard page: every figure, and every part of a figure, equals the count of the
    list it opens for the same signed-in user, and a table of the nearest items is the first rows
    of its list in the linked order. Call it with the logged-in client and the page's response.

    The page must be whole: every section its registration declares (and Assigned to you) is
    present, none failed, and each queue section shows at least one figure, so a section that
    dropped out cannot pass on the figures that survived. `expected` is required: the set of
    figure labels this page must show for this account, so an omitted figure fails here and no
    default silently accepts whatever is present. `allow_errors` is for the one test that breaks
    a section on purpose.
    """

    def check(client, response, expected, *, allow_errors=False):
        sections = response.context["sections"]
        page = response.context["dashboard"]
        declared = {section.key for section in page.sections}
        if page.assigned:
            declared.add("assigned")
        assert {section["key"] for section in sections} == declared, "a section is missing"
        if not allow_errors:
            failed = [section["key"] for section in sections if section["error"]]
            assert not failed, f"sections that could not be calculated: {failed}"
            empty = [
                s["key"]
                for s in sections
                if s["tier"] != "recent"
                and not s["queues"]
                and not (s["table"] and s["table"]["kind"] == "performance" and s["table"]["rows"])
            ]
            assert not empty, f"sections without a figure: {empty}"
        figures = response.context["figures"]
        assert figures, "the page has no figures"
        assert expected, "name the figures this page must show"
        missing = set(expected) - {figure["label"] for figure in figures}
        assert not missing, f"figures missing from the page: {sorted(missing)}"
        for figure in figures:
            listing = client.get(figure["url"])
            assert listing.status_code == 200, figure["url"]
            # The laboratory profile lists certificates without paging: its list is `certificates`.
            counted = (
                listing.context["page_obj"].paginator.count
                if "page_obj" in listing.context
                else len(listing.context["certificates"])
            )
            assert counted == figure["count"], (
                figure["label"],
                figure["url"],
            )
        for section in sections:
            table = section["table"]
            if table and table["kind"] == "performance":
                # A comparison table: each number is the count of the list it opens.
                for row in table["rows"]:
                    for period in ("current", "previous"):
                        cell = row[period]
                        for number, url in (
                            ("numerator", "numerator_url"),
                            ("denominator", "denominator_url"),
                        ):
                            if url in cell:
                                listing = client.get(cell[url])
                                assert listing.status_code == 200, cell[url]
                                assert (
                                    listing.context["page_obj"].paginator.count == cell[number]
                                ), (
                                    row["title"],
                                    cell[url],
                                )
            elif table and table["rows"] and "list_params" in table["rows"][0]:
                # A row that stands for several records (an order of samples) opens its own list,
                # whose count is the number the row shows.
                for row in table["rows"]:
                    listing = client.get(row["url"])
                    assert listing.context["page_obj"].paginator.count == row["count"], row["url"]
            elif table:
                listing = client.get(table["url"])
                first = [item.pk for item in listing.context["page_obj"]][: len(table["rows"])]
                assert first == [row["pk"] for row in table["rows"]], table["url"]
        return figures

    return check
