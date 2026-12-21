"""Reversing laboratory.0004 or receipt.0017 never discards a recorded thermometer correction, and
a receipt naming a register thermometer holds that thermometer against a calibration change
(#231). Real migrations and real second connections."""

import threading
from decimal import Decimal

import pytest
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor

from laboratory import calibration
from laboratory.models import EquipmentEvent
from laboratory.tests.test_concurrency import assert_waiting, run
from laboratory.tests.thermometers import acceptor, thermometer
from receipt.models import Sample
from receipt.temperature import _locked_thermometer
from tests.test_thermometer_correction import receive

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE_RECEIPT = [("receipt", "0016_receipt_photo")]
BEFORE_LABORATORY = [("laboratory", "0003_calibration_acceptance_and_failure_review")]
# An older reversal: reaches back past both migrations (and past analytical.0017).
OLDER = [("laboratory", "0002_equipment_use_checks")]


@pytest.fixture(autouse=True)
def _back_to_the_latest_schema():
    yield
    MigrationExecutor(connection).migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())


def _columns(table):
    with connection.cursor() as cursor:
        return {c.name for c in connection.introspection.get_table_description(cursor, table)}


def _corrected_receipt(staff, receipt_data):
    sample = receive(staff, receipt_data, "7.8", thermometer(correction="0.4"))
    assert sample.corrected_temperature == Decimal("8.2")
    return sample


def _assert_kept(sample):
    assert "corrected_temperature" in _columns("receipt_sample")
    assert "temperature_correction" in _columns("laboratory_equipmentevent")
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT temperature_correction, corrected_temperature, temperature_calibration_id "
            "FROM receipt_sample WHERE id = %s",
            [sample.pk],
        )
        correction, corrected, calibration_id = cursor.fetchone()
        cursor.execute(
            "SELECT temperature_correction FROM laboratory_equipmentevent WHERE id = %s",
            [calibration_id],
        )
        (on_calibration,) = cursor.fetchone()
    assert (correction, corrected, on_calibration) == (
        Decimal("0.4"),
        Decimal("8.2"),
        Decimal("0.4"),
    )


@pytest.mark.parametrize("target", [BEFORE_RECEIPT, BEFORE_LABORATORY, OLDER])
def test_reversal_is_refused_once_a_receipt_applied_a_correction(staff, receipt_data, target):
    sample = _corrected_receipt(staff, receipt_data)
    with pytest.raises(RuntimeError, match="Reversing receipt.0017 would discard"):
        MigrationExecutor(connection).migrate(target)
    _assert_kept(sample)


def test_reversal_is_refused_once_a_calibration_carries_a_correction(db):
    thermometer(correction="0.4")  # no receipt uses it, so receipt.0017 reverses
    with pytest.raises(RuntimeError, match="Reversing laboratory.0004 would discard"):
        MigrationExecutor(connection).migrate(BEFORE_LABORATORY)
    assert "temperature_correction" in _columns("laboratory_equipmentevent")
    # Later columns, including the lab assignment, have already been removed.
    correction = EquipmentEvent.objects.values_list("temperature_correction", flat=True).get()
    assert correction == Decimal("0.4")


def test_a_receipt_naming_a_thermometer_without_a_correction_also_refuses(staff, receipt_data):
    sample = receive(staff, receipt_data, "7.8", thermometer(correction=None))
    assert sample.temperature_equipment_id and sample.temperature_calibration_id is None
    with pytest.raises(RuntimeError, match="Reversing receipt.0017 would discard"):
        MigrationExecutor(connection).migrate(BEFORE_RECEIPT)
    stored = Sample.objects.values_list("temperature_equipment_id", flat=True).get()
    assert stored == sample.temperature_equipment_id


def test_receipt_reversal_reports_a_busy_table_and_leaves_the_schema_intact(db):
    # Arrange contention at the receipt guard, after later table locks are released.
    MigrationExecutor(connection).migrate([("receipt", "0017_receipt_thermometer_correction")])
    writer = connection.copy()
    try:
        writer.set_autocommit(False)
        with writer.cursor() as cursor:
            cursor.execute("LOCK TABLE receipt_sample IN ROW EXCLUSIVE MODE")
        with pytest.raises(RuntimeError, match=r"receipt\.0017 could not lock the samples"):
            MigrationExecutor(connection).migrate(BEFORE_RECEIPT)
    finally:
        writer.close()
    assert "corrected_temperature" in _columns("receipt_sample")


def test_reversal_with_no_correction_works_and_reapplies(staff, receipt_data):
    receive(staff, receipt_data, "7.8", temperature_instrument="Bench IR gun 3")
    latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
    try:
        MigrationExecutor(connection).migrate(BEFORE_LABORATORY)
        assert "corrected_temperature" not in _columns("receipt_sample")
        assert "temperature_correction" not in _columns("laboratory_equipmentevent")
    finally:
        MigrationExecutor(connection).migrate(latest)
    assert "corrected_temperature" in _columns("receipt_sample")
    assert "temperature_correction" in _columns("laboratory_equipmentevent")


def test_accepting_a_calibration_waits_for_a_receipt_reading_the_thermometer(db):
    asset = thermometer(correction="0.4", accept=False)
    pending = EquipmentEvent.objects.get(equipment=asset)
    reached, release = threading.Event(), threading.Event()

    def receipt():
        with transaction.atomic():
            _locked_thermometer(asset.pk)  # as `apply_thermometer` does at receipt
            reached.set()
            assert release.wait(15)
        return "committed"

    def accept():
        return calibration.accept_calibration(
            actor=acceptor(), equipment_id=asset.pk, event_id=pending.pk
        )

    outcomes, pids = {}, {}
    first = run("first", receipt, outcomes, pids)
    assert reached.wait(15), outcomes.get("first")
    second = run("second", accept, outcomes, pids)
    try:
        assert_waiting(pids, "second")
    finally:
        release.set()
        first.join(30)
        second.join(30)
    assert outcomes["first"] == "committed"
    assert not isinstance(outcomes["second"], Exception), outcomes["second"]
    assert calibration.thermometer_correction(asset) == pending
