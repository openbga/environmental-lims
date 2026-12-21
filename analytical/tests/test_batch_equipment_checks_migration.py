"""Reversing the use-check migrations never discards evidence or an acted-on setting, and a
refused reversal leaves everything in place."""

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from analytical import services as svc
from analytical.models import Batch, BatchEquipmentCheck
from laboratory import equipment as equipment_service
from laboratory.models import Equipment, EquipmentSetting

from .conftest import accept

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _back_to_the_latest_schema():
    """Reversing to 0015 first reverses the later analytical migrations, which a refused 0017
    reversal does not reapply. Leave the schema as the next test expects it."""
    yield
    MigrationExecutor(connection).migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())


ANALYTICAL_ONLY = [("analytical", "0015_import_source_files")]
LABORATORY_ONLY = [("laboratory", "0001_laboratory_records")]
TRIGGERS = ("equipment_event_immutable", "batch_equipment_check_immutable")


def _asset(analyst):
    asset = Equipment.objects.create(
        asset_id="ICP-1", name="Synthetic ICP", location="Instrument room", created_by=analyst
    )
    accept(
        equipment_service.record_equipment_event(
            actor=analyst,
            equipment_id=asset.pk,
            kind="calibration",
            performed_on=timezone.localdate(),
            performed_by=analyst,
            outcome="acceptable",
        )
    )
    return asset


def _turn_on(admin_user):
    equipment_service.set_use_checks(
        actor=admin_user, use_checks=True, expected_revision=1, reason="Start checking."
    )


def _trigger_count(name):
    with connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM pg_trigger WHERE tgname = %s", [name])
        return cursor.fetchone()[0]


def _latest():
    return MigrationExecutor(connection).loader.graph.leaf_nodes()


@pytest.mark.parametrize(
    "target", [LABORATORY_ONLY, ANALYTICAL_ONLY], ids=["laboratory", "analytical"]
)
@pytest.mark.parametrize("with_evidence", [True, False], ids=["evidence", "setting-acted-on"])
def test_a_refused_reversal_leaves_everything_in_place(
    config, analyst, admin_user, target, with_evidence
):
    _turn_on(admin_user)
    asset = _asset(analyst)
    if with_evidence:
        svc.create_batch(actor=analyst, method=config["method"], matrix="water", equipment=asset)
    with pytest.raises(RuntimeError, match="Reversing (analytical|laboratory)"):
        MigrationExecutor(connection).migrate(target)

    # the evidence table, both triggers and the setting are all still there ...
    assert "analytical_batchequipmentcheck" in connection.introspection.table_names()
    assert BatchEquipmentCheck.objects.count() == (1 if with_evidence else 0)
    assert [_trigger_count(name) for name in TRIGGERS] == [1, 1]
    # Read just the columns retained at this point in the reversal.
    assert EquipmentSetting.objects.values_list("use_checks", "revision").get() == (True, 2)
    # ... and, once the later migrations reversed before the refusal (such as laboratory.0004)
    # are reapplied, the next checked choice works
    MigrationExecutor(connection).migrate(_latest())
    batch = svc.create_batch(
        actor=analyst, method=config["method"], matrix="water", equipment=asset
    )
    assert batch.equipment_checks.count() == 1


@pytest.mark.parametrize(
    "target", [LABORATORY_ONLY, ANALYTICAL_ONLY], ids=["laboratory", "analytical"]
)
def test_reversal_with_no_evidence_and_an_untouched_setting_works_and_reapplies(target):
    latest = _latest()
    try:
        MigrationExecutor(connection).migrate(target)
        assert "analytical_batchequipmentcheck" not in connection.introspection.table_names()
    finally:
        MigrationExecutor(connection).migrate(latest)
    assert "analytical_batchequipmentcheck" in connection.introspection.table_names()
    assert [_trigger_count(name) for name in TRIGGERS] == [1, 1]
    assert not Batch.objects.exists()
