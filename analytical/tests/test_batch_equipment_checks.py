"""Use checks when equipment is chosen for a batch: refusals, evidence, audit, roles and pages."""

from datetime import timedelta

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, connection, transaction
from django.urls import reverse
from django.utils import timezone

from analytical import services as svc
from analytical.models import Batch, BatchEquipmentCheck
from core.models import AuditEvent
from laboratory import equipment as equipment_service
from laboratory.models import Equipment, EquipmentSetting

from .conftest import accept

pytestmark = pytest.mark.django_db


def today():
    return timezone.localdate()


def asset(actor, asset_id="ICP-1", status="in_service"):
    return Equipment.objects.create(
        asset_id=asset_id,
        name="Synthetic ICP",
        location="Instrument room",
        status=status,
        created_by=actor,
    )


def calibrate(actor, equipment, *, on=None, due=None, outcome="acceptable", accepted=True, **extra):
    event = equipment_service.record_equipment_event(
        actor=actor,
        equipment_id=equipment.pk,
        kind="calibration",
        performed_on=on or today(),
        performed_by=actor,
        outcome=outcome,
        next_due_on=due,
        **extra,
    )
    if accepted and outcome == "acceptable":
        accept(event)
    return event


@pytest.fixture
def checks_on(admin_user):
    equipment_service.set_use_checks(
        actor=admin_user, use_checks=True, expected_revision=1, reason="Start checking."
    )


def choose(analyst, config, equipment):
    return svc.create_batch(
        actor=analyst, method=config["method"], matrix="water", equipment=equipment
    )


# ------------------------------------------------------------------ the setting


def test_the_setting_is_off_until_an_admin_turns_it_on(admin_user, analyst, reviewer):
    assert EquipmentSetting.current().use_checks is False
    assert EquipmentSetting.current().revision == 1
    for actor in (analyst, reviewer):
        with pytest.raises(PermissionDenied):
            equipment_service.set_use_checks(
                actor=actor, use_checks=True, expected_revision=1, reason="x"
            )
    with pytest.raises(ValidationError, match="reason"):
        equipment_service.set_use_checks(
            actor=admin_user, use_checks=True, expected_revision=1, reason=" "
        )
    setting, changed = equipment_service.set_use_checks(
        actor=admin_user, use_checks=True, expected_revision=1, reason="Quality manual 4.2."
    )
    assert changed and setting.use_checks and setting.revision == 2
    event = AuditEvent.objects.get(action="equipment.use_checks_changed")
    assert event.actor == admin_user and event.reason == "Quality manual 4.2."
    assert event.before == {"use_checks": False, "revision": 1}
    assert event.after == {"use_checks": True, "revision": 2}
    # repeating the same state records nothing; a stale form is refused
    _, changed = equipment_service.set_use_checks(
        actor=admin_user, use_checks=True, expected_revision=2
    )
    assert not changed
    with pytest.raises(ValidationError, match="changed since you opened"):
        equipment_service.set_use_checks(
            actor=admin_user, use_checks=False, expected_revision=1, reason="Stale."
        )
    # the revision is required on the server: a call without it changes nothing
    with pytest.raises(ValidationError, match="changed since you opened"):
        equipment_service.set_use_checks(
            actor=admin_user, use_checks=False, expected_revision=None, reason="No token."
        )
    assert EquipmentSetting.current().use_checks is True
    assert AuditEvent.objects.filter(action="equipment.use_checks_changed").count() == 1


# ------------------------------------------------------------------ the setting is off


def test_with_the_setting_off_nothing_changes_and_no_evidence_is_kept(config, analyst):
    broken = asset(analyst, status="out_of_service")  # no calibration at all
    batch = choose(analyst, config, broken)
    assert batch.equipment == broken
    other = asset(analyst, "ICP-2")
    svc.set_batch_equipment(actor=analyst, batch_id=batch.pk, equipment=other)
    assert not BatchEquipmentCheck.objects.exists()
    event = AuditEvent.objects.get(action="batch.equipment_set")
    assert event.after == {"equipment": "ICP-2", "equipment_id": other.pk}
    with pytest.raises(ValidationError, match="retired"):
        choose(analyst, config, asset(analyst, "OLD-1", status="retired"))


