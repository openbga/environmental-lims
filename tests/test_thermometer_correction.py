"""A register thermometer's correction applied to the temperature recorded at receipt (#231)."""

import re
from datetime import date
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.template import Context, Template
from django.urls import reverse

from accounts.models import User
from analytical.models import PreservationRule
from analytical.preservation_services import (
    preservation_summaries,
    record_preservation_decision,
)
from core.models import AuditEvent
from laboratory import calibration, equipment
from laboratory.models import Equipment, EquipmentEvent
from laboratory.tests.thermometers import acceptor, calibrate, recorder, thermometer
from receipt.corrections import client_receipt_record, correct_sample
from receipt.forms import instrument_suggestions
from receipt.models import Sample
from receipt.services import create_order, receive_sample
from tests.test_receipt_photos import _create_payload, _sample_inputs

pytestmark = pytest.mark.django_db

LEGACY_WITHIN = (
    "The unrounded recorded cooler receipt temperature is within the configured bounds. "
    "Container temperature and preservation history are not established by this screen."
)


def text(response):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", response.content.decode()))


def rule(definition, lower="2", upper="8"):
    """A synthetic 2 to 8 °C range rule (not method guidance)."""
    return PreservationRule.objects.create(
        definition=definition,
        temperature_mode="range",
        lower=Decimal(lower),
        upper=Decimal(upper),
        basis="SYNTHETIC TEST: 2 to 8 °C range; not method guidance.",
    )


def receive(staff, receipt_data, reading, asset=None, **extra):
    custodian = User.objects.filter(username="thermo-custodian").first() or staff(
        "thermo-custodian", "custodian"
    )
    return receive_sample(
        actor=custodian,
        **{
            **receipt_data,
            "cooler_temperature": Decimal(reading),
            "cooler_temperature_original": reading,
            "temperature_equipment": asset,
            **extra,
        },
    )


def only_summary(sample):
    (summary,) = preservation_summaries(sample).values()
    return summary


# ------------------------------------------------------------------ the calibration


def test_a_calibration_keeps_an_exact_correction_and_refuses_anything_else(db):
    asset = thermometer(correction=False)
    event = calibrate(asset, "-0.25")
    event.refresh_from_db()
    assert event.temperature_correction == Decimal("-0.250")
    audit = AuditEvent.objects.filter(action="equipment.calibration_recorded").latest("occurred_at")
    assert audit.after["temperature_correction"] == "-0.25"
    balance = Equipment.objects.create(
        asset_id="SYN-BAL",
        name="Balance",
        equipment_type="balance",
        location="Weigh room",
        created_by=acceptor(),
    )
    common = dict(actor=recorder(), performed_on=event.performed_on, performed_by=recorder())
    refusals = [
        (asset, "maintenance", "completed", Decimal("0.4"), "Only a calibration"),
        (balance, "calibration", "acceptable", Decimal("0.4"), "Only a thermometer"),
        (asset, "calibration", "acceptable", Decimal("0.0625"), "exact decimal"),
        (asset, "calibration", "acceptable", Decimal("NaN"), "exact decimal"),
        (asset, "calibration", "acceptable", Decimal("1000"), "exact decimal"),
        (asset, "calibration", "acceptable", Decimal("1E+30"), "exact decimal"),
    ]
    for target, kind, outcome, value, message in refusals:
        with pytest.raises(ValidationError, match=message) as refused:
            equipment.record_equipment_event(
                equipment_id=target.pk,
                kind=kind,
                outcome=outcome,
                temperature_correction=value,
                **common,
            )
        assert "temperature_correction" in refused.value.message_dict
    assert EquipmentEvent.objects.filter(equipment=asset).count() == 1


