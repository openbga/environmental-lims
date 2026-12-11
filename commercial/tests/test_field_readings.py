"""The sampler's field readings and preservation steps: validation, the 15-minute warning,
delivery guarantees, immutability, client boundaries and where the laboratory sees them."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from analytical.models import Result
from commercial import field_devices, field_readings, submissions
from commercial.field_collection_access import RECORDED_HEADER, SCOPE_HEADER
from commercial.field_device_forms import FieldSampleCollectionForm
from commercial.models import FieldCollectionDelivery
from core.models import AuditEvent
from receipt.models import Sample

from .conftest import make_user
from .reading_value_cases import READING_VALUE_CASES, expected_text
from .test_field_device_views import (
    _check_saved,
    _collection_form_path,
    _register_browser,
    _sample,
    _saved_entry,
    _submission,
)
from .test_submissions import add_sample, current, draft, submit

pytestmark = pytest.mark.django_db

COLLECTED = datetime(2026, 3, 1, 15, 0, tzinfo=UTC)


def at(minutes, seconds=0, start=COLLECTED):
    return (start + timedelta(minutes=minutes, seconds=seconds)).isoformat()


def reading(parameter="ph", value="7.21", unit="pH units", minutes=5, instrument="Meter 14"):
    return {
        "parameter": parameter,
        "value": value,
        "unit": unit,
        "measured_at": at(minutes),
        "instrument": instrument,
    }


def steps(filtered=None, added=None, preservative=""):
    return {
        "filtered_at": filtered,
        "preservative_added_at": added,
        "preservative": preservative,
    }


def stored_warnings(field_data, collection_type="grab", collected_at=COLLECTED):
    return field_readings.late_steps(
        field_readings.canonical(field_data),
        collection_type=collection_type,
        collected_at=collected_at,
    )


# ── Exact values, units and validation ────────────────────────────────────────────────────────


def test_value_text_is_kept_exactly_as_typed_with_its_unit():
    kept = field_readings.canonical(
        {
            "readings": [
                reading("ph", " 7.2500 "),
                reading("temperature", "-0.0", "°F"),
                reading("conductivity", "1000.0", "mS/cm"),
            ]
        }
    )
    values = {r["parameter"]: (r["value"], r["unit"]) for r in kept["readings"]}
    assert values == {
        "ph": ("7.2500", "pH units"),
        "temperature": ("-0.0", "°F"),
        "conductivity": ("1000.0", "mS/cm"),
    }
    assert Decimal(values["ph"][0]) == Decimal("7.25")
    assert Decimal(values["conductivity"][0]) == Decimal(1000)


@pytest.mark.parametrize(
    ("row", "field"),
    [
        (reading("ph", "7,2"), "reading_ph_value"),
        (reading("ph", "<5"), "reading_ph_value"),
        (reading("ph", ""), "reading_ph_value"),
        (reading("ph", "1" * 41), "reading_ph_value"),
        # More than ten decimal places would need rounding, so it is refused, not rounded.
        (reading("ph", "7.12345678901"), "reading_ph_value"),
        (reading("ph", "7.2", unit="°C"), "reading_ph_unit"),
        (reading("ph", "7.2", unit=""), "reading_ph_unit"),
        (reading("temperature", "20", unit="K"), "reading_temperature_unit"),
        (reading("residual_chlorine", "-0.1", "mg/L"), "reading_residual_chlorine_value"),
        (reading("dissolved_oxygen", "-1", "mg/L"), "reading_dissolved_oxygen_value"),
        (reading("conductivity", "-5", "µS/cm"), "reading_conductivity_value"),
        ({**reading("ph"), "measured_at": None}, "reading_ph_measured_at"),
        ({**reading("ph"), "measured_at": "2026-03-01T15:05:00"}, "reading_ph_measured_at"),
        ({**reading("ph"), "instrument": "x" * 121}, "reading_ph_instrument"),
    ],
)
def test_a_reading_is_refused_with_its_field_named(row, field):
    with pytest.raises(ValidationError) as caught:
        field_readings.canonical({"readings": [row]})
    assert field in caught.value.message_dict


def test_temperature_may_be_negative_and_a_parameter_appears_once():
    assert field_readings.canonical({"readings": [reading("temperature", "-2.5", "°C")]})
    with pytest.raises(ValidationError):
        field_readings.canonical({"readings": [reading("ph"), reading("ph", "7.3")]})
    with pytest.raises(ValidationError):
        field_readings.canonical({"readings": [reading("salinity", "1", "ppt")]})


def test_preservation_needs_a_time_with_what_was_added_and_nothing_is_stored_when_empty():
    assert field_readings.canonical({"readings": [], "preservation": steps()}) is None
    assert field_readings.canonical(None) is None
    for partial, field in (
        (steps(added=at(5)), "preservation_added"),
        (steps(preservative="HNO3 to pH < 2"), "preservation_added_at"),
    ):
        with pytest.raises(ValidationError) as caught:
            field_readings.canonical({"preservation": partial})
        assert field in caught.value.message_dict
    kept = field_readings.canonical(
        {"preservation": steps(filtered=at(8), added=at(10), preservative=" HNO3 to pH < 2 ")}
    )
    assert kept["preservation"]["preservative"] == "HNO3 to pH < 2"
    assert kept["readings"] == []


def test_a_reading_in_the_future_is_refused_when_recorded(lab):
    sampler = lab["a"]["user"]
    shipment = draft(lab)
    sample = add_sample(lab, shipment, collected_at=None)
    device = field_devices.register_device(actor=sampler, browser_id=uuid4(), name="Tablet")
    later = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    with pytest.raises(ValidationError) as caught:
        field_devices.record_collection(
            **_collection(sampler, device, shipment, sample),
            field_data={"readings": [{**reading(), "measured_at": later}]},
        )
    assert "reading_ph_measured_at" in caught.value.message_dict
    assert not AuditEvent.objects.filter(action="submission.sample_collected").exists()


# ── The 15-minute warning ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("seconds", "warned"),
    [(-60, False), (0, False), (14 * 60 + 59, False), (15 * 60, False), (15 * 60 + 1, True)],
)
def test_the_warning_is_for_more_than_fifteen_minutes_exactly(seconds, warned):
    minutes, rest = divmod(seconds, 60)
    row = {**reading("ph"), "measured_at": at(minutes, rest)}
    warnings = stored_warnings({"readings": [row]})
    assert [w["step"] for w in warnings] == (["ph"] if warned else [])
    if warned:
        assert warnings[0]["elapsed_seconds"] == seconds
        assert "40 CFR 136.3" in warnings[0]["text"]


def test_only_the_parameters_table_ii_sets_at_fifteen_minutes_are_watched():
    late = 40
    data = {
        "readings": [
            reading("ph", minutes=late),
            reading("temperature", "12.1", "°C", minutes=late),
            reading("residual_chlorine", "0.8", "mg/L", minutes=late),
            reading("dissolved_oxygen", "8.2", "mg/L", minutes=late),
            reading("conductivity", "450", "µS/cm", minutes=late),
        ]
    }
    assert [w["step"] for w in stored_warnings(data)] == [
        "ph",
        "temperature",
        "residual_chlorine",
        "dissolved_oxygen",
    ]


def test_filtration_and_grab_preservation_are_watched_and_composite_preservation_is_not():
    data = {"preservation": steps(filtered=at(20), added=at(30), preservative="HNO3")}
    assert [w["step"] for w in stored_warnings(data, "grab")] == ["filtration", "preservation"]
    assert [w["step"] for w in stored_warnings(data, "composite")] == ["filtration"]
    on_time = {"preservation": steps(filtered=at(15), added=at(15), preservative="HNO3")}
    assert stored_warnings(on_time, "grab") == []


def test_a_composite_is_measured_from_the_end_of_collection():
    end = COLLECTED
    data = {"readings": [reading("ph", minutes=14)], "preservation": steps(filtered=at(16))}
    warnings = stored_warnings(data, "composite", collected_at=end)
    assert [w["step"] for w in warnings] == ["filtration"]
    assert "after the end of collection" in warnings[0]["text"]


def test_elapsed_time_is_real_time_across_a_clock_change():
    # US clocks moved forward at 02:00 CST on 2026-03-08: 01:55 CST and 03:05 CDT are 10 minutes
    # apart, and 03:11 CDT is 16 minutes after 01:55 CST.
    start = datetime(2026, 3, 8, 7, 55, tzinfo=UTC)  # 01:55 CST
    ten = datetime(2026, 3, 8, 8, 5, tzinfo=UTC)  # 03:05 CDT
    sixteen = datetime(2026, 3, 8, 8, 11, tzinfo=UTC)  # 03:11 CDT
    for instant, expected in ((ten, []), (sixteen, ["ph"])):
        row = {**reading("ph"), "measured_at": instant.isoformat()}
        warnings = stored_warnings({"readings": [row]}, collected_at=start)
        assert [w["step"] for w in warnings] == expected


# ── Recording, delivery guarantees and immutability ───────────────────────────────────────────


def _collection(sampler, device, shipment, sample, **overrides):
    return {
        "actor": sampler,
        "browser_id": device.browser_id,
        "submission_id": shipment.pk,
        "sample_id": sample.pk,
        "expected_revision": current(shipment),
        "collected_at": COLLECTED,
        "collector_name": sample.collector_name,
        "collection_location": sample.collection_location,
        "time_zone": "America/Chicago",
        **overrides,
    }


@pytest.fixture
def planned(lab):
    sampler = lab["a"]["user"]
    shipment = draft(lab)
    sample = add_sample(lab, shipment, collected_at=None)
    device = field_devices.register_device(actor=sampler, browser_id=uuid4(), name="Tablet")
    return sampler, device, shipment, sample


def field_data():
    return {
        "readings": [reading("ph", "7.2500"), reading("temperature", "11.5", "°C", minutes=30)],
        "preservation": steps(filtered=at(9), added=at(31), preservative="HNO3 to pH < 2"),
    }


def test_readings_travel_with_the_collection_and_keep_the_sampler_warnings(planned):
    sampler, device, shipment, sample = planned
    delivery = uuid4()
    outcome = field_devices.deliver_collection(
        **_collection(sampler, device, shipment, sample, delivery_id=delivery),
        field_data=field_data(),
    )
    assert outcome == "recorded"
    event = FieldCollectionDelivery.objects.get(delivery_id=delivery).event
    stored = event.after["field_data"]
    assert [r["value"] for r in stored["readings"]] == ["7.2500", "11.5"]
    assert stored["preservation"]["preservative"] == "HNO3 to pH < 2"
    assert [w["step"] for w in stored["warnings"]] == ["temperature", "preservation"]
    assert event.after["collection_type"] == "grab"
    # Nothing becomes a laboratory result or a received sample.
    assert not Result.objects.exists()
    assert not Sample.objects.exists()


def test_a_collection_without_field_data_stores_none(planned):
    sampler, device, shipment, sample = planned
    field_devices.deliver_collection(
        **_collection(sampler, device, shipment, sample, delivery_id=uuid4())
    )
    assert "field_data" not in AuditEvent.objects.get(action="submission.sample_collected").after


def test_retry_is_stored_once_and_a_different_record_reusing_the_identifier_conflicts(planned):
    sampler, device, shipment, sample = planned
    delivery = uuid4()
    first = _collection(sampler, device, shipment, sample, delivery_id=delivery)
    assert field_devices.deliver_collection(**first, field_data=field_data()) == "recorded"
    # The same readings, typed with different spacing and in another instant notation.
    spelled = field_data()
    spelled["readings"][0]["value"] = " 7.2500"
    spelled["readings"][0]["measured_at"] = (
        (COLLECTED + timedelta(minutes=5)).astimezone(UTC).isoformat()
    )
    spelled["readings"].reverse()
    assert field_devices.deliver_collection(**first, field_data=spelled) == "replayed"
    events = AuditEvent.objects.filter(action="submission.sample_collected")
    assert events.count() == 1

    for changed in (
        {**field_data(), "readings": [reading("ph", "7.25")]},
        {**field_data(), "preservation": steps(filtered=at(9))},
        None,
    ):
        assert field_devices.deliver_collection(**first, field_data=changed) == "conflict"
        # Repeating the same refused attempt does not append another conflict.
        assert field_devices.deliver_collection(**first, field_data=changed) == "conflict"
    conflicts = AuditEvent.objects.filter(action=field_devices.COLLECTION_DELIVERY_CONFLICT)
    assert conflicts.count() == 3
    assert all("field_data" in conflict.before for conflict in conflicts)
    assert events.count() == 1
    original = events.get().after["field_data"]
    assert original["readings"][0]["value"] == "7.2500"


def test_a_retry_that_adds_readings_to_a_collection_without_any_conflicts(planned):
    sampler, device, shipment, sample = planned
    first = _collection(sampler, device, shipment, sample, delivery_id=uuid4())
    assert field_devices.deliver_collection(**first) == "recorded"
    assert field_devices.deliver_collection(**first, field_data=field_data()) == "conflict"
    conflict = AuditEvent.objects.get(action=field_devices.COLLECTION_DELIVERY_CONFLICT)
    assert "field_data" not in conflict.before
    assert conflict.after["field_data"]["readings"][0]["parameter"] == "ph"


def test_field_data_is_frozen_after_delivery_and_in_the_submitted_version(planned, lab):
    sampler, device, shipment, sample = planned
    field_devices.deliver_collection(
        **_collection(sampler, device, shipment, sample, delivery_id=uuid4()),
        field_data=field_data(),
    )
    with pytest.raises(ValidationError, match="no longer awaiting"):
        field_devices.record_collection(
            **_collection(sampler, device, shipment, sample, expected_revision=current(shipment)),
            field_data={"readings": [reading("ph", "9.99")]},
        )
    submit(lab, shipment)
    frozen = shipment.snapshots.get().data["samples"][0]["field_data"]
    assert [(r["label"], r["value"], r["unit"]) for r in frozen["readings"]] == [
        ("pH", "7.2500", "pH units"),
        ("Temperature", "11.5", "°C"),
    ]
    assert frozen["readings"][0]["measured_at"]["display"] == "2026-03-01 09:05 UTC-06:00"
    assert frozen["preservation"]["filtered_at"]["display"] == "2026-03-01 09:09 UTC-06:00"
    assert [w["step"] for w in frozen["warnings"]] == ["temperature", "preservation"]
    assert not any(w["text"] == "" for w in frozen["warnings"])
    event = AuditEvent.objects.get(action="submission.sample_collected")
    assert event.after["field_data"]["readings"][0]["value"] == "7.2500"


def _correct_collection_time(sampler, shipment, sample, minutes=-1):
    sample.refresh_from_db()
    return submissions.save_sample(
        actor=sampler,
        submission_id=shipment.pk,
        expected_revision=current(shipment),
        sample_id=sample.pk,
        tests=list(sample.tests.all()),
        containers=[
            {"description": c.description, "preservation": c.preservation, "quantity": c.quantity}
            for c in sample.containers.all()
        ],
        matrix=sample.matrix,
        client_sample_id=sample.client_sample_id,
        collection_type="grab",
        collected_at=COLLECTED + timedelta(minutes=minutes),
        collector_name=sample.collector_name,
        collection_location=sample.collection_location,
    )


def test_a_corrected_collection_time_keeps_the_observations_and_says_so(planned, lab):
    sampler, device, shipment, sample = planned
    field_devices.deliver_collection(
        **_collection(sampler, device, shipment, sample, delivery_id=uuid4()),
        field_data=field_data(),
    )
    _correct_collection_time(sampler, shipment, sample)
    submit(lab, shipment)
    frozen = shipment.snapshots.get().data["samples"][0]
    kept = frozen["field_data"]
    assert [r["value"] for r in kept["readings"]] == ["7.2500", "11.5"]
    assert kept["preservation"]["preservative"] == "HNO3 to pH < 2"
    # The warnings are the original ones, shown in the zone the sampler used.
    assert [w["step"] for w in kept["warnings"]] == ["temperature", "preservation"]
    assert kept["readings"][0]["measured_at"]["display"] == "2026-03-01 09:05 UTC-06:00"
    original = kept["collection_corrected"]["original_collected_at"]
    assert original["display"] == "2026-03-01 09:00 UTC-06:00"
    # The collected time shown for the sample is the corrected one, and the event is unchanged.
    assert frozen["collected_at"]["iso"].startswith("2026-03-01T09:59:00")
    event = AuditEvent.objects.get(action="submission.sample_collected")
    assert event.after["collected_at"] == COLLECTED.isoformat()
    assert "collection_corrected" not in event.after["field_data"]


def test_an_uncorrected_collection_has_no_correction_notice(planned, lab):
    sampler, device, shipment, sample = planned
    field_devices.deliver_collection(
        **_collection(sampler, device, shipment, sample, delivery_id=uuid4()),
        field_data=field_data(),
    )
    submit(lab, shipment)
    assert "collection_corrected" not in shipment.snapshots.get().data["samples"][0]["field_data"]


def test_the_correction_is_stated_on_review_receipt_and_the_custody_sheet(client, lab, planned):
    from django.template.loader import render_to_string

    sampler, device, shipment, sample = planned
    field_devices.deliver_collection(
        **_collection(sampler, device, shipment, sample, delivery_id=uuid4()),
        field_data=field_data(),
    )
    _correct_collection_time(sampler, shipment, sample)
    submit(lab, shipment)
    submissions.accept_submission(actor=lab["pm"], submission_id=shipment.pk, snapshot_number=1)
    note = "The collection time was corrected after these were recorded."
    client.force_login(lab["custodian"])
    expected = shipment.samples.get()
    receive = client.get(reverse("commercial:submission-receive", args=[shipment.pk, expected.pk]))
    page = receive.content.decode()
    assert note in page
    assert "2026-03-01 09:00 UTC-06:00" in page
    assert "evaluated against that original time" in page
    data = shipment.snapshots.get().data
    html = render_to_string(
        "commercial/pdf/custody_sheet.html",
        {
            "declaration": data,
            "coc_reference": data["coc_reference"],
            "samples": [
                {
                    **row,
                    "collection_started_at": None,
                    "collected_at": row["collected_at"]["iso"],
                    "test_labels": [],
                }
                for row in data["samples"]
            ],
            "version": 1,
            "submitted_at": "2026-03-01 15:00:00+00:00",
            "draft": False,
        },
    )
    assert note in html and "2026-03-01 09:00 UTC-06:00" in html


# ── The collection page, client boundaries and registration ───────────────────────────────────


def _posted(sample, **values):
    entry = _saved_entry(sample, include_fields=True)
    entry["fields"].update({key: str(value) for key, value in values.items()})
    return entry, entry["fields"]


READING_FIELDS = {
    "reading_ph_value": "7.21",
    "reading_ph_unit": "pH units",
    "reading_ph_measured_at": "2025-01-06 09:20",
    "reading_ph_instrument": "Meter 14",
}


def test_the_form_records_readings_and_shows_the_warning_to_the_sampler(client, lab):
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Pending grab")
    sample.tests.add(lab["tests"]["lead"])
    device = _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    scope = client.get(path).context["field_scope"]
    entry, fields = _posted(sample, **READING_FIELDS, preservation_filtered_at="2025-01-06 09:31")
    headers = {SCOPE_HEADER: scope, "X-VR-Form": "1"}

    posted = client.post(path, {**fields, "field_scope": scope}, follow=True)
    assert posted.redirect_chain
    messages = [str(m) for m in posted.context["messages"]]
    assert "Collection recorded." in messages
    assert any("Field filtration was recorded 16 min after collection" in m for m in messages)
    receipt = FieldCollectionDelivery.objects.get(device=device, delivery_id=fields["delivery_id"])
    stored = receipt.event.after["field_data"]
    assert stored["readings"][0] == {
        "parameter": "ph",
        "value": "7.21",
        "unit": "pH units",
        "measured_at": "2025-01-06T09:20:00+00:00",
        "instrument": "Meter 14",
    }
    assert stored["preservation"]["filtered_at"] == "2025-01-06T09:31:00+00:00"
    assert [w["step"] for w in stored["warnings"]] == ["filtration"]

    # Delivered again from the saved copy: acknowledged, stored once.
    replay = client.post(path, fields, headers=headers)
    assert replay[RECORDED_HEADER] == fields["delivery_id"]
    different = {**fields, "reading_ph_value": "7.31"}
    assert RECORDED_HEADER not in client.post(path, different, headers=headers)
    assert [
        e["state"]
        for e in _check_saved(client, scope, entry, {**entry, "fields": different}).json()[
            "entries"
        ]
    ] in (["blocked", "blocked"], ["recorded", "blocked"])
    assert AuditEvent.objects.filter(action="submission.sample_collected").count() == 1


def test_errors_show_inline_beside_the_reading_and_keep_what_was_typed(client, lab):
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Pending grab")
    sample.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    scope = client.get(path).context["field_scope"]
    _, fields = _posted(
        sample,
        **{**READING_FIELDS, "reading_ph_value": "seven"},
        reading_conductivity_value="450",
        reading_conductivity_unit="",
        preservation_added="HNO3",
    )
    response = client.post(path, fields, headers={SCOPE_HEADER: scope, "X-VR-Form": "1"})
    assert response.status_code == 200
    form = response.context["form"]
    assert "reading_ph_value" in form.errors
    assert "reading_conductivity_measured_at" in form.errors
    assert "reading_conductivity_unit" in form.errors
    assert "preservation_added_at" in form.errors
    assert form["reading_ph_value"].value() == "seven"
    assert form["reading_ph_instrument"].value() == "Meter 14"
    assert form["preservation_added"].value() == "HNO3"
    assert response.context["form"].field_data_open
    assert b"data-field-data" in response.content
    assert not FieldCollectionDelivery.objects.exists()


def test_a_skipped_local_time_and_a_repeated_one_are_handled_for_a_reading(client, lab):
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Pending grab")
    sample.tests.add(lab["tests"]["lead"])
    device = _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    scope = client.get(path).context["field_scope"]
    headers = {SCOPE_HEADER: scope, "X-VR-Form": "1"}
    base = {"time_zone": "America/Chicago", "collected_at": "2026-11-01 01:55"}
    # 01:55 occurs twice on 2026-11-01. The sampler chose the first (CDT) occurrence.
    _, fields = _posted(
        sample,
        **base,
        collected_at_occurrence="America/Chicago 2026-11-01T06:55:00+00:00",
        reading_ph_value="7.2",
        reading_ph_unit="pH units",
        reading_ph_measured_at="2026-11-01 01:05",
    )
    needs_choice = client.post(path, fields, headers=headers)
    assert "reading_ph_measured_at_occurrence" in needs_choice.context["form"].fields
    assert "reading_ph_measured_at_occurrence" in needs_choice.context["form"].errors
    second = {
        **fields,
        "reading_ph_measured_at_occurrence": "America/Chicago 2026-11-01T07:05:00+00:00",
    }
    assert client.post(path, second, headers=headers)[RECORDED_HEADER] == fields["delivery_id"]
    stored = FieldCollectionDelivery.objects.get(device=device).event.after["field_data"]
    # 01:05 CST is 10 real minutes after 01:55 CDT, although the wall clock went back.
    assert stored["readings"][0]["measured_at"] == "2026-11-01T07:05:00+00:00"
    assert "warnings" not in stored


def test_a_skipped_clock_time_is_refused_for_a_reading(client, lab):
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Pending grab")
    sample.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    scope = client.get(path).context["field_scope"]
    _, fields = _posted(
        sample,
        time_zone="America/Chicago",
        collected_at="2026-03-08 01:55",
        reading_ph_value="7.2",
        reading_ph_unit="pH units",
        reading_ph_measured_at="2026-03-08 02:30",
    )
    response = client.post(path, fields, headers={SCOPE_HEADER: scope, "X-VR-Form": "1"})
    assert response.status_code == 200
    assert "Enter the actual time." in response.context["form"].errors["reading_ph_measured_at"][0]


def test_another_client_cannot_record_or_read_readings_and_a_revoked_browser_is_refused(
    client, lab
):
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Pending grab")
    sample.tests.add(lab["tests"]["lead"])
    device = _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    scope = client.get(path).context["field_scope"]
    _, fields = _posted(sample, **READING_FIELDS)

    other = _register_browser(client, lab["b"]["user"])
    assert other.client_id == lab["b"]["client"].pk
    foreign = client.post(path, fields, headers={SCOPE_HEADER: scope, "X-VR-Form": "1"})
    assert foreign.status_code in (403, 404)
    assert client.get(path).status_code == 404
    assert not AuditEvent.objects.filter(action="submission.sample_collected").exists()

    client.force_login(lab["a"]["user"])
    field_devices.revoke_device(
        actor=make_user("field-revoker", "custodian"), pk=device.pk, reason="Retired"
    )
    refused = client.post(path, fields, headers={SCOPE_HEADER: scope, "X-VR-Form": "1"})
    assert refused.status_code in (302, 403)
    assert not FieldCollectionDelivery.objects.exists()


def test_saved_copy_status_check_accepts_the_reading_fields_and_rejects_unknown_ones(client, lab):
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Pending grab")
    sample.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    scope = client.get(_collection_form_path(sample)).context["field_scope"]
    entry, fields = _posted(sample, **READING_FIELDS)
    ok = _check_saved(client, scope, {**entry, "fields": fields})
    assert ok.status_code == 200 and ok.json()["entries"][0]["state"] == "open"
    bad = _check_saved(
        client, scope, {**entry, "fields": {**fields, "reading_salinity_value": "1"}}
    )
    assert bad.status_code == 400


# ── Where the laboratory sees them ────────────────────────────────────────────────────────────


def _accepted_with_readings(lab):
    sampler = lab["a"]["user"]
    shipment = draft(lab)
    sample = add_sample(lab, shipment, collected_at=None)
    device = field_devices.register_device(actor=sampler, browser_id=uuid4(), name="Tablet")
    field_devices.deliver_collection(
        **_collection(sampler, device, shipment, sample, delivery_id=uuid4()),
        field_data=field_data(),
    )
    submit(lab, shipment)
    submissions.accept_submission(actor=lab["pm"], submission_id=shipment.pk, snapshot_number=1)
    return shipment, sample


def test_staff_see_the_sampler_field_data_in_history_receipt_and_declared_samples(client, lab):
    shipment, sample = _accepted_with_readings(lab)
    client.force_login(lab["custodian"])

    detail = client.get(
        reverse("commercial:submission-detail", args=[shipment.pk])
    ).content.decode()
    assert "Sampler’s field data" in detail
    history = detail.split("Submission sample collected", 1)[1].split("Submission submitted", 1)[0]
    assert "pH <strong>7.2500</strong> pH units" in history
    assert "Temperature <strong>11.5</strong> °C" in history
    assert "HNO3 to pH &lt; 2 added" in history
    assert "Recorded more than 15 minutes after collection" in history
    assert "not laboratory results" in history

    receive = client.get(reverse("commercial:submission-receive", args=[shipment.pk, sample.pk]))
    assert receive.status_code == 200
    page = receive.content.decode()
    assert "Sampler’s field data" in page
    assert "pH <strong>7.2500</strong> pH units" in page
    assert "not copied into results" in page
    assert receive.context["field_data"]["readings"][0]["value"] == "7.2500"


def test_a_refused_retry_shows_the_two_sets_of_readings_to_staff(client, lab):
    sampler = lab["a"]["user"]
    shipment = draft(lab)
    sample = add_sample(lab, shipment, collected_at=None)
    device = field_devices.register_device(actor=sampler, browser_id=uuid4(), name="Tablet")
    first = _collection(sampler, device, shipment, sample, delivery_id=uuid4())
    field_devices.deliver_collection(**first, field_data=field_data())
    submit(lab, shipment)
    changed = {"readings": [reading("ph", "6.80")]}
    assert field_devices.deliver_collection(**first, field_data=changed) == "conflict"
    client.force_login(lab["custodian"])
    text = client.get(reverse("commercial:submission-detail", args=[shipment.pk])).content.decode()
    conflict = text.split("Field collection retry refused", 1)[1].split("</li>", 1)[0]
    assert "Field readings and preservation" in conflict
    assert "pH 7.2500" in conflict and "pH 6.80" in conflict


def test_the_client_sees_their_own_readings_before_sending_and_not_another_clients(client, lab):
    sampler = lab["a"]["user"]
    shipment = draft(lab)
    sample = add_sample(lab, shipment, collected_at=None)
    device = field_devices.register_device(actor=sampler, browser_id=uuid4(), name="Tablet")
    field_devices.deliver_collection(
        **_collection(sampler, device, shipment, sample, delivery_id=uuid4()),
        field_data=field_data(),
    )
    data = submissions.declaration_data(shipment)
    assert data["samples"][0]["field_data"]["readings"][0]["value"] == "7.2500"

    client.force_login(sampler)
    registered = _register_browser(client, sampler)
    assert registered.pk == device.pk or registered.owner_id == sampler.pk
    review = client.get(reverse("field:review-shipment", args=[shipment.pk]))
    assert review.status_code == 200
    assert "pH <strong>7.2500</strong> pH units" in review.content.decode()

    client.force_login(lab["b"]["user"])
    assert client.get(reverse("field:review-shipment", args=[shipment.pk])).status_code != 200


def test_the_custody_sheet_prints_the_field_data_as_the_samplers(lab):
    from django.template.loader import render_to_string

    shipment, _ = _accepted_with_readings(lab)
    data = shipment.snapshots.get().data
    html = render_to_string(
        "commercial/pdf/custody_sheet.html",
        {
            "declaration": data,
            "coc_reference": data["coc_reference"],
            "samples": [
                {
                    **sample,
                    "collection_started_at": None,
                    "collected_at": sample["collected_at"]["iso"],
                    "test_labels": [],
                }
                for sample in data["samples"]
            ],
            "version": 1,
            "submitted_at": "2026-03-01 15:00:00+00:00",
            "draft": False,
        },
    )
    assert "field data, not laboratory results" in html
    assert "7.2500 pH units, measured 2026-03-01 09:05 UTC-06:00, instrument Meter 14" in html
    assert "HNO3 to pH &lt; 2, 2026-03-01 09:31 UTC-06:00" in html
    assert "Warning: Temperature was recorded 30 min after collection." in html


def test_the_collection_form_offers_the_readings_as_an_optional_section(client, lab):
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Pending grab")
    sample.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    response = client.get(_collection_form_path(sample), headers={"X-VR-Form": "1"})
    page = response.content.decode()
    assert "Field readings and preservation (optional)" in page
    for parameter in field_readings.PARAMETERS:
        assert f'name="reading_{parameter.key}_value"' in page
        for unit in parameter.units:
            assert f">{unit}</option>" in page or f'value="{unit}"' in page
    # The instrument is free text: equipment records are not offered to a client sampler.
    form = response.context["form"]
    assert type(form.fields["reading_ph_instrument"]).__name__ == "CharField"
    # Only the steps Table II watches carry a warning notice, and the sentence comes from Django.
    assert page.count("data-field-time-warning-for") == 6
    assert (
        "For an analysis under 40 CFR 136.3, Table II lists Hydrogen ion (pH) as analyze "
        "within 15 minutes. Disregard this if it does not apply to your work."
    ) in page
    # A composite reads its own sentence, so the page script needs both.
    composite = field_readings.rule_text("filtration", "composite").replace("'", "&#x27;")
    assert f'data-rule-composite="{composite}"' in page
    assert response.context["form"].field_data_open is False


def test_the_offline_script_mirrors_the_server_parameters():
    from pathlib import Path

    script = Path("static/js/field-collections.js").read_text()
    for parameter in field_readings.PARAMETERS:
        assert f'key: "{parameter.key}", label: "{parameter.label}"' in script
    assert "`${label} time measured`" in script
    for name in ("preservation_filtered_at", "preservation_added_at"):
        assert f'{name}: "{field_readings.TIME_FIELDS[name]}"' in script


def test_the_plan_revision_is_required_with_readings_and_a_stale_one_records_nothing(
    client, lab, planned
):
    sampler, device, shipment, sample = planned
    values = _collection(sampler, device, shipment, sample)
    del values["expected_revision"]
    with pytest.raises(TypeError):
        field_devices.record_collection(**values, field_data=field_data())
    stale = _collection(sampler, device, shipment, sample, expected_revision=0)
    with pytest.raises(ValidationError):
        field_devices.record_collection(**stale, field_data=field_data())
    stale = _collection(sampler, device, shipment, sample, expected_revision="3")
    with pytest.raises(ValidationError, match="whole-number"):
        field_devices.record_collection(**stale, field_data=field_data())
    assert not AuditEvent.objects.filter(action="submission.sample_collected").exists()
    sample.refresh_from_db()
    assert sample.collected_at is None


def test_the_form_refuses_a_post_without_the_plan_revision_and_keeps_the_readings(client, lab):
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Pending grab")
    sample.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    scope = client.get(path).context["field_scope"]
    _, fields = _posted(sample, **READING_FIELDS)
    del fields["expected_revision"]
    response = client.post(path, fields, headers={SCOPE_HEADER: scope, "X-VR-Form": "1"})
    assert response.status_code == 200
    assert "expected_revision" in response.context["form"].errors
    assert response.context["form"]["reading_ph_value"].value() == "7.21"
    assert not FieldCollectionDelivery.objects.exists()


# ── Review round 1 ────────────────────────────────────────────────────────────────────────────


def test_a_subset_of_a_refused_payload_is_a_distinct_refusal_kept_once(planned):
    sampler, device, shipment, sample = planned
    first = _collection(sampler, device, shipment, sample, delivery_id=uuid4())
    original = {"readings": [reading("ph"), reading("temperature", "11.5", "°C")]}
    assert field_devices.deliver_collection(**first, field_data=original) == "recorded"
    superset = {
        "readings": [
            reading("ph", "7.3"),
            reading("temperature", "11.5", "°C"),
            reading("conductivity", "450", "µS/cm"),
        ]
    }
    subset = {"readings": [reading("ph", "7.3"), reading("conductivity", "450", "µS/cm")]}
    for _ in range(2):
        assert field_devices.deliver_collection(**first, field_data=superset) == "conflict"
        assert field_devices.deliver_collection(**first, field_data=subset) == "conflict"
    conflicts = AuditEvent.objects.filter(action=field_devices.COLLECTION_DELIVERY_CONFLICT)
    assert sorted(len(c.after["field_data"]["readings"]) for c in conflicts) == [2, 3]
    # The exact original still confirms, and a refusal without any field data is its own record.
    assert field_devices.deliver_collection(**first, field_data=original) == "replayed"
    assert field_devices.deliver_collection(**first) == "conflict"
    assert field_devices.deliver_collection(**first) == "conflict"
    assert AuditEvent.objects.filter(action=field_devices.COLLECTION_DELIVERY_CONFLICT).count() == 3


def _bound_form(sample, typed, key, *, filled):
    """The real server form, bound to what a sampler's browser posts for one reading value."""
    fields = _saved_entry(sample, include_fields=True)["fields"]
    fields[f"reading_{key}_value"] = typed
    if filled:  # a unit and a time make the reading one the sampler meant to record
        unit = field_readings.BY_KEY[key].units[0]
        fields[f"reading_{key}_unit"] = unit
        fields[f"reading_{key}_measured_at"] = "2025-01-06 09:20"
    return FieldSampleCollectionForm(fields, sample=sample, submission=sample.submission)


