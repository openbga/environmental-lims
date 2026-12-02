from datetime import UTC, datetime
from uuid import uuid4

import pytest
from django.urls import reverse

from commercial import field_devices

from .test_submissions import add_sample, current, draft, submit

pytestmark = pytest.mark.django_db


def test_staff_compares_a_refused_retry_after_submission(client, lab):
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
        "collector_name": "River crew",
        "collection_location": "South port",
    }
    assert field_devices.deliver_collection(**original) == "recorded"
    refused = {
        **original,
        "collected_at": datetime(2025, 1, 6, 16, tzinfo=UTC),
        "collection_location": "North <port>",
    }
    assert field_devices.deliver_collection(**refused) == "conflict"
    staff_url = reverse("commercial:submission-detail", args=[shipment.pk])
    client.force_login(lab["custodian"])
    assert client.get(staff_url).status_code == 404

    submit(lab, shipment)
    response = client.get(staff_url)
    assert response.status_code == 200
    text = response.content.decode()
    history = text.split("Field collection retry refused", 1)[1].split("</li>", 1)[0]
    for value in (
        "Originally recorded",
        "Refused retry",
        sample.client_sample_id,
        "2025-01-06T15:00:00+00:00",
        "2025-01-06T16:00:00+00:00",
        "South port",
        "North &lt;port&gt;",
    ):
        assert value in history
    assert "Draft revision when opened" not in history

    client.force_login(lab["analyst"])
    assert client.get(staff_url).status_code == 403
    client.force_login(sampler)
    assert client.get(staff_url).status_code == 403
    portal = client.get(reverse("client_commercial:submission-detail", args=[shipment.pk]))
    assert portal.status_code == 200 and b"North &lt;port&gt;" not in portal.content


def test_another_shipments_collection_is_visible_only_after_it_is_sent(client, lab):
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
        "collector_name": "Original crew",
        "collection_location": "Private site",
    }
    assert field_devices.deliver_collection(**values) == "recorded"

    second = draft(lab)
    sample = add_sample(lab, second, client_sample_id="Second sample")
    assert (
        field_devices.deliver_collection(
            **{
                **values,
                "submission_id": second.pk,
                "sample_id": sample.pk,
                "expected_revision": current(second),
                "collection_location": "Attempted site",
            }
        )
        == "conflict"
    )
    submit(lab, second)
    url = reverse("commercial:submission-detail", args=[second.pk])
    client.force_login(lab["custodian"])
    history = client.get(url).content
    assert (
        b"The original collection belongs to a submission unavailable to intake staff." in history
    )
    assert b"Private site" not in history and original_shipment.number.encode() not in history
    assert (
        b"Attempted site" in history and b'<th scope="col">Originally recorded</th>' not in history
    )
    submit(lab, original_shipment)
    history = client.get(url).content
    assert b"Private site" in history and original_shipment.number.encode() in history
    assert b"Attempted site" in history and b'<th scope="col">Originally recorded</th>' in history
