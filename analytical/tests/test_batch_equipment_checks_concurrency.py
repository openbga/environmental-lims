"""The use check under real concurrency: a calibration recorded at the same moment cannot slip
through. Two threads, each with its own connection (helpers from the laboratory suite)."""

import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from analytical import services as svc
from analytical.models import Batch, BatchEquipmentCheck
from core.models import AuditEvent
from laboratory import equipment as equipment_service
from laboratory.models import Equipment, EquipmentEvent, EquipmentSetting
from laboratory.tests.test_concurrency import Hold, assert_waiting, race, run

from .conftest import accept

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def ready(config, analyst, admin_user):
    equipment_service.set_use_checks(
        actor=admin_user, use_checks=True, expected_revision=1, reason="Start checking."
    )
    asset = Equipment.objects.create(
        asset_id="ICP-1", name="Synthetic ICP", location="Instrument room", created_by=analyst
    )
    today = timezone.localdate()
    accept(
        equipment_service.record_equipment_event(
            actor=analyst,
            equipment_id=asset.pk,
            kind="calibration",
            performed_on=today - timedelta(days=10),
            performed_by=analyst,
            outcome="acceptable",
            next_due_on=today + timedelta(days=20),
        )
    )
    return asset


def fail_calibration(analyst, asset):
    return lambda: equipment_service.record_equipment_event(
        actor=analyst,
        equipment_id=asset.pk,
        kind="calibration",
        performed_on=timezone.localdate(),
        performed_by=analyst,
        outcome="not_acceptable",
    )


def choose(analyst, config, asset):
    return lambda: svc.create_batch(
        actor=analyst, method=config["method"], matrix="water", equipment=asset
    )


def test_a_failed_calibration_recorded_first_refuses_the_choice_that_waits(
    monkeypatch, config, analyst, ready
):
    first, second = race(
        Hold(monkeypatch, equipment_service),
        fail_calibration(analyst, ready),
        choose(analyst, config, ready),
    )
    assert isinstance(first, EquipmentEvent), first
    assert isinstance(second, ValidationError), second
    assert "was not acceptable" in " ".join(second.message_dict["equipment"])
    assert not Batch.objects.exists() and not BatchEquipmentCheck.objects.exists()


def test_a_choice_made_first_keeps_the_calibration_it_was_checked_against(
    monkeypatch, config, analyst, ready
):
    first, second = race(
        Hold(monkeypatch, svc),
        choose(analyst, config, ready),
        fail_calibration(analyst, ready),
    )
    assert isinstance(first, Batch), first
    assert isinstance(second, EquipmentEvent), second  # recorded after the batch used it
    evidence = BatchEquipmentCheck.objects.get()
    assert evidence.calibration_outcome == "acceptable"
    assert evidence.checked_at < second.recorded_at


def test_a_choice_in_flight_makes_the_setting_change_wait_for_it(
    monkeypatch, config, analyst, admin_user, ready
):
    """With checks on and a calibrated asset, a choice holds the setting row. Turning the
    checks off waits for it, so the choice is evidence made under the state it read."""
    first, second = race(
        Hold(monkeypatch, svc),
        choose(analyst, config, ready),
        lambda: equipment_service.set_use_checks(
            actor=admin_user, use_checks=False, expected_revision=2, reason="Pause."
        ),
    )
    assert isinstance(first, Batch), first
    assert isinstance(second, tuple) and second[1] is True, second
    assert BatchEquipmentCheck.objects.count() == 1


def test_a_choice_that_starts_after_the_setting_is_turned_on_is_checked(
    monkeypatch, config, analyst, admin_user, ready
):
    """The setting change is held open; a choice of unfit equipment waits for it and then
    reads the new state instead of the old one."""
    equipment_service.set_use_checks(
        actor=admin_user, use_checks=False, expected_revision=2, reason="Pause."
    )
    uncalibrated = Equipment.objects.create(
        asset_id="ICP-2", name="Synthetic ICP 2", location="Instrument room", created_by=analyst
    )
    first, second = race(
        Hold(monkeypatch, equipment_service),
        lambda: equipment_service.set_use_checks(
            actor=admin_user, use_checks=True, expected_revision=3, reason="Resume."
        ),
        choose(analyst, config, uncalibrated),
    )
    assert isinstance(first, tuple) and first[1] is True, first
    assert isinstance(second, ValidationError), second
    assert "no calibration recorded" in " ".join(second.message_dict["equipment"])
    assert not Batch.objects.exists()


# ------------------------------------------------------------------ no setting row


def test_the_setting_row_is_recreated_and_the_race_still_serializes_without_it(
    monkeypatch, config, analyst, admin_user, ready
):
    """After a demonstration reset the setting row is absent. A choice in flight still holds
    the anchor, so turning checks on waits for it instead of committing past it."""
    equipment_service.set_use_checks(
        actor=admin_user, use_checks=False, expected_revision=2, reason="Pause."
    )
    EquipmentSetting.objects.all().delete()  # what reset_demo leaves behind
    first, second = race(
        Hold(monkeypatch, svc),
        choose(analyst, config, ready),
        lambda: equipment_service.set_use_checks(
            actor=admin_user, use_checks=True, expected_revision=1, reason="Resume."
        ),
    )
    assert isinstance(first, Batch), first
    assert isinstance(second, tuple) and second[1] is True, second
    assert not BatchEquipmentCheck.objects.exists()  # it ran under the state it read: off
    setting = EquipmentSetting.objects.get()
    assert (setting.use_checks, setting.revision) == (True, 2)