@pytest.mark.parametrize(("typed", "key", "outcome"), READING_VALUE_CASES)
def test_reading_value_parity_table(lab, typed, key, outcome):
    """The same table is run against the offline form in the readings browser journey."""
    assert field_readings.value_outcome(typed, key) == outcome
    prepared = typed.strip(" \t")
    assert field_readings.prepare_text(typed) == prepared
    problem = field_readings.value_problem(prepared, key) if prepared else None

    # The service: what a delivered value becomes.
    unit = field_readings.BY_KEY[key].units[0]
    row = {**reading(key, typed, unit)}
    if outcome in ("saved", "none"):
        if outcome == "saved":
            stored = field_readings.canonical({"readings": [row]})["readings"][0]
            assert stored["value"] == expected_text(typed)  # kept exactly as typed
    else:
        assert problem and problem[0] == outcome
        with pytest.raises(ValidationError) as caught:
            field_readings.canonical({"readings": [row]})
        assert caught.value.message_dict[f"reading_{key}_value"] == [problem[1]]

    # The real form: the whole path from the posted text to the value that would be recorded.
    submission = _submission(lab["a"], "SUB-PARITY", "COC-PARITY")
    sample = _sample(submission, "Parity sample")
    form = _bound_form(sample, typed, key, filled=outcome != "none")
    if outcome == "saved":
        assert form.is_valid(), form.errors
        assert form.cleaned_data["field_data"]["readings"][0]["value"] == expected_text(typed)
    elif outcome == "none":
        assert form.is_valid(), form.errors
        assert form.cleaned_data["field_data"] is None
    else:
        assert not form.is_valid()
        assert form.errors[f"reading_{key}_value"] == [problem[1]]