def test_an_inexact_correction_is_refused_inline_and_other_entries_are_kept(client, db):
    asset = thermometer(correction=False)
    client.force_login(recorder())
    url = reverse("laboratory:event-create", args=[asset.pk]) + "?kind=calibration"
    page = client.get(url)
    assert 'name="temperature_correction"' in page.content.decode()
    base = {
        "kind": "calibration",
        "performed_on": "2026-01-05",
        "performed_by_external": "Synthetic Calibration Services",
        "outcome": "acceptable",
        "reference": "CERT-SYN-9",
        "description": "Compared at 4 °C",
    }
    for value in ("0.0625", "4e-1", "0,4", "0.4 °C", "1000"):
        response = client.post(url, {**base, "temperature_correction": value})
        assert response.status_code == 422, value
        form = response.context["form"]
        assert "exact decimal" in form.errors["temperature_correction"][0]
        body = response.content.decode()
        assert 'value="CERT-SYN-9"' in body and "Compared at 4 °C" in body
        assert f'value="{value}"' in body
    assert not EquipmentEvent.objects.filter(equipment=asset).exists()
    assert client.post(url, {**base, "temperature_correction": "+0.40"}).status_code == 302
    assert EquipmentEvent.objects.get(equipment=asset).temperature_correction == Decimal("0.4")

    # Not offered for maintenance or for equipment that is not a thermometer.
    maintenance = client.get(
        reverse("laboratory:event-create", args=[asset.pk]) + "?kind=maintenance"
    )
    assert 'name="temperature_correction"' not in maintenance.content.decode()
    asset.equipment_type = "balance"
    asset.save()
    assert 'name="temperature_correction"' not in client.get(url).content.decode()


def test_the_correction_that_counts_is_the_accepted_passing_calibration(db):
    asset = thermometer(correction="0.4")
    counted = EquipmentEvent.objects.get(equipment=asset)
    assert calibration.thermometer_correction(asset) == counted
    calibrate(asset, "0.2", accept=False)  # a newer calibration awaiting acceptance
    assert calibration.thermometer_correction(asset) == counted
    calibrate(asset, None)  # accepted, without a correction
    assert calibration.thermometer_correction(asset) is None
    calibrate(asset, "0.3", outcome="not_acceptable")  # a failure applies none
    assert calibration.thermometer_correction(asset) is None


def test_the_equipment_record_says_what_a_receipt_applies(client, db):
    asset = thermometer(correction="0.4", accept=False)
    client.force_login(acceptor())
    url = reverse("laboratory:equipment-detail", args=[asset.pk])
    page = text(client.get(url))
    assert "Correction at receipt None applied No accepted calibration." in page
    assert "A newer calibration with a correction awaits acceptance." in page
    assert "Correction +0.4 °C" in page  # on the calibration row
    event = EquipmentEvent.objects.get(equipment=asset)
    calibration.accept_calibration(actor=acceptor(), equipment_id=asset.pk, event_id=event.pk)
    page = text(client.get(url))
    assert f"Correction at receipt +0.4 °C From the calibration of {event.performed_on}" in page


# ------------------------------------------------------------------ receipt


def test_a_calibration_awaiting_acceptance_applies_no_correction(client, staff, receipt_data):
    asset = thermometer(correction="0.4", accept=False)
    sample = receive(staff, receipt_data, "7.8", asset)
    assert sample.temperature_equipment == asset
    assert sample.temperature_instrument == "SYN-TH-01 Synthetic receipt thermometer"
    assert (sample.temperature_calibration, sample.temperature_correction) == (None, None)
    assert sample.corrected_temperature is None
    client.force_login(sample.received_by)
    page = text(client.get(reverse("receipt:sample-detail", args=[sample.pk])))
    assert "7.8 °C as read" in page
    assert "Corrected temperature No correction applied The reading is used as read." in page


def test_an_accepted_correction_is_applied_and_the_screen_judges_the_corrected_value(
    client, staff, receipt_data
):
    asset = thermometer(correction="0.4")
    rule(receipt_data["tests"][0])
    sample = receive(staff, receipt_data, "7.8", asset)
    event = EquipmentEvent.objects.get(equipment=asset)
    assert sample.cooler_temperature == Decimal("7.8")
    assert sample.cooler_temperature_original == "7.8"
    assert sample.temperature_calibration == event
    assert sample.temperature_correction == Decimal("0.4")
    assert sample.corrected_temperature == Decimal("8.2")
    received = AuditEvent.objects.get(action="sample.received", object_id=str(sample.pk))
    assert received.after["temperature_correction"] == "0.400"
    assert received.after["corrected_temperature"] == "8.200"
    assert received.after["temperature_calibration"] == event.pk

    summary = only_summary(sample)
    assert summary.status == "outside" and summary.needs_decision
    observations = summary.evidence["observations"]
    assert observations["cooler_temperature"] == "7.8"
    assert observations["thermometer_correction"] == {
        "calibration_id": event.pk,
        "correction": "0.4",
        "corrected_temperature": "8.2",
    }
    assert "corrected cooler receipt temperature" in summary.evidence["temperature"]["detail"]

    client.force_login(sample.received_by)
    page = text(client.get(reverse("receipt:sample-detail", args=[sample.pk])))
    assert "7.8 °C as read" in page and "Thermometer: SYN-TH-01" in page
    assert (
        f"Corrected temperature 8.2 °C Reading plus correction +0.4 °C from the "
        f"{event.performed_on} calibration" in page
    )
    test = sample.requested_tests.get()
    page = text(client.get(reverse("analytical:preservation-assess", args=[test.pk])))
    assert "Recorded cooler temperature 7.8 °C as read" in page
    assert (
        "Corrected temperature (judged) 8.2 °C Reading plus thermometer correction +0.4 °C" in page
    )
    assert "Outside configured temperature range" in page


