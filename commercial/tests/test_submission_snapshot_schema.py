"""A submitted version is frozen in PostgreSQL: only the review decision is written afterwards."""

from uuid import uuid4

import pytest
from django.db import DatabaseError, connection, transaction
from django.db.migrations.executor import MigrationExecutor

from commercial import submissions
from commercial.models import SubmissionSnapshot

from .test_submissions import add_sample, draft, submit

PREVIOUS = [("commercial", "0016_dispatch_photo")]


def _sql(statement, *params):
    with connection.cursor() as cursor:
        cursor.execute(statement, params)
        return cursor.rowcount


def _submitted(lab):
    shipment = draft(lab)
    add_sample(lab, shipment)
    submit(lab, shipment)
    return shipment, shipment.snapshots.get()


@pytest.mark.django_db
def test_payload_and_identity_cannot_change_and_a_version_cannot_be_deleted(lab):
    shipment, snapshot = _submitted(lab)
    other = lab["pm"]
    for statement, params in (
        ("UPDATE commercial_submissionsnapshot SET data = '{}'::jsonb WHERE id = %s", ()),
        ("UPDATE commercial_submissionsnapshot SET number = 9 WHERE id = %s", ()),
        ("UPDATE commercial_submissionsnapshot SET submitted_at = now() WHERE id = %s", ()),
        (
            "UPDATE commercial_submissionsnapshot SET submitted_by_id = %s WHERE id = %s",
            (other.pk,),
        ),
        ("UPDATE commercial_submissionsnapshot SET id = %s WHERE id = %s", (str(uuid4()),)),
        ("DELETE FROM commercial_submissionsnapshot WHERE id = %s", ()),
    ):
        with pytest.raises(DatabaseError, match="(?i)submitted version"), transaction.atomic():
            _sql(statement, *params, snapshot.pk)
    with pytest.raises(DatabaseError, match="cannot be changed"), transaction.atomic():
        SubmissionSnapshot.objects.filter(pk=snapshot.pk).update(data={"tampered": True})
    with pytest.raises(DatabaseError, match="cannot be deleted"), transaction.atomic():
        SubmissionSnapshot.objects.filter(pk=snapshot.pk).delete()
    assert SubmissionSnapshot.objects.get(pk=snapshot.pk).data == snapshot.data


@pytest.mark.django_db
def test_review_decisions_and_an_unchanged_full_save_still_work(lab):
    shipment, snapshot = _submitted(lab)
    submissions.return_submission(
        actor=lab["pm"], submission_id=shipment.pk, snapshot_number=1, reason="Add a seal number."
    )
    returned = SubmissionSnapshot.objects.get(pk=snapshot.pk)
    assert returned.outcome == "returned" and returned.decision_note == "Add a seal number."
    # Django writes every column on save. An unchanged payload is not a change.
    returned.save()
    add_sample_again = add_sample(lab, shipment, client_sample_id="OF001-0002")
    assert add_sample_again.pk
    submit(lab, shipment)
    second = shipment.snapshots.get(number=2)
    submissions.accept_submission(actor=lab["pm"], submission_id=shipment.pk, snapshot_number=2)
    assert SubmissionSnapshot.objects.get(pk=second.pk).outcome == "accepted"
    assert SubmissionSnapshot.objects.get(pk=snapshot.pk).outcome == "returned"


@pytest.mark.django_db(transaction=True)
def test_protection_applies_to_a_database_that_already_holds_versions(lab):
    shipment, snapshot = _submitted(lab)
    latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
    try:
        # Real schema changes need committed fixtures, as in the disposal guard test.
        MigrationExecutor(connection).migrate(PREVIOUS)
        # Before the migration the payload could be rewritten.
        assert (
            _sql(
                "UPDATE commercial_submissionsnapshot SET data = data || '{\"old\": 1}'::jsonb "
                "WHERE id = %s",
                snapshot.pk,
            )
            == 1
        )
        _sql(
            "UPDATE commercial_submissionsnapshot SET data = data - 'old' WHERE id = %s",
            snapshot.pk,
        )
    finally:
        MigrationExecutor(connection).migrate(latest)
    with pytest.raises(DatabaseError, match="cannot be changed"), transaction.atomic():
        _sql(
            "UPDATE commercial_submissionsnapshot SET data = '{}'::jsonb WHERE id = %s", snapshot.pk
        )
    with pytest.raises(DatabaseError, match="cannot be deleted"), transaction.atomic():
        _sql("DELETE FROM commercial_submissionsnapshot WHERE id = %s", snapshot.pk)
    assert SubmissionSnapshot.objects.get(pk=snapshot.pk).data == snapshot.data
    # Reversal drops only the trigger and its function, so it stays allowed on populated data.
    try:
        MigrationExecutor(connection).migrate(PREVIOUS)
        assert SubmissionSnapshot.objects.filter(pk=snapshot.pk).exists()
    finally:
        MigrationExecutor(connection).migrate(latest)
    with pytest.raises(DatabaseError, match="cannot be changed"), transaction.atomic():
        _sql("UPDATE commercial_submissionsnapshot SET number = 9 WHERE id = %s", snapshot.pk)