# ------------------------------------------------------------------ every refusal reason


@pytest.mark.parametrize(
    ("status", "calibration", "message"),
    [
        ("out_of_service", {}, "ICP-1 is out of service."),
        ("retired", None, "ICP-1 is retired."),
        ("in_service", None, "ICP-1 has no calibration recorded."),
        (
            "in_service",
            {"outcome": "not_acceptable"},
            "The latest calibration of ICP-1, performed on",
        ),
        ("in_service", {"due": -1}, "was due on"),
    ],
)
def test_each_refusal_says_which_rule_applies(
    config, analyst, checks_on, status, calibration, message
):
    equipment = asset(analyst, status=status)
    if calibration is not None:
        spec = dict(calibration)
        if "due" in spec:
            spec["on"] = today() - timedelta(days=60)
            spec["due"] = today() + timedelta(days=spec["due"])
        calibrate(analyst, equipment, **spec)
    with pytest.raises(ValidationError) as refused:
        choose(analyst, config, equipment)
    assert message in " ".join(refused.value.message_dict["equipment"])
    assert not Batch.objects.exists()  # the batch was not created either
    assert not BatchEquipmentCheck.objects.exists()
    assert not AuditEvent.objects.filter(action="batch.created").exists()


def test_a_refusal_for_an_existing_batch_changes_nothing(config, analyst, checks_on):
    batch = choose(analyst, config, None)
    uncalibrated = asset(analyst)
    with pytest.raises(ValidationError, match="no calibration recorded"):
        svc.set_batch_equipment(actor=analyst, batch_id=batch.pk, equipment=uncalibrated)
    batch.refresh_from_db()
    assert batch.equipment_id is None
    assert not BatchEquipmentCheck.objects.exists()
    assert not AuditEvent.objects.filter(action="batch.equipment_set").exists()


def test_every_applicable_reason_is_listed(config, analyst, checks_on):
    equipment = asset(analyst, status="out_of_service")
    with pytest.raises(ValidationError) as refused:
        choose(analyst, config, equipment)
    text = " ".join(refused.value.message_dict["equipment"])
    assert "out of service" in text and "no calibration recorded" in text


def test_the_latest_calibration_decides_and_a_correction_replaces_the_one_it_corrects(
    config, analyst, reviewer, checks_on
):
    equipment = asset(analyst)
    calibrate(analyst, equipment, on=today() - timedelta(days=30), due=today() + timedelta(days=30))
    failed = calibrate(analyst, equipment, on=today() - timedelta(days=1), outcome="not_acceptable")
    with pytest.raises(ValidationError, match="was not acceptable"):
        choose(analyst, config, equipment)
    # the failure is corrected to an acceptable calibration: the correction now counts
    fixed = equipment_service.record_equipment_event(
        actor=reviewer,
        equipment_id=equipment.pk,
        kind="calibration",
        performed_on=today() - timedelta(days=1),
        performed_by=reviewer,
        outcome="acceptable",
        next_due_on=today() + timedelta(days=20),
        corrects_id=failed.pk,
        correction_reason="Entered the wrong outcome.",
    )
    accept(fixed)
    # The failure took the equipment out of service; this test is about which calibration counts,
    # so put it back directly (returning to service is covered with the failure review).
    Equipment.objects.filter(pk=equipment.pk).update(status="in_service")
    batch = choose(analyst, config, equipment)
    assert batch.equipment_checks.get().calibration_id == fixed.pk


def test_due_today_passes_and_the_day_after_is_past_due(config, analyst, checks_on):
    equipment = asset(analyst)
    calibrate(analyst, equipment, on=today() - timedelta(days=30), due=today())
    assert choose(analyst, config, equipment).equipment_checks.count() == 1
    other = asset(analyst, "ICP-2")
    calibrate(analyst, other, on=today() - timedelta(days=30), due=today() - timedelta(days=1))
    with pytest.raises(ValidationError, match="past due"):
        choose(analyst, config, other)


# ------------------------------------------------------------------ evidence