def test_an_older_reading_without_its_text_is_not_called_as_read(client, staff, receipt_data):
    rule(receipt_data["tests"][0])
    sample = receive(staff, receipt_data, "5.0", temperature_instrument="Bench IR gun 3")
    # receipts recorded before the reading's text was kept hold only the decimal
    Sample.objects.filter(pk=sample.pk).update(cooler_temperature_original="")
    client.force_login(sample.received_by)
    test = sample.requested_tests.get()
    page = text(client.get(reverse("analytical:preservation-assess", args=[test.pk])))
    assert "Recorded cooler temperature 5 °C · Bench IR gun 3" in page


def test_the_unrounded_corrected_value_is_judged(staff, receipt_data):
    asset = thermometer(correction="0.06")
    rule(receipt_data["tests"][0])
    sample = receive(staff, receipt_data, "7.95", asset)
    assert sample.corrected_temperature == Decimal("8.01")
    summary = only_summary(sample)
    assert summary.status == "outside"  # 8.01 is not rounded down to 8.0
    assert summary.evidence["observations"]["thermometer_correction"]["corrected_temperature"] == (
        "8.01"
    )


def test_a_thermometer_typed_by_name_or_without_a_correction_applies_none(staff, receipt_data):
    rule(receipt_data["tests"][0])
    typed = receive(staff, receipt_data, "7.8", None, temperature_instrument="Bench IR gun 3")
    assert typed.temperature_instrument == "Bench IR gun 3"
    assert typed.corrected_temperature is None and typed.temperature_equipment is None
    summary = only_summary(typed)
    assert summary.status == "within"
    assert "thermometer_correction" not in summary.evidence["observations"]
    assert summary.evidence["temperature"]["detail"] == LEGACY_WITHIN

    plain = thermometer("SYN-TH-02", correction=None)
    sample = receive(staff, {**receipt_data, "client_sample_id": "C-2"}, "7.8", plain)
    assert sample.temperature_equipment == plain and sample.corrected_temperature is None
    assert only_summary(sample).status == "within"


def test_receipt_refuses_a_thermometer_out_of_service_or_a_conflicting_name(staff, receipt_data):
    asset = thermometer(correction="0.4")
    with pytest.raises(ValidationError) as refused:
        receive(staff, receipt_data, "4.0", asset, temperature_instrument="Some other gun")
    assert "temperature_instrument" in refused.value.message_dict
    Equipment.objects.filter(pk=asset.pk).update(status=Equipment.Status.OUT_OF_SERVICE)
    with pytest.raises(ValidationError) as refused:
        receive(staff, receipt_data, "4.0", asset)
    assert "temperature_equipment" in refused.value.message_dict
    assert not Sample.objects.exists()


def test_derived_values_are_never_taken_from_the_caller(staff, receipt_data):
    asset = thermometer(correction="0.4")
    sample = receive(
        staff,
        receipt_data,
        "4.0",
        asset,
        temperature_correction=Decimal("9"),
        corrected_temperature=Decimal("13"),
    )
    assert (sample.temperature_correction, sample.corrected_temperature) == (
        Decimal("0.4"),
        Decimal("4.4"),
    )


