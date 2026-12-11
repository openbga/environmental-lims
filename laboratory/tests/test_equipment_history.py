"""Equipment calibration and maintenance history cannot be changed in PostgreSQL, and the setting
that turns on the batch use check is the admin's alone."""

from datetime import timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, connection, transaction
from django.urls import reverse

from core.models import AuditEvent
from laboratory import equipment as service
from laboratory.models import EquipmentEvent, EquipmentSetting

from .conftest import today

TABLE = EquipmentEvent._meta.db_table
REFUSED = "Historical records cannot be updated or deleted"


def record(people, asset, **extra):
    values = {
        "actor": people["analyst"],
        "equipment_id": asset.pk,
        "kind": "calibration",
        "performed_on": today(),
        "performed_by": people["analyst"],
        "outcome": "acceptable",
    }
    return service.record_equipment_event(**(values | extra))


def sql(statement, *params):
    with connection.cursor() as cursor:
        cursor.execute(statement, params)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "statement",
    [
        f"UPDATE {TABLE} SET outcome = 'not_acceptable' WHERE id = %s",
        f"UPDATE {TABLE} SET next_due_on = NULL WHERE id = %s",
        f"UPDATE {TABLE} SET description = 'Rewritten' WHERE id = %s",
        f"UPDATE {TABLE} SET evidence_name = '' WHERE id = %s",
        f"DELETE FROM {TABLE} WHERE id = %s",
    ],
)
def test_postgresql_refuses_to_change_or_delete_an_equipment_event(people, asset, statement):
    event = record(
        people,
        asset,
        next_due_on=today() + timedelta(days=30),
        description="Original note",
        evidence=SimpleUploadedFile("cert.txt", b"Synthetic certificate"),
    )
    with pytest.raises(DatabaseError, match=REFUSED), transaction.atomic():
        sql(statement, event.pk)
    stored = EquipmentEvent.objects.with_evidence().get(pk=event.pk)
    assert (stored.outcome, stored.description) == ("acceptable", "Original note")
    assert stored.next_due_on == today() + timedelta(days=30)
    assert bytes(stored.evidence_data) == b"Synthetic certificate"


@pytest.mark.django_db
def test_a_maintenance_event_is_protected_too(people, asset):
    event = record(people, asset, kind="maintenance", outcome="completed")
    with pytest.raises(DatabaseError, match=REFUSED), transaction.atomic():
        sql(f"DELETE FROM {TABLE} WHERE id = %s", event.pk)


@pytest.mark.django_db
def test_a_correction_is_a_new_event_that_names_the_one_it_corrects(people, asset):
    wrong = record(people, asset, next_due_on=today() + timedelta(days=400))
    fixed = record(
        people,
        asset,
        actor=people["reviewer"],
        corrects_id=wrong.pk,
        correction_reason="Wrong due date.",
        next_due_on=today() + timedelta(days=90),
    )
    assert fixed.corrects_id == wrong.pk and fixed.pk != wrong.pk
    assert EquipmentEvent.objects.get(pk=wrong.pk).next_due_on == today() + timedelta(days=400)
    # an equipment record itself stays editable through its audited services
    service.set_status(
        actor=people["admin"],
        equipment_id=asset.pk,
        expected_revision=asset.revision,
        status="out_of_service",
        reason="Awaiting a repair.",
    )


@pytest.mark.django_db(transaction=True)
def test_the_protection_applies_to_a_database_that_already_holds_events(people, asset):
    """Apply the migration to a populated database: rows, their audit events and certificates
    stay as they were, the old schema still allows the write and the new one refuses it."""
    from django.db.migrations.executor import MigrationExecutor

    event = record(people, asset, evidence=SimpleUploadedFile("cert.txt", b"Synthetic certificate"))
    audit_before = list(
        AuditEvent.objects.filter(action="equipment.calibration_recorded").values_list(
            "pk", flat=True
        )
    )
    previous = [
        ("laboratory", "0001_laboratory_records"),
        ("analytical", "0015_import_source_files"),
    ]
    latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
    try:
        MigrationExecutor(connection).migrate(previous)
        sql(f"UPDATE {TABLE} SET reference = 'Old schema' WHERE id = %s", event.pk)
        sql(f"UPDATE {TABLE} SET reference = '' WHERE id = %s", event.pk)
    finally:
        MigrationExecutor(connection).migrate(latest)
    with pytest.raises(DatabaseError, match=REFUSED), transaction.atomic():
        sql(f"UPDATE {TABLE} SET reference = 'New schema' WHERE id = %s", event.pk)
    stored = EquipmentEvent.objects.with_evidence().get(pk=event.pk)
    assert stored.reference == "" and bytes(stored.evidence_data) == b"Synthetic certificate"
    assert (
        list(
            AuditEvent.objects.filter(action="equipment.calibration_recorded").values_list(
                "pk", flat=True
            )
        )
        == audit_before
    )


# ------------------------------------------------------------------ the setting page


@pytest.mark.django_db
def test_only_an_admin_opens_or_changes_the_setting(client, people):
    url = reverse("laboratory:equipment-use-checks")
    for name in ("analyst", "reviewer", "custodian", "pm", "norole"):
        client.force_login(people[name])
        assert client.get(url).status_code in (302, 403), name
        assert client.post(
            url, {"use_checks": "on", "reason": "x", "expected_revision": 1}
        ).status_code in (302, 403)
    client.force_login(people["client"])
    assert client.get(url).status_code in (302, 403, 404)
    assert not EquipmentSetting.current().use_checks


@pytest.mark.django_db
def test_an_admin_turns_the_setting_on_and_off_with_a_reason(client, people):
    url = reverse("laboratory:equipment-use-checks")
    client.force_login(people["admin"])
    page = client.get(url).content.decode()
    assert "Use checks are off now" in page and 'name="use_checks"' in page
    untokened = client.post(url, {"use_checks": "on", "reason": "No token."})
    assert untokened.status_code == 422
    assert not EquipmentSetting.current().use_checks
    refused = client.post(url, {"use_checks": "on", "reason": "", "expected_revision": 1})
    assert refused.status_code == 422 and "Give the reason" in refused.content.decode()
    assert not EquipmentSetting.objects.filter(use_checks=True).exists()
    done = client.post(
        url, {"use_checks": "on", "reason": "Policy QM-7.", "expected_revision": 1}, follow=True
    )
    assert "Equipment use checks are on" in done.content.decode()
    assert EquipmentSetting.current().use_checks is True
    stale = client.post(url, {"reason": "Stale.", "expected_revision": 1})
    assert stale.status_code == 422 and "changed since you opened" in stale.content.decode()
    listing = client.get(reverse("laboratory:equipment-list")).content.decode()
    assert "Use checks on" in listing
    client.post(url, {"reason": "Pause.", "expected_revision": 2})
    assert EquipmentSetting.current().use_checks is False
    actions = AuditEvent.objects.filter(action="equipment.use_checks_changed").order_by(
        "occurred_at"
    )
    assert [(e.actor_id, e.after["use_checks"], e.reason) for e in actions] == [
        (people["admin"].pk, True, "Policy QM-7."),
        (people["admin"].pk, False, "Pause."),
    ]


@pytest.mark.django_db
def test_every_staff_role_reads_the_list_but_only_an_admin_sees_the_button(client, people):
    for name, sees in (("admin", True), ("analyst", False), ("reviewer", False)):
        client.force_login(people[name])
        page = client.get(reverse("laboratory:equipment-list")).content.decode()
        assert (reverse("laboratory:equipment-use-checks") in page) is sees, name
