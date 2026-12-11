"""Reversing commercial 0018 never drops the link between a custody record and its kit."""

import time
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.db import connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor

from commercial import submissions
from commercial.models import SubmissionBottle, SubmissionKit

from .kit_helpers import start

BEFORE = [("commercial", "0017_submission_snapshot_immutable")]
GUARD = "commercial.migrations.0018_custody_record_from_kit"


def roundtrip(targets):
    latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
    try:
        MigrationExecutor(connection).migrate(targets)
    finally:
        MigrationExecutor(connection).migrate(latest)


@pytest.mark.django_db(transaction=True)
def test_an_empty_database_reverses_and_reapplies_the_migration():
    roundtrip(BEFORE)
    assert not SubmissionKit.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_reversal_refuses_while_a_record_has_a_kit_and_drops_nothing(lab, kits):
    submission = start(lab, kits["a"])
    with pytest.raises(RuntimeError, match="Keep the kit link schema"):
        roundtrip(BEFORE)
    assert SubmissionKit.objects.get().submission == submission
    assert SubmissionBottle.objects.count() == 3
    # The refused reversal left the kit's codes as the draft's planned codes.
    from commercial.labels import planned_labels

    assert {label.code for label in planned_labels(submission)} == {
        b.code for b in kits["a"].bottles.all()
    }
    # Once the draft is discarded the link is gone and the schema may be reversed.
    submissions.discard_draft(actor=lab["a"]["user"], submission_id=submission.pk)
    roundtrip(BEFORE)


@pytest.mark.django_db(transaction=True)
def test_reversing_the_kits_migration_first_is_refused_through_the_dependency(lab, kits):
    start(lab, kits["a"])
    with pytest.raises(RuntimeError, match="Keep the kit link schema"):
        roundtrip([("receipt", "0014_order_report_package")])
    assert SubmissionKit.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_the_guard_can_be_called_directly(lab, kits):
    guard = import_module(GUARD).refuse_reversal_with_kit_records
    editor = SimpleNamespace(connection=connection)
    with transaction.atomic():
        guard(apps, editor)
        start(lab, kits["a"])
        with pytest.raises(RuntimeError, match="Keep the kit link schema"):
            guard(apps, editor)


def guard_while_a_start_is_paused(lab, kits, seconds, monkeypatch):
    """Run the guard on another connection while a real start holds its locks and is paused
    before it writes the draft. Returns what the guard raised."""
    guard = import_module(GUARD).refuse_reversal_with_kit_records
    real, seen = submissions.create_submission, {}
    executor = ThreadPoolExecutor(max_workers=1)

    def run_guard():
        try:
            with transaction.atomic():
                guard(apps, SimpleNamespace(connection=connections["default"]))
        except RuntimeError as exc:
            return str(exc)
        finally:
            connections.close_all()
        return None

    def pause(**kwargs):
        seen["future"] = executor.submit(run_guard)
        time.sleep(seconds)
        return real(**kwargs)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(submissions, "create_submission", pause)
            submission = start(lab, kits["a"])
        outcome = seen["future"].result(timeout=60)
    finally:
        executor.shutdown(wait=True)
    return submission, outcome


@pytest.mark.django_db(transaction=True)
def test_the_guard_waits_for_a_start_in_flight_without_deadlocking(lab, kits, monkeypatch):
    """The guard locks the kit table first, as a start takes the kit first, so it queues behind
    the start, then finds the link and refuses."""
    submission, outcome = guard_while_a_start_is_paused(lab, kits, 1.5, monkeypatch)
    assert submission.pk and outcome and "Keep the kit link schema" in outcome


@pytest.mark.django_db(transaction=True)
def test_the_guard_fails_fast_with_a_clear_message_when_a_start_holds_the_tables(
    lab, kits, monkeypatch
):
    submission, outcome = guard_while_a_start_is_paused(lab, kits, 6.5, monkeypatch)
    assert (
        submission.pk and outcome and "Stop the application before reversing a migration" in outcome
    )


@pytest.mark.django_db(transaction=True)
def test_reversal_refuses_when_only_an_assigned_bottle_exists_without_a_link(lab, kits):
    """K2-3: PostgreSQL allows an assigned bottle whose submission has no link row. The guard
    checks both data tables, and its message says to stop the application."""
    from commercial.models import SubmissionBottle

    submission = submissions.create_submission(
        actor=lab["a"]["user"], token=None, project=lab["a"]["project"], coc_reference="No link"
    )
    sample = submission.samples.create(
        client_sample_id="S", matrix="water", collector_name="", collection_location=""
    )
    bottle = kits["a"].bottles.first()
    SubmissionBottle.objects.create(sample=sample, kit_bottle=bottle, position=1)
    assert not SubmissionKit.objects.exists()
    with pytest.raises(RuntimeError, match="Keep the kit link schema") as caught:
        roundtrip(BEFORE)
    assert "stop the application" in str(caught.value)
    assert SubmissionBottle.objects.count() == 1  # nothing was dropped