def test_a_value_of_only_a_no_break_space_is_an_error_online_not_a_missing_reading(client, lab):
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Pending grab")
    sample.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    scope = client.get(path).context["field_scope"]
    headers = {SCOPE_HEADER: scope, "X-VR-Form": "1"}
    _, fields = _posted(sample, reading_ph_value="\u00a0")
    refused = client.post(path, fields, headers=headers)
    assert refused.status_code == 200
    assert refused.context["form"].errors["reading_ph_value"] == [field_readings.FORMAT_MESSAGE]
    assert not AuditEvent.objects.filter(action="submission.sample_collected").exists()
    # Spaces alone are no reading: the collection is recorded without field data.
    _, fields = _posted(sample, reading_ph_value="   ")
    recorded = client.post(path, fields, headers=headers)
    assert recorded[RECORDED_HEADER] == fields["delivery_id"]
    assert "field_data" not in AuditEvent.objects.get(action="submission.sample_collected").after


def test_instrument_and_preservative_use_the_same_preparation(lab):
    nbsp = "\u00a0"
    kept = field_readings.canonical(
        {
            "readings": [{**reading("ph"), "instrument": f" \tMeter 14{nbsp}\t "}],
            "preservation": steps(added=at(5), preservative=f"\t HNO3{nbsp} "),
        }
    )
    assert kept["readings"][0]["instrument"] == f"Meter 14{nbsp}"
    assert kept["preservation"]["preservative"] == f"HNO3{nbsp}"
    # A no-break space is not trimmed, so it counts as what was added; spaces alone do not.
    only_nbsp = field_readings.canonical({"preservation": steps(added=at(5), preservative=nbsp)})
    assert only_nbsp["preservation"]["preservative"] == nbsp
    with pytest.raises(ValidationError) as caught:
        field_readings.canonical({"preservation": steps(added=at(5), preservative="  \t ")})
    assert "preservation_added" in caught.value.message_dict
    long = "x" * 120
    assert field_readings.canonical({"readings": [{**reading("ph"), "instrument": f" {long} "}]})
    with pytest.raises(ValidationError):
        field_readings.canonical({"readings": [{**reading("ph"), "instrument": f" {long}x "}]})


