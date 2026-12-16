from datetime import UTC, datetime
from uuid import uuid4

import pytest
from django.urls import reverse
from django.utils import timezone

from commercial import field_devices
from core.models import AuditEvent

from .test_submission_collection_times import POSITION
from .test_submissions import add_sample, current, draft, submit

pytestmark = pytest.mark.django_db


def test_intake_sees_the_registration_that_submitted_the_version(client, lab):
    shipment = draft(lab)
    add_sample(lab, shipment)
    actor = lab["a"]["user"]
    device = field_devices.register_device(
        actor=actor, browser_id=uuid4(), name="Field tablet <west>"
    )
    field_devices.submit_field_shipment(
        actor=actor,
        browser_id=device.browser_id,
        submission_id=shipment.pk,
        expected_revision=current(shipment),
    )

    client.force_login(lab["custodian"])
    response = client.get(reverse("commercial:submission-detail", args=[shipment.pk]))
    assert response.status_code == 200
    assert b"Version 1 submitted from field device Field tablet &lt;west&gt;" in response.content


@pytest.mark.parametrize("zone_only", [False, True])
def test_staff_compares_a_refused_retry_after_submission(client, lab, zone_only):
    shipment = draft(lab)
    sample = add_sample(lab, shipment, collected_at=None)
    sampler = lab["a"]["user"]
    device = field_devices.register_device(actor=sampler, browser_id=uuid4(), name="Field tablet")
    original = {
        "actor": sampler,
        "browser_id": device.browser_id,
        "delivery_id": uuid4(),
        "submission_id": shipment.pk,
        "sample_id": sample.pk,
        "expected_revision": current(shipment),
        "collected_at": datetime(2025, 1, 6, 15, tzinfo=UTC),
        "time_zone": "America/New_York",
        "collector_name": "River crew",
        "collection_location": "South port",
    }
    assert field_devices.deliver_collection(**original) == "recorded"
    refused = {**original, "time_zone": "America/Detroit"}
    if not zone_only:
        refused.update(
            collected_at=datetime(2025, 1, 6, 16, tzinfo=UTC), collection_location="North <port>"
        )
    assert field_devices.deliver_collection(**refused) == "conflict"
    staff_url = reverse("commercial:submission-detail", args=[shipment.pk])
    client.force_login(lab["custodian"])
    assert client.get(staff_url).status_code == 404

    submit(lab, shipment)
    response = client.get(staff_url)
    assert response.status_code == 200
    text = response.content.decode()
    assert f"{sample.client_sample_id} · Collection time zone · America/New_York" in text
    collection = text.split("Submission sample collected", 1)[1].split("</li>", 1)[0]
    assert "Field delivery clock comparison unavailable." in collection
    assert "Collection device clock check" not in collection
    assert "Device dispatch" not in collection and "Server receipt (UTC)" not in collection
    history = text.split("Field collection retry refused", 1)[1].split("</li>", 1)[0]
    for value in (
        "Originally recorded",
        "Refused retry",
        sample.client_sample_id,
        "Collection time zone",
        "America/New_York",
        "America/Detroit",
        # Readable UTC instants, not raw ISO text.
        "2025-01-06 15:00 UTC",
    ):
        assert value in history
    if zone_only:
        assert history.count("2025-01-06 15:00 UTC") == 2
        assert "South port" not in history
    else:
        assert "2025-01-06 16:00 UTC" in history
        assert "South port" in history and "North &lt;port&gt;" in history
    assert "Draft revision when opened" not in history and "+00:00" not in history

    client.force_login(lab["analyst"])
    assert client.get(staff_url).status_code == 403
    client.force_login(sampler)
    assert client.get(staff_url).status_code == 403
    portal = client.get(reverse("client_commercial:submission-detail", args=[shipment.pk]))
    assert portal.status_code == 200 and b"North &lt;port&gt;" not in portal.content


