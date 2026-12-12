from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from commercial import field_devices, submissions
from core.audit import record_event
from core.models import AuditEvent

from .conftest import CONTAINERS, sample_data
from .test_submissions import add_sample, current, draft, receipt_data, submit

pytestmark = pytest.mark.django_db

POSITION = {
    "latitude": "41.123456789012340",
    "longitude": "-73.123456789012340",
    "accuracy_m": "4.5700",
    "captured_at": "2020-11-01T06:05:14.017Z",
}


def record_collection(
    lab, sample, *, end, start=None, zone="America/New_York", keyed=True, position=None
):
    actor = lab["a"]["user"]
    device = field_devices.register_device(actor=actor, browser_id=uuid4(), name="Field tablet")
    field_devices.record_collection(
        actor=actor,
        browser_id=device.browser_id,
        submission_id=sample.submission_id,
        sample_id=sample.pk,
        expected_revision=current(sample.submission),
        collection_started_at=start,
        collected_at=end,
        collector_name=sample.collector_name,
        collection_location=sample.collection_location,
        delivery_id=uuid4() if keyed else None,
        time_zone=zone,
        device_position=position,
    )


def test_site_offsets_are_frozen_per_instant_and_receipt_compares_instants(lab):
    submission = draft(lab)
    composite = add_sample(lab, submission, collection_type="composite", collected_at=None)
    grab = add_sample(lab, submission, client_sample_id="GRAB-01", collected_at=None)
    started = datetime.fromisoformat("2020-11-01T05:55:30.123456+00:00")
    ended = datetime.fromisoformat("2020-11-01T06:05:00+00:00")
    portal = add_sample(lab, submission, client_sample_id="PORTAL-01", collected_at=ended)
    record_collection(lab, composite, start=started, end=ended, position=POSITION)
    # The unkeyed event has both times and the zone, but lacks collection_type.
    record_collection(lab, grab, end=ended, zone="Asia/Kathmandu", keyed=False)

    with timezone.override("America/Los_Angeles"), CaptureQueriesContext(connection) as queries:
        submit(lab, submission)

    audit_reads = [
        query
        for query in queries
        if query["sql"].startswith("SELECT") and 'FROM "core_auditevent"' in query["sql"]
    ]
    assert len(audit_reads) == 1
    declared = {row["id"]: row for row in submission.snapshots.get().data["samples"]}
    assert declared[composite.pk]["collection_time_zone"] == "America/New_York"
    assert declared[composite.pk]["device_position"] == POSITION
    assert declared[composite.pk]["collection_started_at"] == {
        "iso": "2020-11-01T01:55:30.123456-04:00",
        "display": "2020-11-01 01:55:30.123456 UTC-04:00",
    }
    assert declared[composite.pk]["collected_at"] == {
        "iso": "2020-11-01T01:05:00-05:00",
        "display": "2020-11-01 01:05 UTC-05:00",
    }
    assert declared[grab.pk]["collection_time_zone"] == "Asia/Kathmandu"
    assert "device_position" not in declared[grab.pk]
    assert declared[grab.pk]["collection_started_at"] is None
    assert declared[grab.pk]["collected_at"] == {
        "iso": "2020-11-01T11:50:00+05:45",
        "display": "2020-11-01 11:50 UTC+05:45",
    }
    assert "collection_time_zone" not in declared[portal.pk]
    assert "device_position" not in declared[portal.pk]
    assert declared[portal.pk]["collected_at"]["display"] == "2020-10-31 23:05 PDT"

    with timezone.override("America/Chicago"):
        accepted = submissions.accept_submission(
            actor=lab["pm"], submission_id=submission.pk, snapshot_number=1
        )
        sample = submissions.receive_expected_sample(
            actor=lab["custodian"],
            submission_sample_id=composite.pk,
            expected_revision=accepted.order.revision,
            **receipt_data(
                lab,
                collection_type="composite",
                collection_started_at=started,
                collected_at=ended,
                collector_name=composite.collector_name,
                declaration_change_reason="",
            ),
        )
    assert sample.collection_started_at == started and sample.collected_at == ended
    event = AuditEvent.objects.get(action="submission.sample_received")
    assert event.after["declaration_changes"] == []


def test_corrected_collection_falls_back_to_lab_zone_and_prior_version_keeps_site_zone(lab):
    submission = draft(lab)
    sample = add_sample(lab, submission, collected_at=None)
    ended = datetime.fromisoformat("2020-11-01T06:05:00+00:00")
    record_collection(lab, sample, end=ended, position=POSITION)
    submit(lab, submission)
    prior = submission.snapshots.get()

    submissions.return_submission(
        actor=lab["custodian"],
        submission_id=submission.pk,
        snapshot_number=1,
        reason="Correct the collection time.",
    )
    submissions.save_sample(
        actor=lab["a"]["user"],
        submission_id=submission.pk,
        sample_id=sample.pk,
        expected_revision=current(submission),
        tests=[lab["tests"]["lead"]],
        containers=CONTAINERS,
        **sample_data(lab, collected_at=ended.replace(minute=10)),
    )
    with timezone.override("America/Los_Angeles"):
        submit(lab, submission)

    corrected = submission.snapshots.get(number=2).data["samples"][0]
    assert "collection_time_zone" not in corrected
    assert "device_position" not in corrected
    assert corrected["collected_at"]["display"] == "2020-10-31 23:10 PDT"
    first = submission.snapshots.get(number=1).data["samples"][0]
    assert first == prior.data["samples"][0]
    assert first["collection_time_zone"] == "America/New_York"
    assert first["device_position"] == POSITION


