from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from django.urls import reverse
from django.utils import timezone

from commercial import field_devices, submissions
from core.models import AuditEvent
from receipt.models import CustodyEvent, Sample

from .test_submissions import add_sample, current, draft, submit

pytestmark = pytest.mark.django_db


def test_staff_confirm_the_clock_warning_for_the_expected_sample(client, lab):
    shipment = draft(lab)
    flagged = add_sample(lab, shipment, collection_type="composite", collected_at=None)
    other = add_sample(lab, shipment, client_sample_id="OTHER-01", collected_at=None)
    started = datetime(2024, 12, 26, 8, 0, 0, 123456, tzinfo=UTC)
    collected = datetime(2024, 12, 26, 9, 0, 0, 654321, tzinfo=UTC)
    check_time = 1_735_200_000_125
    sampler = lab["a"]["user"]
    device = field_devices.register_device(actor=sampler, browser_id=uuid4(), name="Field tablet")
    for sample, evidence in (
        (
            flagged,
            {
                "collection_clock_check": {
                    "server_now": check_time,
                    "sent_ms": check_time + 310_100,
                    "received_ms": check_time + 310_120,
                    "elapsed_ms": 20,
                    "low_ms": 310_000,
                    "high_ms": 310_220,
                },
                "collection_started_at": started,
            },
        ),
        (
            other,
            {
                "delivery_clock": {
                    "device_sent_at": "2024-12-26T08:10:00.125Z",
                    "device_utc_offset_minutes": 0,
                    "server_received_at": "2024-12-26T08:00:00.125Z",
                    "difference_ms": 600_000,
                },
            },
        ),
    ):
        field_devices.deliver_collection(
            actor=sampler,
            browser_id=device.browser_id,
            delivery_id=uuid4(),
            submission_id=shipment.pk,
            sample_id=sample.pk,
            expected_revision=current(shipment),
            collected_at=collected,
            collector_name=sample.collector_name,
            collection_location=sample.collection_location,
            time_zone="America/Phoenix",
            **evidence,
        )
    submit(lab, shipment)
    accepted = submissions.accept_submission(
        actor=lab["pm"], submission_id=shipment.pk, snapshot_number=1
    )
    frozen = shipment.snapshots.get().data
    flagged.refresh_from_db()
    url = reverse("commercial:submission-receive", args=[shipment.pk, flagged.pk])
    post = {
        "expected_revision": accepted.order.revision,
        "client_sample_id": flagged.client_sample_id,
        "matrix": flagged.matrix,
        "collection_type": flagged.collection_type,
        "collection_started_at": timezone.localtime(started).strftime("%Y-%m-%dT%H:%M:%S"),
        "collected_at": timezone.localtime(collected).strftime("%Y-%m-%dT%H:%M:%S"),
        "collector_name": "Collector named on the signed form",
        "collection_location": flagged.collection_location,
        "received_at": timezone.localtime(collected + timedelta(hours=1)).strftime(
            "%Y-%m-%dT%H:%M"
        ),
        "cooler_temperature": "4.100",
        "temperature_instrument": "IR-12",
        "coolant": Sample.Coolant.WET_ICE,
        "seal_condition": "Intact",
        "preservation_check": "Preservation verified at receipt",
        "current_location": "Intake cooler",
        "relinquished_by": "Courier",
        "disposition": Sample.Disposition.PROCEED,
        "tests": [lab["tests"]["lead"].pk],
        "containers-TOTAL_FORMS": "1",
        "containers-INITIAL_FORMS": "0",
        "containers-0-description": "250 mL plastic (HDPE)",
        "containers-0-condition": "Intact",
    }
    client.force_login(sampler)
    assert client.get(url).status_code == 403
    assert client.post(url, {**post, "collection_time_confirmed": "on"}).status_code == 403

    actor = lab["custodian"]
    client.force_login(actor)
    response = client.get(url)
    assert response.status_code == 200
    assert response.context["form"]["collection_time_confirmed"].value() is None
    facts = (
        b"Checked at (UTC)",
        b"2024-12-26 08:00:00.125 UTC",
        b"310,000 to 310,220 ms ahead of the laboratory server",
        b"Lab clock difference limit",
        b"5 minutes",
    )
    assert b"Collection device clock outside the limit" in response.content
    assert b'id="receipt-clock-confirmation"' in response.content
    assert b"I checked the collection time against the field record" in response.content
    assert all(fact in response.content for fact in facts)
    response = client.get(reverse("commercial:submission-receive", args=[shipment.pk, other.pk]))
    assert response.status_code == 200
    assert "collection_time_confirmed" not in response.context["form"].fields
    assert b'id="receipt-clock-confirmation"' not in response.content

    reason = "Used the collector named on the signed custody sheet."
    for confirmation in (
        {},
        {"collection_time_confirmed": "0"},
        {"collection_time_confirmed": "no"},
        {"collection_time_confirmed": ["on", "on"]},
    ):
        response = client.post(
            url,
            {**post, **confirmation, "declaration_change_reason": reason},
            headers={"X-VR-Form": "1"},
        )
        assert response.status_code == 200
        form = response.context["form"]
        assert list(form.errors) == ["collection_time_confirmed"]
        assert form["collection_time_confirmed"].value() is False
        assert b"Confirm the collection time against the field record." in response.content
        assert form["collector_name"].value() == post["collector_name"]
        assert form["cooler_temperature"].value() == "4.100"
        assert response.context["container_formset"][0]["condition"].value() == "Intact"
    assert not Sample.objects.exists() and not CustodyEvent.objects.exists()
    assert not AuditEvent.objects.filter(action="submission.sample_received").exists()

    post["collection_time_confirmed"] = "on"
    response = client.post(url, post)
    assert response.status_code == 200
    form = response.context["form"]
    assert list(form.errors) == ["declaration_change_reason"]
    assert form["collection_time_confirmed"].value() is True
    assert not Sample.objects.exists()

    post["declaration_change_reason"] = reason
    response = client.post(url, post, headers={"X-VR-Form": "1"})
    detail = reverse("commercial:submission-detail", args=[shipment.pk])
    assert response.status_code == 204 and response["HX-Redirect"] == detail
    received = Sample.objects.get()
    assert received.collection_started_at == started and received.collected_at == collected
    assert received.cooler_temperature_original == "4.100"
    assert shipment.snapshots.get().data == frozen

    history = client.get(detail).content.split(b"Submission sample received", 1)[1]
    event_html = history.split(b'class="vr-history-item"', 1)[0]
    assert b"Collection time confirmed" in event_html
    assert actor.username.encode() in event_html
    assert post["declaration_change_reason"].encode() in event_html
    assert all(fact in event_html for fact in facts)
    assert b'name="collection_time_confirmed"' not in event_html