def test_the_database_refuses_a_corrected_value_that_is_not_reading_plus_correction(
    staff, receipt_data
):
    sample = receive(staff, receipt_data, "4.0", thermometer(correction="0.4"))
    with pytest.raises(IntegrityError), transaction.atomic():
        Sample.objects.filter(pk=sample.pk).update(corrected_temperature=Decimal("4.5"))
    with pytest.raises(IntegrityError), transaction.atomic():
        Sample.objects.filter(pk=sample.pk).update(temperature_calibration=None)


@pytest.mark.parametrize(
    "assignments",
    [
        # beside a calibration, no correction or no corrected value (a NULL comparison passes)
        "temperature_correction = NULL",
        "corrected_temperature = NULL",
        "temperature_correction = NULL, corrected_temperature = NULL",
        "temperature_correction = NULL, corrected_temperature = 99",
        "temperature_equipment_id = NULL",
        # and the reverse: a correction or corrected value without a calibration
        "temperature_calibration_id = NULL",
        "temperature_calibration_id = NULL, temperature_correction = NULL",
        "temperature_calibration_id = NULL, corrected_temperature = NULL",
    ],
)
def test_the_database_keeps_a_receipt_correction_all_or_none(staff, receipt_data, assignments):
    sample = receive(staff, receipt_data, "7.8", thermometer(correction="0.4"))
    with pytest.raises(IntegrityError, match="receipt_temperature_correction"):
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(f"UPDATE receipt_sample SET {assignments} WHERE id = %s", [sample.pk])
    sample.refresh_from_db()
    assert (sample.temperature_correction, sample.corrected_temperature) == (
        Decimal("0.4"),
        Decimal("8.2"),
    )


def test_the_database_refuses_a_correction_on_an_event_that_is_not_a_calibration(db):
    asset = thermometer(correction=False)
    with pytest.raises(IntegrityError, match="lab_equipment_correction_on_calibration"):
        with transaction.atomic():
            EquipmentEvent.objects.create(
                equipment=asset,
                kind=EquipmentEvent.Kind.MAINTENANCE,
                performed_on=date(2026, 1, 5),
                performed_by=recorder(),
                outcome="completed",
                recorded_by=recorder(),
                temperature_correction=Decimal("0.4"),
            )
    assert not EquipmentEvent.objects.filter(equipment=asset).exists()


def test_typed_suggestions_leave_out_register_thermometers(staff, receipt_data):
    asset = thermometer(correction="0.4")
    receive(staff, receipt_data, "7.8", asset)
    # an earlier receipt that typed the register thermometer's name, and one with a typed gun
    receive(
        staff, receipt_data, "5.0", temperature_instrument="SYN-TH-01 Synthetic receipt thermometer"
    )
    receive(staff, receipt_data, "5.1", temperature_instrument="Bench IR gun 3")
    assert instrument_suggestions() == ["Bench IR gun 3"]


def test_a_later_calibration_or_its_correction_does_not_change_an_earlier_receipt(
    staff, receipt_data
):
    asset = thermometer(correction="0.4")
    first = receive(staff, receipt_data, "7.8", asset)
    original = first.temperature_calibration
    later = calibrate(asset, "0.1")
    # A correction of the calibration record the first receipt used, then of the later one.
    equipment.record_equipment_event(
        actor=recorder(),
        equipment_id=asset.pk,
        kind="calibration",
        performed_on=original.performed_on,
        performed_by=recorder(),
        outcome="acceptable",
        temperature_correction=Decimal("0.5"),
        corrects_id=original.pk,
        correction_reason="Certificate re-read",
    )
    first.refresh_from_db()
    assert first.temperature_calibration == original
    assert (first.temperature_correction, first.corrected_temperature) == (
        Decimal("0.4"),
        Decimal("8.2"),
    )
    second = receive(staff, {**receipt_data, "client_sample_id": "C-2"}, "7.8", asset)
    assert second.temperature_calibration == later
    assert (second.temperature_correction, second.corrected_temperature) == (
        Decimal("0.1"),
        Decimal("7.9"),
    )


# ------------------------------------------------------------------ entry points


def _post_receipt(client, url, receipt_data, asset, **extra):
    payload = {
        **_create_payload(receipt_data),
        "discrepancy": "",
        "disposition": "proceed",
        "disposition_note": "",
        "cooler_temperature": "7.8",
        "temperature_equipment": asset.pk,
        "temperature_instrument": "",
        **extra,
    }
    return client.post(url, payload)


