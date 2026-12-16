from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import DatabaseError, transaction
from django.urls import reverse
from django.utils import timezone

from core.models import AuditEvent
from laboratory import calibration, equipment, storage_temperatures
from laboratory.models import Equipment, StorageTemperatureReading

from .conftest import today


def equipment_url(name, *args):
    return reverse(f"laboratory:{name}", args=args)


def make_unit(actor, minimum="0", maximum="6"):
    return equipment.save_equipment(
        actor=actor,
        asset_id="SYN-COLD-01",
        name="Synthetic sample cooler",
        location="Sample storage",
        storage_temperature_min=Decimal(minimum),
        storage_temperature_max=Decimal(maximum),
    )


def test_storage_reading_roles_range_and_original(client, people):
    client.force_login(people["reviewer"])
    new = equipment_url("equipment-create")
    fields = {
        "asset_id": "SYN-FREEZER",
        "name": "Synthetic freezer",
        "equipment_type": "Freezer",
        "location": "Sample storage",
        "storage_temperature_min": "-25",
        "storage_temperature_max": "-10",
    }
    assert client.post(new, {**fields, "storage_temperature_max": "-27"}).status_code == 422
    assert client.post(new, fields).status_code == 302
    unit = Equipment.objects.get(asset_id=fields["asset_id"])
    edit = equipment_url("equipment-edit", unit.pk)
    record = equipment_url("storage-reading-create", unit.pk)
    detail = equipment_url("equipment-detail", unit.pk)
    client.force_login(people["custodian"])
    assert client.post(edit, fields).status_code == 403
    observed_at = timezone.now() - timedelta(minutes=5)
    reading = {
        "observed_at": timezone.localtime(observed_at).isoformat(),
        "reading_text": "-12.500",
        "thermometer_name": "Synthetic dial",
    }
    future = timezone.now() + timedelta(hours=1)
    response = client.post(
        record, {**reading, "observed_at": future.isoformat(), "reading_text": "cold"}
    )
    assert response.status_code == 422
    assert set(response.context["form"].errors) == {"observed_at"}
    response = client.post(record, {**reading, "reading_text": "cold"})
    assert response.status_code == 422
    assert "reading_text" in response.context["form"].errors
    assert response.context["form"]["thermometer_name"].value() == "Synthetic dial"
    response = client.post(record, reading)
    assert response.status_code == 302
    saved = unit.storage_readings.get()
    assert saved.reading_text == "-12.500" and saved.observed_at == observed_at
    assert not saved.outside_range
    assert b"-12.500" in client.get(detail).content
    client.force_login(people["client"])
    assert client.get(detail).status_code == client.get(record).status_code == 403
    assert client.post(record, reading).status_code == 403
    assert client.get(reverse("lookup", args=["storage-thermometers"])).status_code == 403


def test_exact_zero_with_large_exponent_can_be_recorded(client, people):
    unit = make_unit(people["reviewer"])
    client.force_login(people["custodian"])
    response = client.post(
        equipment_url("storage-reading-create", unit.pk),
        {
            "observed_at": (timezone.now() - timedelta(minutes=1)).isoformat(),
            "reading_text": "0e-1000000",
            "thermometer_name": "Synthetic dial",
        },
    )
    assert response.status_code == 302
    saved = unit.storage_readings.get()
    assert saved.reading_text == "0e-1000000"
    assert saved.evaluated_temperature == Decimal("0.000")
    assert not saved.outside_range


def test_corrected_temperature_and_correction_history(client, people):
    unit = make_unit(people["reviewer"])
    thermometer = equipment.save_equipment(
        actor=people["reviewer"],
        asset_id="SYN-THERM",
        name="Synthetic thermometer",
        equipment_type="Thermometer",
        location="Cooler",
    )
    event = equipment.record_equipment_event(
        actor=people["analyst"],
        equipment_id=thermometer.pk,
        kind="calibration",
        performed_on=today(),
        performed_by=people["analyst"],
        outcome="acceptable",
        temperature_correction=Decimal("0.4"),
    )
    calibration.accept_calibration(
        actor=people["reviewer"], equipment_id=thermometer.pk, event_id=event.pk
    )
    client.force_login(people["analyst"])
    lookup = reverse("lookup", args=["storage-thermometers"])
    assert [row["value"] for row in client.get(lookup, {"q": "SYN"}).json()["results"]] == [
        str(thermometer.pk)
    ]
    observed_at = timezone.now() - timedelta(hours=1)
    direct = {"observed_at": observed_at, "actor": people["custodian"], "equipment_id": unit.pk}
    edge = storage_temperatures.record_reading(
        **direct, reading_text="6.0", thermometer_name="Synthetic dial"
    )
    assert not edge.outside_range
    payload = {
        "observed_at": (observed_at + timedelta(minutes=1)).isoformat(),
        "thermometer": thermometer.pk,
        "reading_text": "5.800",
    }
    assert client.post(equipment_url("storage-reading-create", unit.pk), payload).status_code == 302
    original = unit.storage_readings.first()
    assert original.calibration == event
    assert original.evaluated_temperature == Decimal("6.200")
    assert original.outside_range
    equipment.save_equipment(
        actor=people["reviewer"],
        equipment_id=unit.pk,
        expected_revision=unit.revision,
        asset_id=unit.asset_id,
        storage_temperature_max=Decimal("5.5"),
        reason="Updated test range",
    )
    replacement_calibration = equipment.record_equipment_event(
        actor=people["analyst"],
        equipment_id=thermometer.pk,
        kind="calibration",
        performed_on=today(),
        performed_by=people["analyst"],
        outcome="acceptable",
        temperature_correction=Decimal("0.6"),
    )
    calibration.accept_calibration(
        actor=people["reviewer"], equipment_id=thermometer.pk, event_id=replacement_calibration.pk
    )
    form = equipment_url("storage-reading-correct", unit.pk, original.pk)
    assert client.post(form, {**payload, "reading_text": "5.600"}).status_code == 422
    correction = {**payload, "reading_text": "5.600", "reason": "Transposed digits"}
    assert client.post(form, correction).status_code == 302
    assert client.post(form, correction).status_code == 422
    corrected = original.corrected_by
    assert corrected.calibration == original.calibration == event
    assert corrected.maximum == original.maximum == Decimal("6")
    assert corrected.evaluated_temperature == Decimal("6.000")
    assert not corrected.outside_range
    assert unit.storage_readings.count() == 3
    assert b"Transposed digits" in client.get(equipment_url("equipment-detail", unit.pk)).content
    audit = AuditEvent.objects.get(action="equipment.temperature_corrected")
    assert audit.actor == people["analyst"] and audit.before["reading_text"] == "5.800"
    assert audit.after["reading_id"] == corrected.pk and audit.reason == "Transposed digits"
    new_reading = storage_temperatures.record_reading(
        **direct, reading_text="5.6", thermometer=thermometer
    )
    assert new_reading.calibration == replacement_calibration
    assert new_reading.maximum == Decimal("5.5")
    assert new_reading.evaluated_temperature == Decimal("6.2") and new_reading.outside_range
    rows = StorageTemperatureReading.objects.filter(pk=original.pk)
    with (
        pytest.raises(DatabaseError, match="Historical records cannot be updated or deleted"),
        transaction.atomic(),
    ):
        rows.update(reading_text="5.6")
    with (
        pytest.raises(DatabaseError, match="Historical records cannot be updated or deleted"),
        transaction.atomic(),
    ):
        StorageTemperatureReading.objects.filter(pk=corrected.pk).delete()