def test_a_passing_choice_keeps_the_evidence_as_it_stood(config, analyst, admin_user, checks_on):
    equipment = asset(analyst)
    old = calibrate(
        analyst, equipment, on=today() - timedelta(days=90), due=today() - timedelta(days=60)
    )
    latest = calibrate(
        analyst, equipment, on=today() - timedelta(days=5), due=today() + timedelta(days=25)
    )
    before = timezone.now()
    batch = choose(analyst, config, equipment)
    check = BatchEquipmentCheck.objects.get()
    assert check.batch == batch and check.equipment == equipment
    assert (check.asset_id, check.equipment_name, check.equipment_status) == (
        "ICP-1",
        "Synthetic ICP",
        "in_service",
    )
    assert check.calibration_id == latest.pk != old.pk
    assert check.calibration_performed_on == latest.performed_on
    assert check.calibration_outcome == "acceptable"
    assert check.calibration_due_on == today() + timedelta(days=25)
    assert check.checked_by == analyst and before <= check.checked_at <= timezone.now()
    assert check.setting_on is True and check.setting_revision == 2
    created = AuditEvent.objects.get(action="batch.created", object_id=str(batch.pk))
    assert created.after["equipment_check"] == check.pk
    # the copy does not move when the equipment is renamed and later fails
    Equipment.objects.filter(pk=equipment.pk).update(name="Renamed", status="out_of_service")
    check.refresh_from_db()
    assert (check.equipment_name, check.equipment_status) == ("Synthetic ICP", "in_service")


def test_a_calibration_without_a_due_date_passes_with_the_missing_date_kept(
    config, analyst, checks_on
):
    equipment = asset(analyst)
    calibrate(analyst, equipment, due=None)
    batch = choose(analyst, config, equipment)
    check = batch.equipment_checks.get()
    assert check.calibration_due_on is None and check.calibration_id


def test_changing_equipment_adds_evidence_and_audits_it_together(config, analyst, checks_on):
    first, second = asset(analyst), asset(analyst, "ICP-2")
    calibrate(analyst, first)
    calibrate(analyst, second, due=today() + timedelta(days=10))
    batch = choose(analyst, config, first)
    svc.set_batch_equipment(actor=analyst, batch_id=batch.pk, equipment=second)
    svc.set_batch_equipment(actor=analyst, batch_id=batch.pk, equipment=second)  # no change
    svc.set_batch_equipment(actor=analyst, batch_id=batch.pk, equipment=None)  # no check needed
    rows = list(batch.equipment_checks.order_by("pk"))
    assert [row.asset_id for row in rows] == ["ICP-1", "ICP-2"]
    changed = AuditEvent.objects.filter(action="batch.equipment_set").order_by("occurred_at")
    assert [e.after.get("equipment_check") for e in changed] == [rows[1].pk, None]


def test_an_audit_failure_rolls_back_the_choice_and_its_evidence(
    config, analyst, checks_on, monkeypatch
):
    equipment = asset(analyst)
    calibrate(analyst, equipment)
    batch = choose(analyst, config, None)

    def broken(**kwargs):
        raise RuntimeError("audit store unavailable")

    monkeypatch.setattr(svc, "record_event", broken)
    with pytest.raises(RuntimeError):
        svc.set_batch_equipment(actor=analyst, batch_id=batch.pk, equipment=equipment)
    batch.refresh_from_db()
    assert batch.equipment_id is None and not BatchEquipmentCheck.objects.exists()


def test_only_analysts_choose_equipment(config, analyst, reviewer, checks_on):
    equipment = asset(analyst)
    calibrate(analyst, equipment)
    batch = choose(analyst, config, None)
    with pytest.raises(PermissionDenied):
        svc.set_batch_equipment(actor=reviewer, batch_id=batch.pk, equipment=equipment)
    assert not BatchEquipmentCheck.objects.exists()


# ------------------------------------------------------------------ append-only evidence