# ------------------------------------------------------------------ the instant of the check


class Clock:
    """Stands in for `timezone` in the services: `now()` is set by the test."""

    def __init__(self, now):
        self.value = now

    def now(self):
        return self.value

    def __getattr__(self, name):
        from django.utils import timezone

        return getattr(timezone, name)


def test_a_lock_wait_across_local_midnight_uses_the_new_day(monkeypatch, config, analyst, ready):
    """The choice starts at 23:59:59 and waits for the equipment lock while a calibration due
    today is recorded; it gets the lock at 00:00:01. It is judged on the new day, not the day
    it started on."""
    zone = ZoneInfo("America/New_York")
    today = timezone.localdate()
    clock = Clock(datetime(today.year, today.month, today.day, 23, 59, 59, tzinfo=zone))
    monkeypatch.setattr(svc, "timezone", clock)
    hold = Hold(monkeypatch, equipment_service)
    outcomes, pids = {}, {}

    def record():
        with transaction.atomic():  # recorded and accepted together, under the equipment lock
            event = equipment_service.record_equipment_event(
                actor=analyst,
                equipment_id=ready.pk,
                kind="calibration",
                performed_on=today,
                performed_by=analyst,
                outcome="acceptable",
                next_due_on=today,
            )
            accept(event)
        return event

    threads = [run("first", record, outcomes, pids)]
    assert hold.reached.wait(15), outcomes.get("first")
    threads.append(run("second", choose(analyst, config, ready), outcomes, pids))
    try:
        assert_waiting(pids, "second")
        clock.value = datetime(
            today.year, today.month, today.day, 0, 0, 1, tzinfo=zone
        ) + timedelta(days=1)
    finally:
        hold.release.set()
        for thread in threads:
            thread.join(30)
    assert isinstance(outcomes["first"], EquipmentEvent), outcomes["first"]
    assert isinstance(outcomes["second"], ValidationError), outcomes["second"]
    assert "past due" in " ".join(outcomes["second"].message_dict["equipment"])
    assert not Batch.objects.exists()


# ------------------------------------------------------------------ batch creation and edits


class HoldAfterBatchLock:
    """Hold the thread named "first" after `lock_batch` has locked the method and the batch."""

    def __init__(self, monkeypatch):
        self.reached, self.release = threading.Event(), threading.Event()
        real = svc.lock_batch

        def held(*args, **kwargs):
            locked = real(*args, **kwargs)
            if threading.current_thread().name == "first" and not self.reached.is_set():
                self.reached.set()
                assert self.release.wait(15)
            return locked

        monkeypatch.setattr(svc, "lock_batch", held)


def test_creating_a_batch_while_another_is_edited_with_the_same_method_and_equipment_completes(
    monkeypatch, config, analyst, ready
):
    existing = svc.create_batch(actor=analyst, method=config["method"], matrix="water")
    first, second = race(
        HoldAfterBatchLock(monkeypatch),
        lambda: svc.set_batch_equipment(actor=analyst, batch_id=existing.pk, equipment=ready),
        choose(analyst, config, ready),
    )
    assert isinstance(first, Batch), first  # not a deadlock error
    assert isinstance(second, Batch), second
    assert BatchEquipmentCheck.objects.count() == 2


# ------------------------------------------------------------------ one equipment instance


def rename(admin_user, asset):
    return lambda: equipment_service.save_equipment(
        actor=admin_user,
        equipment_id=asset.pk,
        expected_revision=asset.revision,
        reason="Relabelled.",
        asset_id="ICP-1-RENAMED",
        name=asset.name,
        equipment_type=asset.equipment_type,
        manufacturer=asset.manufacturer,
        model=asset.model,
        serial_number=asset.serial_number,
        location=asset.location,
        status=asset.status,
        notes=asset.notes,
    )


def assert_one_asset(batch, action):
    """The batch, its evidence and the audit event all name the asset as it was under the lock."""
    check = BatchEquipmentCheck.objects.get(batch=batch)
    audit = AuditEvent.objects.get(action=action, object_id=str(batch.pk))
    assert batch.equipment.asset_id == check.asset_id == audit.after["equipment"]
    assert check.asset_id == "ICP-1-RENAMED"
    assert audit.after["equipment_check"] == check.pk


def test_a_rename_during_the_lock_wait_is_seen_by_batch_creation_everywhere(
    monkeypatch, config, analyst, admin_user, ready
):
    stale = Equipment.objects.get(pk=ready.pk)  # the form's object, read before the rename
    first, second = race(
        Hold(monkeypatch, equipment_service),
        rename(admin_user, ready),
        choose(analyst, config, stale),
    )
    assert isinstance(first, Equipment), first
    assert isinstance(second, Batch), second
    assert_one_asset(second, "batch.created")


def test_a_rename_during_the_lock_wait_is_seen_by_an_equipment_edit_everywhere(
    monkeypatch, config, analyst, admin_user, ready
):
    existing = svc.create_batch(actor=analyst, method=config["method"], matrix="water")
    stale = Equipment.objects.get(pk=ready.pk)
    first, second = race(
        Hold(monkeypatch, equipment_service),
        rename(admin_user, ready),
        lambda: svc.set_batch_equipment(actor=analyst, batch_id=existing.pk, equipment=stale),
    )
    assert isinstance(first, Equipment), first
    assert isinstance(second, Batch), second
    assert_one_asset(
        Batch.objects.select_related("equipment").get(pk=existing.pk), "batch.equipment_set"
    )