def test_staff_sees_position_of_record_and_different_refused_retry(client, lab):
    shipment = draft(lab)
    sample = add_sample(lab, shipment, collected_at=None)
    sampler = lab["a"]["user"]
    device = field_devices.register_device(actor=sampler, browser_id=uuid4(), name="Field tablet")
    original = {
        "actor": sampler,
        "browser_id": device.browser_id,
        "delivery_id": uuid4(),
        "submission_id": shipment.pk,
        "sample_id": sample.pk,
        "expected_revision": current(shipment),
        "collected_at": datetime(2020, 11, 1, 6, 5, tzinfo=UTC),
        "collector_name": sample.collector_name,
        "collection_location": sample.collection_location,
        "device_position": POSITION,
    }
    assert field_devices.deliver_collection(**original) == "recorded"
    submit(lab, shipment)
    assert field_devices.deliver_collection(**original) == "replayed"
    refused = {**original, "device_position": {**POSITION, "latitude": "-0.230000"}}
    assert field_devices.deliver_collection(**refused) == "conflict"

    client.force_login(lab["custodian"])
    url = reverse("commercial:submission-detail", args=[shipment.pk])
    text = client.get(url).content.decode()
    collection = text.split("Submission sample collected", 1)[1].split("</li>", 1)[0]
    assert f"Latitude {POSITION['latitude']}° · Longitude {POSITION['longitude']}°" in collection
    assert f"Reported accuracy {POSITION['accuracy_m']} m" in collection
    assert f'datetime="{POSITION["captured_at"]}">{POSITION["captured_at"]}</time>' in collection
    conflict = text.split("Field collection retry refused", 1)[1].split("</li>", 1)[0]
    assert "Device latitude (°)" in conflict
    assert POSITION["latitude"] in conflict and "-0.230000" in conflict
    assert POSITION["longitude"] not in conflict and "-0.230000" not in collection
    assert text.count("Submission sample collected") == 1


@pytest.mark.parametrize(
    (
        "offset_minutes",
        "receipt_iso",
        "difference_ms",
        "expected_dispatch",
        "expected_receipt",
        "expected_difference",
        "expected_range",
    ),
    [
        (
            345,
            "2025-01-07T00:00:00.359Z",
            -1234,
            "2025-01-07 05:44:59.125 UTC+05:45",
            "2025-01-07 00:00:00.359 UTC",
            "1,234 ms earlier than server receipt",
            "1,110 to 1,334 ms behind the laboratory server",
        ),
        (
            -210,
            "2025-01-06T23:59:57.891Z",
            1234,
            "2025-01-06 20:29:59.125 UTC-03:30",
            "2025-01-06 23:59:57.891 UTC",
            "1,234 ms later than server receipt",
            "1,134 to 1,358 ms ahead of the laboratory server",
        ),
        (
            0,
            "2025-01-06T23:59:59.125Z",
            0,
            "2025-01-06 23:59:59.125 UTC",
            "2025-01-06 23:59:59.125 UTC",
            "0 ms (same timestamp)",
            "Up to 100 ms behind or 100 ms ahead of the laboratory server",
        ),
    ],
)
def test_staff_compares_the_delivery_timestamps_in_their_recorded_zones(
    client,
    lab,
    offset_minutes,
    receipt_iso,
    difference_ms,
    expected_dispatch,
    expected_receipt,
    expected_difference,
    expected_range,
):
    shipment = draft(lab)
    sample = add_sample(lab, shipment, collected_at=None)
    sampler = lab["a"]["user"]
    device = field_devices.register_device(actor=sampler, browser_id=uuid4(), name="Field tablet")
    server_now = 1_735_200_000_125  # 2024-12-26 08:00:00.125 UTC
    sent = server_now + difference_ms
    elapsed = 24 if difference_ms else 0
    field_devices.deliver_collection(
        actor=sampler,
        browser_id=device.browser_id,
        delivery_id=uuid4(),
        submission_id=shipment.pk,
        sample_id=sample.pk,
        expected_revision=current(shipment),
        collected_at=datetime(2025, 1, 6, 15, tzinfo=UTC),
        time_zone="America/New_York",
        collector_name="River crew",
        collection_location="South port",
        delivery_clock={
            "device_sent_at": "2025-01-06T23:59:59.125Z",
            "device_utc_offset_minutes": offset_minutes,
            "server_received_at": receipt_iso,
            "difference_ms": difference_ms,
        },
        collection_clock_check={
            "server_now": server_now,
            "sent_ms": sent,
            "received_ms": sent + elapsed,
            "elapsed_ms": elapsed,
            "low_ms": difference_ms - 100,
            "high_ms": difference_ms + elapsed + 100,
        },
    )
    submit(lab, shipment)

    client.force_login(lab["custodian"])
    staff_url = reverse("commercial:submission-detail", args=[shipment.pk])
    with timezone.override("America/Los_Angeles"):
        response = client.get(staff_url)
    assert response.status_code == 200
    history = response.content.decode()
    clock = history.split("<summary>Field delivery clock comparison</summary>")[1]
    clock = clock.split("</details>", 1)[0]
    for text in (
        "Device dispatch",
        "Server receipt (UTC)",
        "Timestamp difference",
        expected_dispatch,
        expected_receipt,
        expected_difference,
        "The difference includes network travel time.",
        "Measuring device clock drift requires a separate clock check.",
        "The sampler records collection times separately.",
    ):
        assert text in clock
    check = history.split("<summary>Collection device clock check</summary>")[1]
    check = check.split("</details>", 1)[0]
    for text in (
        "Checked at (UTC)",
        'datetime="2024-12-26T08:00:00.125+00:00"',
        "2024-12-26 08:00:00.125 UTC",
        "Estimated clock difference",
        expected_range,
        "Round trip",
        "About 24 ms" if elapsed else "Below the timer’s resolution",
    ):
        assert text in check
    assert "Device dispatch" not in check

    client.force_login(sampler)
    assert client.get(staff_url).status_code == 403
    portal = client.get(reverse("client_commercial:submission-detail", args=[shipment.pk]))
    assert portal.status_code == 200
    assert b"Field delivery clock comparison" not in portal.content
    assert b"Collection device clock check" not in portal.content