def test_postgresql_refuses_to_change_or_delete_use_evidence(config, analyst, checks_on):
    equipment = asset(analyst)
    calibrate(analyst, equipment)
    choose(analyst, config, equipment)
    check = BatchEquipmentCheck.objects.get()
    table = BatchEquipmentCheck._meta.db_table
    for statement in (
        f"UPDATE {table} SET asset_id = 'X' WHERE id = %s",
        f"UPDATE {table} SET calibration_due_on = NULL WHERE id = %s",
        f"DELETE FROM {table} WHERE id = %s",
    ):
        with (
            pytest.raises(DatabaseError, match="Historical records cannot be updated or deleted"),
            transaction.atomic(),
            connection.cursor() as cursor,
        ):
            cursor.execute(statement, [check.pk])
    check.refresh_from_db()
    assert check.asset_id == "ICP-1"


def test_the_evidence_cannot_record_a_failing_choice(config, analyst, checks_on):
    equipment = asset(analyst)
    event = calibrate(analyst, equipment, outcome="not_acceptable")
    batch = choose(analyst, config, None)
    for override in ({"calibration_outcome": "not_acceptable"}, {"equipment_status": "retired"}):
        values = {
            "batch": batch,
            "equipment": equipment,
            "asset_id": "ICP-1",
            "equipment_name": "n",
            "equipment_status": "in_service",
            "calibration": event,
            "calibration_performed_on": today(),
            "calibration_outcome": "acceptable",
            "setting_revision": 2,
            "checked_by": analyst,
            "checked_at": timezone.now(),
            **override,
        }
        with pytest.raises(DatabaseError), transaction.atomic():
            BatchEquipmentCheck.objects.create(**values)


# ------------------------------------------------------------------ pages


def test_batch_and_equipment_pages_show_the_evidence(config, client, analyst, reviewer, checks_on):
    equipment = asset(analyst)
    calibrate(analyst, equipment)
    batch = choose(analyst, config, equipment)
    client.force_login(reviewer)  # any staff role may read it
    page = client.get(reverse("analytical:batch-detail", args=[batch.pk])).content.decode()
    assert 'id="equipment-checks"' in page and "Equipment use checks" in page
    assert "No due date recorded" in page and "Performed" in page
    detail = client.get(
        reverse("laboratory:equipment-detail", args=[equipment.pk])
    ).content.decode()
    assert 'id="use-checks"' in detail and "Use in batches" in detail and batch.number in detail
    assert "No due date recorded" in detail


def test_pages_say_so_when_there_is_no_evidence_and_checks_are_off(config, client, analyst):
    equipment = asset(analyst)
    batch = choose(analyst, config, equipment)
    client.force_login(analyst)
    page = client.get(reverse("analytical:batch-detail", args=[batch.pk])).content.decode()
    assert "No equipment use checks recorded" in page and "has not turned on use checks" in page
    detail = client.get(
        reverse("laboratory:equipment-detail", args=[equipment.pk])
    ).content.decode()
    assert "No batch use checks recorded" in detail


def test_choosing_equipment_through_the_page_shows_the_refusal(config, client, analyst, checks_on):
    equipment = asset(analyst)
    batch = choose(analyst, config, None)
    client.force_login(analyst)
    response = client.post(
        reverse("analytical:batch-equipment", args=[batch.pk]),
        {"equipment": equipment.pk},
        follow=True,
    )
    assert "no calibration recorded" in response.content.decode()
    batch.refresh_from_db()
    assert batch.equipment_id is None
    calibrate(analyst, equipment)
    client.post(reverse("analytical:batch-equipment", args=[batch.pk]), {"equipment": equipment.pk})
    batch.refresh_from_db()
    assert batch.equipment_id == equipment.pk and batch.equipment_checks.count() == 1


def test_a_client_account_cannot_read_the_evidence(config, client, analyst, checks_on):
    from accounts.models import User
    from receipt.models import Client

    equipment = asset(analyst)
    calibrate(analyst, equipment)
    batch = choose(analyst, config, equipment)
    outsider = User.objects.create_user(
        "portal", "portal@example.invalid", "x", client=Client.objects.create(name="Example Co")
    )
    client.force_login(outsider)
    for url in (
        reverse("analytical:batch-detail", args=[batch.pk]),
        reverse("laboratory:equipment-detail", args=[equipment.pk]),
    ):
        assert client.get(url).status_code in (302, 403, 404)


