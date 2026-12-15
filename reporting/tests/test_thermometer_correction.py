"""Receipt temperature on reports: new versions print the reading, the thermometer correction and
the corrected temperature when a correction applied; issued versions are unchanged (#231)."""

from decimal import Decimal

import pytest

from laboratory.models import EquipmentEvent
from laboratory.tests.thermometers import thermometer
from receipt.models import Sample
from reporting.content import assemble, describe_changes, fingerprint
from reporting.pdf import render_html

from .conftest import texts
from .test_release import release

pytestmark = pytest.mark.django_db


def test_new_versions_print_the_correction_and_issued_versions_stay(world, people):
    report = world["report_a"]
    v1 = release(report, people["approver"])
    v1_content, v1_pdf = v1.file.snapshot["content"], bytes(v1.file.pdf)
    sample = v1_content["samples"][0]
    assert sample["cooler_temperature"] == "4.2"
    assert not {"temperature_correction", "corrected_temperature"} & set(sample)
    # Content of a sample without a correction is unchanged, so its fingerprint is too.
    assert assemble(report, actor=people["approver"]).content == v1_content

    asset = thermometer(correction="0.4")
    event = EquipmentEvent.objects.get(equipment=asset)
    Sample.objects.filter(pk=world["sample_a"].pk).update(
        temperature_equipment=asset,
        temperature_instrument="SYN-TH-01 Synthetic receipt thermometer",
        temperature_calibration=event,
        temperature_correction=Decimal("0.4"),
        corrected_temperature=Decimal("4.6"),
    )
    after = assemble(report, actor=people["approver"]).content
    printed = after["samples"][0]
    assert {
        key: printed[key]
        for key in (
            "cooler_temperature",
            "temperature_correction",
            "corrected_temperature",
            "temperature_correction_source",
        )
    } == {
        "cooler_temperature": "4.2",
        "temperature_correction": "+0.4",
        "corrected_temperature": "4.6",
        "temperature_correction_source": f"calibration of {event.performed_on} (SYN-CAL-SYN-TH-01)",
    }
    assert any(
        "corrected temperature" in change for change in texts(describe_changes(v1_content, after))
    )

    html = render_html({"content": after, "content_sha256": fingerprint(after), "release": None})
    assert "4.2 °C (as read)<br>Correction +0.4 °C; corrected 4.6 °C" in html
    assert "correction from its calibration of" in html
    old = render_html(
        {"content": v1_content, "content_sha256": fingerprint(v1_content), "release": None}
    )
    assert "Correction" not in old and "4.2 °C (as read)" in old

    v2 = release(report, people["approver"], reason="Thermometer correction shown")
    assert v2.file.snapshot["content"]["samples"][0]["corrected_temperature"] == "4.6"
    v1.refresh_from_db()
    assert v1.file.snapshot["content"] == v1_content and bytes(v1.file.pdf) == v1_pdf