@pytest.mark.parametrize("declared_zone", [None, "America/Denver"])
def test_another_shipments_collection_is_visible_only_after_it_is_sent(
    client, lab, settings, declared_zone
):
    settings.TIME_ZONE = "America/New_York"
    original_shipment = draft(lab)
    original_sample = add_sample(lab, original_shipment, collected_at=None)
    actor = lab["a"]["user"]
    device = field_devices.register_device(actor=actor, browser_id=uuid4(), name="Field tablet")
    values = {
        "actor": actor,
        "browser_id": device.browser_id,
        "delivery_id": uuid4(),
        "submission_id": original_shipment.pk,
        "sample_id": original_sample.pk,
        "expected_revision": current(original_shipment),
        "collected_at": datetime(2025, 1, 6, 15, tzinfo=UTC),
        "time_zone": "Pacific/Honolulu",
        "collector_name": "Original crew",
        "collection_location": "Private site",
        "device_position": POSITION,
    }
    assert field_devices.deliver_collection(**values) == "recorded"

    second = draft(lab)
    sample = add_sample(lab, second, client_sample_id="Second sample")
    attempt = dict(
        values,
        submission_id=second.pk,
        sample_id=sample.pk,
        expected_revision=current(second),
        collection_location="Attempted site",
        device_position={**POSITION, "latitude": "-0.230000"},
    )
    if declared_zone is None:
        del attempt["time_zone"]
    else:
        attempt["time_zone"] = declared_zone
    for _ in range(2):
        assert field_devices.deliver_collection(**attempt) == "conflict"
    attempted_zone = declared_zone or settings.TIME_ZONE
    conflict = AuditEvent.objects.get(action=field_devices.COLLECTION_DELIVERY_CONFLICT)
    assert conflict.before["time_zone"] == "Pacific/Honolulu"
    assert conflict.after["time_zone"] == attempted_zone
    submit(lab, second)
    url = reverse("commercial:submission-detail", args=[second.pk])
    client.force_login(lab["custodian"])
    history = client.get(url).content
    assert (
        b"The original collection belongs to a submission unavailable to intake staff." in history
    )
    assert b"Private site" not in history and original_shipment.number.encode() not in history
    assert POSITION["latitude"].encode() not in history and b"-0.230000" in history
    assert b"Pacific/Honolulu" not in history and attempted_zone.encode() in history
    assert (
        b"Attempted site" in history and b'<th scope="col">Originally recorded</th>' not in history
    )
    submit(lab, original_shipment)
    history = client.get(url).content
    assert b"Private site" in history and original_shipment.number.encode() in history
    assert POSITION["latitude"].encode() in history and b"-0.230000" in history
    assert b"Pacific/Honolulu" in history and attempted_zone.encode() in history
    assert b"Attempted site" in history and b'<th scope="col">Originally recorded</th>' in history
