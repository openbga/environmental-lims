from datetime import UTC, datetime
from uuid import uuid4

import pytest
from django.urls import reverse

from commercial import field_devices
from core.models import AuditEvent

from .test_submissions import add_sample, current, draft, submit

pytestmark = pytest.mark.django_db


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
    history = text.split("Field collection retry refused", 1)[1].split("</li>", 1)[0]
    for value in (
        "Originally recorded",
        "Refused retry",
        sample.client_sample_id,
        "Collection time zone",
        "America/New_York",
        "America/Detroit",
        "2025-01-06T15:00:00+00:00",
    ):
        assert value in history
    if zone_only:
        assert history.count("2025-01-06T15:00:00+00:00") == 2
        assert "South port" not in history
    else:
        assert "2025-01-06T16:00:00+00:00" in history
        assert "South port" in history and "North &lt;port&gt;" in history
    assert "Draft revision when opened" not in history

    client.force_login(lab["analyst"])
    assert client.get(staff_url).status_code == 403
    client.force_login(sampler)
    assert client.get(staff_url).status_code == 403
    portal = client.get(reverse("client_commercial:submission-detail", args=[shipment.pk]))
    assert portal.status_code == 200 and b"North &lt;port&gt;" not in portal.content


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
    assert b"Pacific/Honolulu" not in history and attempted_zone.encode() in history
    assert (
        b"Attempted site" in history and b'<th scope="col">Originally recorded</th>' not in history
    )
    submit(lab, original_shipment)
    history = client.get(url).content
    assert b"Private site" in history and original_shipment.number.encode() in history
    assert b"Pacific/Honolulu" in history and attempted_zone.encode() in history
    assert b"Attempted site" in history and b'<th scope="col">Originally recorded</th>' in history