def test_new_sample_and_order_continuation_forms_apply_the_correction(client, staff, receipt_data):
    asset = thermometer(correction="0.4")
    custodian = staff("form-custodian", "custodian")
    client.force_login(custodian)
    page = client.get(reverse("receipt:sample-create")).content.decode()
    assert 'name="temperature_equipment"' in page
    assert "SYN-TH-01 Synthetic receipt thermometer" in page
    # A register thermometer is not offered again as a typed name.
    assert "Thermometer not in the register" in page

    response = _post_receipt(client, reverse("receipt:sample-create"), receipt_data, asset)
    assert response.status_code == 302, response.context and response.context["form"].errors
    created = Sample.objects.get()
    assert created.corrected_temperature == Decimal("8.2")
    assert created.cooler_temperature_original == "7.8"

    order = create_order(actor=custodian, project=receipt_data["project"], coc_reference="COC-T")
    url = reverse("receipt:order-add-sample", args=[order.pk])
    data = {
        **_sample_inputs(_create_payload(receipt_data)),
        "discrepancy": "",
        "disposition": "proceed",
        "disposition_note": "",
        "client_sample_id": "C-ORDER",
        "cooler_temperature": "5.25",
        "temperature_equipment": asset.pk,
        "temperature_instrument": "",
        "expected_revision": 1,
        "containers-TOTAL_FORMS": "1",
        "containers-INITIAL_FORMS": "0",
        "containers-0-description": "Bottle",
        "containers-0-condition": "Intact",
    }
    conflicting = client.post(url, {**data, "temperature_instrument": "Other gun"})
    assert conflicting.status_code == 200
    assert "temperature_instrument" in conflicting.context["form"].errors
    assert 'value="5.25"' in conflicting.content.decode()  # the entries are kept
    assert client.post(url, data).status_code == 302
    added = order.samples.get()
    assert (added.temperature_correction, added.corrected_temperature) == (
        Decimal("0.4"),
        Decimal("5.65"),
    )

    typed = client.post(
        url,
        {
            **data,
            "expected_revision": 2,
            "client_sample_id": "C-TYPED",
            "temperature_equipment": "",
            "temperature_instrument": "Bench IR gun 3",
        },
    )
    assert typed.status_code == 302
    by_name = order.samples.get(client_sample_id="C-TYPED")
    assert by_name.temperature_instrument == "Bench IR gun 3"
    assert by_name.corrected_temperature is None


# ------------------------------------------------------------------ receipt corrections


def _correct(sample, actor, **changes):
    sample.refresh_from_db()
    values = {
        name: getattr(sample, name)
        for name in (
            "cooler_temperature",
            "temperature_equipment",
            "temperature_instrument",
            "coolant",
            "seal_condition",
            "preservation_check",
            "discrepancy",
        )
    }
    values["cooler_temperature_original"] = sample.cooler_temperature_original
    return correct_sample(
        actor=actor,
        sample_id=sample.pk,
        expected_revision=sample.revision,
        section="observations",
        reason="Synthetic correction",
        **{**values, **changes},
    )


