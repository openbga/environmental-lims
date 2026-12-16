"""Reversing analytical.0016 while a checked equipment choice is in flight: the choice always
commits, and the reversal waits and then refuses, or times out with an operator message. It
never deadlocks. The real reversal runs on its own connection next to the real choice."""

import importlib
import threading

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.utils import OperationalError

from analytical import services as svc
from analytical.models import Batch, BatchEquipmentCheck
from laboratory.tests.test_concurrency import assert_waiting, run

from .test_batch_equipment_checks_concurrency import choose, ready  # noqa: F401

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _back_to_the_latest_schema():
    """Reversing to 0015 first reverses the later analytical migrations, which a refused 0017
    reversal does not reapply. Leave the schema as the next test expects it."""
    yield
    MigrationExecutor(connection).migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())


ANALYTICAL_ONLY = [("analytical", "0015_import_source_files")]
MIGRATION = "analytical.migrations.0017_use_check_names_acceptance"


# Later migrations unrelated to use checks. A real reversal undoes them first; here they stay,
# so the choice racing the reversal still finds the columns the current models read and the race
# is between the choice and the guarded reversal alone.
UNRELATED = {
    ("receipt", "0017_receipt_thermometer_correction"),
    ("laboratory", "0004_thermometer_correction"),
    ("laboratory", "0005_storage_temperatures"),
}


def reverse():
    executor = MigrationExecutor(connection)
    plan = [
        (migration, backwards)
        for migration, backwards in executor.migration_plan(ANALYTICAL_ONLY)
        if (migration.app_label, migration.name) not in UNRELATED
    ]
    return executor.migrate(ANALYTICAL_ONLY, plan=plan)


def pause_choice_before_its_evidence_insert(monkeypatch):
    """The thread named "first" holds the setting lock and waits before writing its evidence."""
    reached, release = threading.Event(), threading.Event()
    real = svc._record_equipment_check

    def held(**kwargs):
        if threading.current_thread().name == "first" and not reached.is_set():
            reached.set()
            assert release.wait(30)
        return real(**kwargs)

    monkeypatch.setattr(svc, "_record_equipment_check", held)
    return reached, release


def assert_choice_committed_and_nothing_deadlocked(outcomes, name):
    choice = outcomes[name]
    assert isinstance(choice, Batch), choice
    assert BatchEquipmentCheck.objects.filter(batch=choice).count() == 1
    assert not isinstance(outcomes.get("reversal"), OperationalError)
    assert "deadlock" not in str(outcomes.get("reversal")).lower()
    assert "analytical_batchequipmentcheck" in connection.introspection.table_names()


def test_a_reversal_that_cannot_get_the_locks_times_out_with_an_operator_message(
    monkeypatch,
    config,
    analyst,
    ready,  # noqa: F811
):
    reached, release = pause_choice_before_its_evidence_insert(monkeypatch)
    outcomes, pids = {}, {}
    choice = run("first", choose(analyst, config, ready), outcomes, pids)
    assert reached.wait(15), outcomes.get("first")
    reversal = run("reversal", reverse, outcomes, pids)
    try:
        reversal.join(30)  # gives up at its 5 second lock timeout
    finally:
        release.set()
        choice.join(30)
    assert isinstance(outcomes["reversal"], RuntimeError), outcomes["reversal"]
    assert "Stop the application or wait for work in progress, then retry." in str(
        outcomes["reversal"]
    )
    assert_choice_committed_and_nothing_deadlocked(outcomes, "first")


def test_a_reversal_that_waits_then_refuses_because_evidence_now_exists(
    monkeypatch,
    config,
    analyst,
    ready,  # noqa: F811
):
    reached, release = pause_choice_before_its_evidence_insert(monkeypatch)
    outcomes, pids = {}, {}
    choice = run("first", choose(analyst, config, ready), outcomes, pids)
    assert reached.wait(15), outcomes.get("first")
    reversal = run("reversal", reverse, outcomes, pids)
    try:
        assert_waiting(pids, "reversal")
    finally:
        release.set()  # well inside the lock timeout
        choice.join(30)
        reversal.join(30)
    assert isinstance(outcomes["reversal"], RuntimeError), outcomes["reversal"]
    assert "would discard equipment use-check evidence" in str(outcomes["reversal"])
    assert_choice_committed_and_nothing_deadlocked(outcomes, "first")


def test_a_choice_arriving_during_the_reversal_waits_and_commits(
    monkeypatch,
    config,
    analyst,
    ready,  # noqa: F811
):
    """The reversal holds its locks and is then refused (the setting was acted on); the choice
    that arrived meanwhile waits for it and commits."""
    module = importlib.import_module(MIGRATION)
    locked, release = threading.Event(), threading.Event()
    real = module.lock_for_reversal

    def locked_then_held(schema_editor):
        real(schema_editor)
        locked.set()
        assert release.wait(30)

    monkeypatch.setattr(module, "lock_for_reversal", locked_then_held)
    outcomes, pids = {}, {}
    reversal = run("first", reverse, outcomes, pids)
    assert locked.wait(15), outcomes.get("first")
    choice = run("second", choose(analyst, config, ready), outcomes, pids)
    try:
        assert_waiting(pids, "second")
    finally:
        release.set()
        reversal.join(30)
        choice.join(30)
    assert isinstance(outcomes["first"], RuntimeError), outcomes["first"]
    assert "deadlock" not in str(outcomes["first"]).lower()
    assert isinstance(outcomes["second"], Batch), outcomes["second"]
    assert BatchEquipmentCheck.objects.filter(batch=outcomes["second"]).count() == 1
