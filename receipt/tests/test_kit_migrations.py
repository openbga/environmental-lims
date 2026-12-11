"""K1: reversing the catalog and kit migrations never drops populated records."""

from decimal import Decimal
from importlib import import_module
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from accounts.models import User
from catalog.models import Analyte, BottleType, BottleTypeTest, Method, TestDefinition
from catalog.services import save_bottle_type
from receipt.kit_models import Kit, KitTemplate
from receipt.kits import pack_kit, save_kit_template
from receipt.models import Client, Project

BEFORE_KITS = [
    ("receipt", "0014_order_report_package"),
    ("catalog", "0002_analyte_group_method_reference_method_technique"),
]
BEFORE_BOTTLES = [("catalog", "0002_analyte_group_method_reference_method_technique")]


def _catalog_rows():
    admin = User.objects.create_user("mig-admin", "mig@example.invalid", "x" * 14)
    from django.contrib.auth.models import Group

    admin.groups.add(Group.objects.get_or_create(name="admin")[0])
    admin.groups.add(Group.objects.get_or_create(name="project_manager")[0])
    test = TestDefinition.objects.create(
        method=Method.objects.create(code="MIG", version="1", title="t"),
        analyte=Analyte.objects.create(name="Migration analyte"),
        matrix="water",
        unit="mg/L",
    )
    bottle, _ = save_bottle_type(
        actor=admin,
        instance=BottleType(
            code="MIG-1",
            name="b",
            container_type="c",
            preservative="None",
            nominal_volume=Decimal("1"),
            volume_unit="L",
        ),
        tests=[test],
    )
    return admin, test, bottle


def _executor_roundtrip(targets):
    latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
    try:
        MigrationExecutor(connection).migrate(targets)
    finally:
        MigrationExecutor(connection).migrate(latest)


@pytest.mark.django_db(transaction=True)
def test_an_empty_database_still_reverses_and_reapplies_both_migrations():
    _executor_roundtrip(BEFORE_KITS)
    assert not Kit.objects.exists() and not BottleType.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_reversal_refuses_once_a_kit_template_or_kit_exists_and_drops_nothing():
    admin, test, bottle = _catalog_rows()
    project = Project.objects.create(client=Client.objects.create(name="Mig"), name="P")
    template, _ = save_kit_template(
        actor=admin,
        project=project,
        name="T",
        lines=[{"bottle_type": bottle, "quantity": 1, "tests": [test]}],
    )
    with pytest.raises(RuntimeError, match="Keep the kit schema"):
        _executor_roundtrip(BEFORE_KITS)
    assert KitTemplate.objects.count() == 1 and BottleType.objects.count() == 1
    kit = pack_kit(actor=admin, template=template)
    with pytest.raises(RuntimeError, match="Keep the kit schema"):
        _executor_roundtrip(BEFORE_KITS)
    assert Kit.objects.get().pk == kit.pk and kit.bottles.count() == 1
    # The protections are still in place after the refused reversal.
    from django.db import DatabaseError, transaction

    with pytest.raises(DatabaseError, match="cannot be updated or deleted"):
        with transaction.atomic():
            Kit.objects.filter(pk=kit.pk).update(order_reference="x")


@pytest.mark.django_db(transaction=True)
def test_reversal_refuses_while_bottle_types_exist_even_without_kits():
    _catalog_rows()
    with pytest.raises(RuntimeError, match="Keep the bottle type schema"):
        _executor_roundtrip(BEFORE_BOTTLES)
    assert BottleType.objects.count() == 1 and BottleTypeTest.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_the_guards_can_be_called_directly():
    kits = import_module("receipt.migrations.0015_kits")
    bottles = import_module("catalog.migrations.0003_bottle_type")
    editor = SimpleNamespace(connection=connection)
    from django.db import transaction

    with transaction.atomic():
        kits.refuse_reversal_with_kits(apps, editor)
        bottles.refuse_reversal_with_bottle_types(apps, editor)
        _catalog_rows()
        with pytest.raises(RuntimeError):
            bottles.refuse_reversal_with_bottle_types(apps, editor)


def _guard_while_a_pack_is_paused(pause_seconds, monkeypatch):
    """Run receipt's reversal guard on another connection while a real pack is paused after it
    locked its template and before it writes the kit; returns what the guard raised."""
    import time
    from concurrent.futures import ThreadPoolExecutor

    from django.db import connections, transaction

    from receipt import kits

    admin, test, bottle = _catalog_rows()
    project = Project.objects.create(client=Client.objects.create(name="Mig"), name="P")
    template, _ = save_kit_template(
        actor=admin,
        project=project,
        name="T",
        lines=[{"bottle_type": bottle, "quantity": 1, "tests": [test]}],
    )
    guard = import_module("receipt.migrations.0015_kits").refuse_reversal_with_kits
    real, seen = kits._packing_problems, {}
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

    def pause(*args):
        seen["future"] = executor.submit(run_guard)
        time.sleep(pause_seconds)
        return real(*args)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(kits, "_packing_problems", pause)
            kit = pack_kit(actor=admin, template=template)
        outcome = seen["future"].result(timeout=60)
    finally:
        executor.shutdown(wait=True)
    return kit, outcome


@pytest.mark.django_db(transaction=True)
def test_the_reversal_guard_waits_for_a_pack_in_flight_without_deadlocking(monkeypatch):
    """K1: the guard locks the template before the kit, as packing does, so it queues behind the
    pack, then finds the kit and refuses."""
    kit, outcome = _guard_while_a_pack_is_paused(1.5, monkeypatch)
    assert kit.pk and outcome and "Keep the kit schema" in outcome


@pytest.mark.django_db(transaction=True)
def test_the_reversal_guard_fails_fast_with_a_clear_message_when_writers_hold_the_tables(
    monkeypatch,
):
    kit, outcome = _guard_while_a_pack_is_paused(6.5, monkeypatch)
    assert kit.pk and outcome and "Kits are being packed or templates edited" in outcome
