"""A register thermometer's correction on an expected sample's receipt, including a direct handover
(#231). The receipt form and service are shared with the other entry points."""

from decimal import Decimal

import pytest

from laboratory.models import EquipmentEvent
from laboratory.tests.thermometers import thermometer
from receipt.models import Sample

from .test_direct_handover import handover, receive
from .test_field_shipment_submission import register
from .test_receipt_bottle_code_views import _receive_data, _receive_url
from .test_submissions import accepted

pytestmark = pytest.mark.django_db


def test_an_expected_sample_receipt_applies_the_thermometer_correction(client, lab):
    asset = thermometer(correction="0.4")
    shipment = accepted(lab)
    expected = shipment.samples.get()
    client.force_login(lab["custodian"])
    url = _receive_url(shipment, expected)
    page = client.get(url).content.decode()
    assert 'name="temperature_equipment"' in page and "SYN-TH-01" in page
    rows = [{"description": "250 mL HDPE", "condition": "Intact"}]
    data = {
        **_receive_data(lab, shipment, expected, rows),
        "cooler_temperature": "7.8",
        "temperature_equipment": asset.pk,
        "temperature_instrument": "",
        "declaration_change_reason": "Checked against the signed sheet.",
    }
    response = client.post(url, data)
    assert response.status_code == 302, response.context and response.context["form"].errors
    sample = Sample.objects.get()
    assert sample.temperature_calibration == EquipmentEvent.objects.get(equipment=asset)
    assert (sample.cooler_temperature_original, sample.corrected_temperature) == (
        "7.8",
        Decimal("8.2"),
    )


def test_a_direct_handover_receipt_applies_the_thermometer_correction(lab):
    asset = thermometer(correction="-0.3")
    submission = accepted(lab)
    sampler = lab["a"]["user"]
    sender = handover(submission, sampler, register(sampler))
    sample = receive(
        lab,
        submission,
        sender,
        cooler_temperature=Decimal("4.1"),
        cooler_temperature_original="4.1",
        temperature_equipment=asset,
        temperature_instrument="",
    )
    assert sample.temperature_instrument == "SYN-TH-01 Synthetic receipt thermometer"
    assert (sample.temperature_correction, sample.corrected_temperature) == (
        Decimal("-0.3"),
        Decimal("3.8"),
    )