def test_the_new_batch_form_shows_the_refusal_beside_the_equipment_field(
    config, client, analyst, checks_on
):
    equipment = asset(analyst)
    client.force_login(analyst)
    response = client.post(
        reverse("analytical:batch-create"),
        {"method": config["method"].pk, "matrix": "water", "equipment": equipment.pk},
    )
    assert response.status_code == 200
    assert "ICP-1 has no calibration recorded." in response.content.decode()
    assert not Batch.objects.exists()


def test_a_choice_naming_equipment_retired_since_the_page_loaded_is_refused_by_name(
    config, client, analyst, checks_on
):
    equipment = asset(analyst)
    calibrate(analyst, equipment)
    batch = choose(analyst, config, None)
    client.force_login(analyst)
    # the page was opened while the asset was active; it is retired before the form is sent
    Equipment.objects.filter(pk=equipment.pk).update(status="retired")
    response = client.post(
        reverse("analytical:batch-equipment", args=[batch.pk]),
        {"equipment": equipment.pk},
        follow=True,
    )
    page = response.content.decode()
    assert "ICP-1 is retired." in page and "Select a valid choice" not in page
    created = client.post(
        reverse("analytical:batch-create"),
        {"method": config["method"].pk, "matrix": "water", "equipment": equipment.pk},
    )
    assert "ICP-1 is retired." in created.content.decode()
    assert "Select a valid choice" not in created.content.decode()


@pytest.mark.parametrize("on_at_save", [True, False])
def test_the_banner_follows_the_committed_save_not_the_setting_afterwards(
    config, client, analyst, admin_user, monkeypatch, on_at_save
):
    equipment = asset(analyst)
    if on_at_save:
        calibrate(analyst, equipment)
        equipment_service.set_use_checks(
            actor=admin_user, use_checks=True, expected_revision=1, reason="Start."
        )
    batch = choose(analyst, config, None)
    real = svc.set_batch_equipment

    def save_then_toggle(**kwargs):
        saved = real(**kwargs)
        current = EquipmentSetting.current()
        equipment_service.set_use_checks(
            actor=admin_user,
            use_checks=not current.use_checks,
            expected_revision=current.revision,
            reason="Toggled between the commit and the response.",
        )
        return saved

    monkeypatch.setattr(svc, "set_batch_equipment", save_then_toggle)
    client.force_login(analyst)
    page = client.post(
        reverse("analytical:batch-equipment", args=[batch.pk]),
        {"equipment": equipment.pk},
        follow=True,
    ).content.decode()
    kept = BatchEquipmentCheck.objects.filter(batch=batch).count()
    assert kept == (1 if on_at_save else 0)
    assert ("passed the use check" in page) is on_at_save
    assert ("shown for information only" in page) is not on_at_save


def test_the_choice_follows_acceptance_and_the_evidence_names_it(config, analyst, checks_on):
    equipment = asset(analyst)
    event = calibrate(analyst, equipment, accepted=False)
    with pytest.raises(ValidationError, match="awaits acceptance"):
        choose(analyst, config, equipment)
    assert not BatchEquipmentCheck.objects.exists()
    acceptance = accept(event)
    batch = choose(analyst, config, equipment)
    check = batch.equipment_checks.get()
    assert check.calibration_id == event.pk and check.calibration_acceptance == acceptance
    assert acceptance.accepted_by.username == "acceptor1" and acceptance.basis == "independent"


def test_a_failure_stops_use_until_the_equipment_returns_to_service(config, analyst, checks_on):
    equipment = asset(analyst)
    calibrate(analyst, equipment, on=today() - timedelta(days=5))
    choose(analyst, config, equipment)  # fine while it passes
    calibrate(analyst, equipment, on=today() - timedelta(days=1), outcome="not_acceptable")
    equipment.refresh_from_db()
    assert equipment.status == "out_of_service"
    with pytest.raises(ValidationError) as refused:
        choose(analyst, config, equipment)
    text = " ".join(refused.value.message_dict["equipment"])
    assert "out of service" in text and "was not acceptable" in text
    # a newer passing calibration, accepted, does not end the failure on its own
    calibrate(analyst, equipment, on=today())
    with pytest.raises(ValidationError, match="out of service"):
        choose(analyst, config, equipment)