def test_a_receipt_correction_keeps_the_original_reading_thermometer_and_correction(
    client, staff, receipt_data
):
    asset = thermometer(correction="0.4")
    sample = receive(staff, receipt_data, "7.8", asset)
    calibrate(asset, "0.1")  # the thermometer's counted correction has changed since
    custodian = sample.received_by

    # Only the reading: the correction on the receipt stays and the corrected value follows.
    _correct(
        sample, custodian, cooler_temperature=Decimal("7.6"), cooler_temperature_original="7.6"
    )
    sample.refresh_from_db()
    assert (sample.temperature_correction, sample.corrected_temperature) == (
        Decimal("0.4"),
        Decimal("8.0"),
    )
    event = AuditEvent.objects.filter(action="sample.observations_corrected").latest("occurred_at")
    assert event.before["cooler_temperature_original"] == "7.8"
    assert event.before["temperature_correction"] == "0.400"
    assert event.before["corrected_temperature"] == "8.200"
    assert event.after["corrected_temperature"] == "8.000"

    client.force_login(custodian)
    history = text(client.get(reverse("receipt:sample-correct", args=[sample.pk, "observations"])))
    for fact in (
        "Cooler temperature (°C, as read): 7.8 → changed to 7.6",
        "Thermometer: SYN-TH-01 Synthetic receipt thermometer (unchanged)",
        "Thermometer correction (°C): +0.4 (unchanged)",
        "Corrected temperature (°C): 8.2 → changed to 8",
    ):
        assert fact in history, fact

    # Another thermometer: its correction that counts now applies; the history keeps the first.
    other = thermometer("SYN-TH-02", correction="-0.2")
    _correct(sample, custodian, temperature_equipment=other, temperature_instrument="")
    sample.refresh_from_db()
    assert sample.temperature_instrument == "SYN-TH-02 Synthetic receipt thermometer"
    assert sample.temperature_calibration == EquipmentEvent.objects.get(equipment=other)
    assert (sample.temperature_correction, sample.corrected_temperature) == (
        Decimal("-0.2"),
        Decimal("7.4"),
    )
    event = AuditEvent.objects.filter(action="sample.observations_corrected").latest("occurred_at")
    assert event.before["temperature_equipment"] == asset.pk
    assert event.before["temperature_correction"] == "0.400"
    assert event.after["temperature_correction"] == "-0.200"

    # A thermometer typed by name: no correction.
    _correct(sample, custodian, temperature_equipment=None, temperature_instrument="Bench IR 3")
    sample.refresh_from_db()
    assert sample.corrected_temperature is None and sample.temperature_calibration is None
    assert sample.temperature_instrument == "Bench IR 3"


def test_the_correction_form_keeps_a_thermometer_that_has_left_service(client, staff, receipt_data):
    asset = thermometer(correction="0.4")
    sample = receive(staff, receipt_data, "7.8", asset)
    Equipment.objects.filter(pk=asset.pk).update(status=Equipment.Status.OUT_OF_SERVICE)
    client.force_login(sample.received_by)
    url = reverse("receipt:sample-correct", args=[sample.pk, "observations"])
    form = client.get(url).context["form"]
    assert list(form.fields["temperature_equipment"].queryset) == [asset]
    assert not form["temperature_instrument"].value()  # the register name is not a typed name
    assert instrument_suggestions() == []  # even after the thermometer leaves service
    response = client.post(
        url,
        {
            "expected_revision": sample.revision,
            "cooler_temperature": "7.7",
            "temperature_equipment": asset.pk,
            "temperature_instrument": "",
            "coolant": sample.coolant,
            "seal_condition": sample.seal_condition,
            "preservation_check": sample.preservation_check,
            "discrepancy": "",
            "reason": "Reading misheard",
        },
    )
    assert response.status_code == 302
    sample.refresh_from_db()
    assert sample.corrected_temperature == Decimal("8.1")
    assert sample.temperature_instrument == "SYN-TH-01 Synthetic receipt thermometer"


def test_a_correction_that_leaves_the_temperature_keeps_the_reading_as_read(
    client, staff, receipt_data
):
    asset = thermometer(correction="0.4")
    sample = receive(staff, receipt_data, "7.8", asset)
    other = thermometer("SYN-TH-02", correction="-0.2")
    client.force_login(sample.received_by)
    url = reverse("receipt:sample-correct", args=[sample.pk, "observations"])
    form = client.get(url).context["form"]
    assert form["cooler_temperature"].value() == "7.8"  # the reading as read, not 7.800
    entries = {
        "expected_revision": sample.revision,
        "temperature_equipment": other.pk,
        "temperature_instrument": "",
        "coolant": sample.coolant,
        "seal_condition": sample.seal_condition,
        "preservation_check": sample.preservation_check,
        "discrepancy": "",
        "reason": "Read with the other thermometer",
    }
    # Only the thermometer changes; the stored decimal posted back is the same reading.
    assert client.post(url, {**entries, "cooler_temperature": "7.800"}).status_code == 302
    sample.refresh_from_db()
    assert sample.cooler_temperature_original == "7.8"
    event = AuditEvent.objects.filter(action="sample.observations_corrected").latest("occurred_at")
    assert event.after["cooler_temperature_original"] == "7.8"
    history = text(client.get(url))
    assert "Cooler temperature (°C, as read): 7.8 (unchanged)" in history
    # Correcting just the displayed precision changes the observation and its history.
    entries.update(expected_revision=sample.revision, reason="The display read 7.80")
    assert client.post(url, {**entries, "cooler_temperature": "7.80"}).status_code == 302
    sample.refresh_from_db()
    assert sample.cooler_temperature_original == "7.80"
    assert sample.corrected_temperature == Decimal("7.6")
    event = AuditEvent.objects.filter(action="sample.observations_corrected").latest("occurred_at")
    assert event.before["cooler_temperature_original"] == "7.8"
    assert event.after["cooler_temperature_original"] == "7.80"
    assert "Cooler temperature (°C, as read): 7.8 → changed to 7.80" in text(client.get(url))
    # A changed reading still takes the text as posted.
    entries["expected_revision"] = sample.revision
    assert client.post(url, {**entries, "cooler_temperature": "7.60"}).status_code == 302
    sample.refresh_from_db()
    assert sample.cooler_temperature_original == "7.60"