@pytest.mark.parametrize("typed", ["0e-999999999999999999999999999999999999", "٧.٢٥٠٠", "1e3"])
def test_the_form_reports_an_exponent_or_non_ascii_digit_beside_the_reading(client, lab, typed):
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Pending grab")
    sample.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    scope = client.get(path).context["field_scope"]
    _, fields = _posted(sample, **{**READING_FIELDS, "reading_ph_value": typed})
    response = client.post(path, fields, headers={SCOPE_HEADER: scope, "X-VR-Form": "1"})
    assert response.status_code == 200
    assert "reading_ph_value" in response.context["form"].errors
    assert response.context["form"]["reading_ph_value"].value() == typed
    assert response.context["form"].errors["reading_ph_value"] == [field_readings.FORMAT_MESSAGE]


def test_only_the_basis_table_ii_supports_is_asserted_and_stays_conditional():
    grab = field_readings.warning_text("filtration", 20 * 60, collection_type="grab")
    composite = field_readings.warning_text("filtration", 20 * 60, collection_type="composite")
    assert "If this filtration was for dissolved metals or orthophosphate" in grab
    assert "footnotes 7 and 24" in grab and "of collection" in grab
    assert "automated sampler" in composite and "footnote 7" in composite
    assert "orthophosphate" not in composite
    assert "after the end of collection" in composite
    for text in (grab, composite):
        assert "Disregard this for any other analysis." in text
    preserve = field_readings.warning_text("preservation", 20 * 60, collection_type="grab")
    assert preserve.startswith("Preservative addition was recorded 20 min after collection.")
    assert "If this was preservation of a grab sample" in preserve
    assert "except where Table II or the method for the parameter says otherwise" in preserve
    reading_text = field_readings.warning_text("ph", 20 * 60, collection_type="grab")
    assert "For an analysis under 40 CFR 136.3" in reading_text
    assert "Disregard this if it does not apply to your work." in reading_text
    # The stored evidence uses the same sentence.
    stored = stored_warnings({"preservation": steps(filtered=at(20))}, "composite")
    assert stored[0]["text"] == composite