def test_location_edit_omits_device_position_without_changing_the_collection_time(lab):
    submission = draft(lab)
    sample = add_sample(lab, submission, collected_at=None)
    ended = datetime.fromisoformat("2020-11-01T06:05:00+00:00")
    record_collection(lab, sample, end=ended, position=POSITION)

    submissions.save_sample(
        actor=lab["a"]["user"],
        submission_id=submission.pk,
        sample_id=sample.pk,
        expected_revision=current(submission),
        tests=[lab["tests"]["lead"]],
        containers=CONTAINERS,
        **sample_data(lab, collected_at=ended, collection_location="North port"),
    )
    submit(lab, submission)

    declared = submission.snapshots.get().data["samples"][0]
    assert declared["collection_time_zone"] == "America/New_York"
    assert declared["collection_location"] == "North port"
    assert "device_position" not in declared
    assert (
        AuditEvent.objects.get(action="submission.sample_collected").after["device_position"]
        == POSITION
    )


def test_latest_collection_uses_revision_when_audit_timestamps_are_reversed(lab, monkeypatch):
    submission = draft(lab)
    sample = add_sample(lab, submission, collected_at=None)
    ended = datetime.fromisoformat("2020-11-01T06:05:00+00:00")
    record_collection(lab, sample, end=ended, position=POSITION)
    earlier = AuditEvent.objects.get(action="submission.sample_collected")
    submissions.save_sample(
        actor=lab["a"]["user"],
        submission_id=submission.pk,
        sample_id=sample.pk,
        expected_revision=current(submission),
        tests=[lab["tests"]["lead"]],
        containers=CONTAINERS,
        **sample_data(lab, collected_at=None),
    )
    skewed_time = earlier.occurred_at - timedelta(seconds=30)
    with monkeypatch.context() as patch:
        patch.setattr(timezone, "now", lambda: skewed_time)
        record_collection(lab, sample, end=ended, zone="Asia/Kathmandu")

    submit(lab, submission)

    row = submission.snapshots.get().data["samples"][0]
    assert row["collection_time_zone"] == "Asia/Kathmandu"
    assert row["collected_at"]["iso"] == "2020-11-01T11:50:00+05:45"
    assert "device_position" not in row


@pytest.mark.parametrize(
    "unusable_details",
    [
        {"time_zone": None},
        {"time_zone": "Invalid/Zone"},
        {"time_zone": "-05"},
        {"collection_type": "composite"},
        {"collection_started_at": "2020-11-01T05:50:00+00:00"},
        {"collected_at": "2020-11-01T06:05:00"},
        {"collected_at": "broken timestamp"},
    ],
)
def test_unusable_latest_collection_never_borrows_an_older_zone(lab, unusable_details):
    submission = draft(lab)
    sample = add_sample(lab, submission, collected_at=None)
    ended = datetime.fromisoformat("2020-11-01T06:05:00+00:00")
    record_collection(lab, sample, end=ended)
    initial = AuditEvent.objects.get(action="submission.sample_collected")
    record_event(
        actor=initial.actor,
        action=initial.action,
        obj=submission,
        after={**initial.after, "revision": initial.after["revision"] + 1, **unusable_details},
    )

    with timezone.override("America/Los_Angeles"):
        submit(lab, submission)

    row = submission.snapshots.get().data["samples"][0]
    assert "collection_time_zone" not in row
    assert row["collected_at"]["display"] == "2020-10-31 23:05 PDT"


def test_reusing_a_client_sample_id_does_not_reuse_a_removed_samples_zone(lab):
    submission = draft(lab)
    sample = add_sample(lab, submission, collected_at=None)
    ended = datetime.fromisoformat("2020-11-01T06:05:00+00:00")
    record_collection(lab, sample, end=ended)
    submissions.delete_sample(
        actor=lab["a"]["user"],
        submission_id=submission.pk,
        sample_id=sample.pk,
        expected_revision=current(submission),
    )
    added = add_sample(lab, submission, collected_at=ended)
    assert sample.pk != added.pk and sample.client_sample_id == added.client_sample_id

    with timezone.override("America/Los_Angeles"):
        submit(lab, submission)

    row = submission.snapshots.get().data["samples"][0]
    assert row["id"] == added.pk
    assert "collection_time_zone" not in row
    assert row["collected_at"]["display"] == "2020-10-31 23:05 PDT"