def test_a_history_row_reads_unchanged_only_when_its_caller_marks_it(db):
    template = Template("{% load ui %}{% history_item title='Edited' changes=changes %}")
    same_text = template.render(Context({"changes": [("Owner", "A. Smith", "A. Smith")]}))
    assert "(unchanged)" not in same_text
    assert '<del class="vr-prior">A. Smith</del>' in same_text
    marked = template.render(Context({"changes": [("Owner", "A. Smith", "A. Smith", True)]}))
    assert 'A. Smith <span class="vr-muted">(unchanged)</span>' in marked
    assert "<del" not in marked


# ------------------------------------------------------------------ upgrade safety


def test_a_receipt_without_a_correction_keeps_its_evidence_and_assessment(staff, receipt_data):
    """Samples received before corrections existed have no thermometer, calibration or correction
    (the migration adds empty columns). Their screen evidence, and so its fingerprint, must not
    change, or every recorded preservation decision would be marked out of date."""
    rule(receipt_data["tests"][0])
    sample = receive(staff, receipt_data, "4.125", None, temperature_instrument="Old IR gun")
    summary = only_summary(sample)
    assert summary.evidence["temperature"]["detail"] == LEGACY_WITHIN
    assert set(summary.evidence["observations"]) == {
        "coolant",
        "sample_id",
        "lab_id",
        "client_sample_id",
        "matrix",
        "collection_type",
        "collection_started_at",
        "collected_at",
        "received_at",
        "cooler_temperature",
        "cooler_temperature_original",
        "unit",
        "instrument",
        "seal_condition",
        "preservation_check",
        "discrepancy",
        "containers",
    }
    decision = record_preservation_decision(
        actor=sample.received_by,
        requested_test_id=sample.requested_tests.get().pk,
        expected_fingerprint=summary.fingerprint,
        decision="proceed",
        reason="Synthetic",
    )
    summary = only_summary(Sample.objects.get(pk=sample.pk))
    assert summary.latest_decision == decision and not summary.needs_decision


# ------------------------------------------------------------------ client access


def test_a_client_cannot_open_the_equipment_and_their_copy_shows_the_reading(
    client, staff, receipt_data
):
    asset = thermometer(correction="0.4")
    event = EquipmentEvent.objects.get(equipment=asset)
    sample = receive(staff, receipt_data, "7.8", asset)
    portal = User.objects.create_user("thermo-client", "c@example.invalid", "test-password-729!")
    portal.client = receipt_data["project"].client
    portal.save()
    client.force_login(portal)
    for url in (
        reverse("laboratory:equipment-detail", args=[asset.pk]),
        reverse("laboratory:event-create", args=[asset.pk]),
        reverse("laboratory:event-correct", args=[asset.pk, event.pk]),
        reverse("laboratory:event-accept", args=[asset.pk, event.pk]),
    ):
        assert client.get(url).status_code in (403, 404), url

    _correct(
        sample,
        sample.received_by,
        cooler_temperature=Decimal("7.6"),
        cooler_temperature_original="7.6",
    )
    record = client_receipt_record([Sample.objects.get(pk=sample.pk)])[sample.pk]
    temperature = next(f for f in record["facts"] if f["field"] == "cooler_temperature")
    assert (temperature["label"], temperature["value"], temperature["at_receipt"]) == (
        "Cooler temperature (°C, as read)",
        "7.6",
        "7.8",
    )
    assert [label for label, *_ in record["corrections"][0]["changes"]] == [
        "Cooler temperature (°C, as read)"
    ]
    assert not any("orrect" in fact["label"] for fact in record["facts"])