def test_instrument_and_preservative_accept_any_padding_and_limit_the_prepared_text():
    instrument = " " * 500 + "Meter 14" + "\t" * 500
    kept = field_readings.canonical({"readings": [{**reading("ph"), "instrument": instrument}]})
    assert kept["readings"][0]["instrument"] == "Meter 14"
    padded = " " * 500 + "HNO3" + " " * 500
    stored = field_readings.canonical({"preservation": steps(added=at(5), preservative=padded)})
    assert stored["preservation"]["preservative"] == "HNO3"
    long = "x" * 160
    padded_long = f"{' ' * 500}{long}{' ' * 500}"
    assert field_readings.canonical({"preservation": steps(added=at(5), preservative=padded_long)})
    with pytest.raises(ValidationError) as caught:
        field_readings.canonical(
            {"preservation": steps(added=at(5), preservative=f"{padded_long}x")}
        )
    assert "preservation_added" in caught.value.message_dict


@pytest.mark.parametrize(("typed", "key", "outcome"), READING_VALUE_CASES)
@pytest.mark.parametrize(
    "prepared_by_dialog", [False, True], ids=["as-typed", "as-the-dialog-posts"]
)
def test_reading_value_parity_table_through_the_connected_collection_post(
    client, lab, typed, key, outcome, prepared_by_dialog
):
    """The third entry path: what the connected dialog posts to the collection view. The dialog
    prepares the value before posting and the view prepares it again, so both match the table."""
    submission = _submission(lab["a"], "SUB-CONNECTED", "COC-CONNECTED")
    sample = _sample(submission, "Connected sample")
    sample.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    path = _collection_form_path(sample)
    scope = client.get(path).context["field_scope"]
    headers = {SCOPE_HEADER: scope, "X-VR-Form": "1"}
    values = {f"reading_{key}_value": typed.strip(" \t") if prepared_by_dialog else typed}
    if outcome != "none":
        values |= {
            f"reading_{key}_unit": field_readings.BY_KEY[key].units[0],
            f"reading_{key}_measured_at": "2025-01-06 09:20",
        }
    _, fields = _posted(sample, **values)
    response = client.post(path, fields, headers=headers)
    events = AuditEvent.objects.filter(action="submission.sample_collected")
    if outcome == "saved":
        assert response[RECORDED_HEADER] == fields["delivery_id"]
        [stored] = events.get().after["field_data"]["readings"]
        assert stored["value"] == expected_text(typed)
    elif outcome == "none":
        assert response[RECORDED_HEADER] == fields["delivery_id"]
        assert "field_data" not in events.get().after
    else:
        problem = field_readings.value_problem(typed.strip(" \t"), key)
        assert response.status_code == 200
        assert response.context["form"].errors[f"reading_{key}_value"] == [problem[1]]
        assert not events.exists()


def test_the_text_controls_have_no_maxlength_so_a_browser_never_shortens_the_text(client, lab):
    submission = _submission(lab["a"], "SUB-001", "COC-001")
    sample = _sample(submission, "Pending grab")
    sample.tests.add(lab["tests"]["lead"])
    _register_browser(client, lab["a"]["user"])
    page = client.get(_collection_form_path(sample), headers={"X-VR-Form": "1"}).content.decode()

    def control(name):
        head = page.split(f'name="{name}"', 1)
        assert len(head) == 2, name
        return head[0].rsplit("<input", 1)[1] + head[1].split(">", 1)[0]

    names = [
        f"reading_{parameter.key}_{part}"
        for parameter in field_readings.PARAMETERS
        for part in ("value", "instrument")
    ]
    for name in [*names, "preservation_added"]:
        assert "maxlength" not in control(name).lower(), name
