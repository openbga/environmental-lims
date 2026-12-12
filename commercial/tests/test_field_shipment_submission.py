from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone

from accounts.models import User
from commercial import field_devices, submissions
from commercial.models import Submission
from core.models import AuditEvent
from receipt.models import Order, Sample

from .conftest import make_user
from .test_concurrency import race
from .test_submissions import add_sample, current, draft, submit

pytestmark = pytest.mark.django_db


def register(actor, name="Field tablet"):
    return field_devices.register_device(actor=actor, browser_id=uuid4(), name=name)


@pytest.fixture
def field_draft(lab):
    actor = make_user("shipment_sampler", client=lab["a"]["client"])
    submission = draft(lab)
    sample = add_sample(lab, submission)
    return actor, register(actor), submission, sample


def send(field_draft, **overrides):
    actor, device, submission, _ = field_draft
    return field_devices.submit_field_shipment(
        **{
            "actor": actor,
            "browser_id": device.browser_id,
            "submission_id": submission.pk,
            "expected_revision": current(submission),
            **overrides,
        }
    )


def submitted_events(submission):
    return AuditEvent.objects.filter(
        action="submission.submitted", object_type="commercial.submission", object_id=submission.pk
    )


def test_field_send_freezes_portal_and_field_collections_with_sender_attribution(field_draft, lab):
    actor, device, submission, portal_sample = field_draft
    collector = lab["a"]["user"]
    collector_device = register(collector, name="Collection laptop")
    sample = add_sample(
        lab,
        submission,
        client_sample_id="COMPOSITE-1",
        collection_type="composite",
        collected_at=None,
    )
    end = datetime.fromisoformat("2020-11-01T01:02:00-05:00")
    start = datetime.fromisoformat("2020-11-01T01:53:11-04:00")
    assert field_devices.field_shipment_blocker(submission)
    field_devices.record_collection(
        actor=collector,
        browser_id=collector_device.browser_id,
        submission_id=submission.pk,
        sample_id=sample.pk,
        expected_revision=current(submission),
        collector_name="Field collector",
        collection_location="North port",
        collection_started_at=start,
        collected_at=end,
        time_zone="America/New_York",
    )
    submission.refresh_from_db()
    assert field_devices.field_shipment_blocker(submission) is None

    result = send(field_draft)
    assert send(field_draft).pk == result.pk
    assert submit(lab, submission).pk == result.pk

    assert result.status == Submission.Status.SUBMITTED
    assert result.revision == submission.revision
    snapshot = submission.snapshots.get()
    attribution = {"field_device_id": device.pk, "field_device_name": device.name}
    assert snapshot.submitted_by == actor
    assert snapshot.number == 1
    assert snapshot.data["field_submission"] == attribution
    portal, field = snapshot.data["samples"]
    assert portal["collector_name"] == portal_sample.collector_name
    assert field["collector_name"] == "Field collector"
    assert field["collection_time_zone"] == "America/New_York"
    assert field["collection_started_at"]["iso"] == start.isoformat()
    assert field["collected_at"]["iso"] == end.isoformat()
    assert field["tests"] and field["containers"]
    event = submitted_events(submission).get()
    assert event.actor == actor
    assert event.after["snapshot"] == snapshot.number
    assert event.after["snapshot_id"] == str(snapshot.pk)
    assert {key: event.after[key] for key in attribution} == attribution
    assert not Order.objects.exists()
    assert not Sample.objects.exists()


def test_field_send_requires_this_active_account_registration_and_its_client(field_draft, lab):
    actor, device, submission, _ = field_draft
    same_client = lab["a"]["user"]
    other_client = lab["b"]["user"]
    other_device = register(other_client)
    for overrides in (
        {"actor": lab["custodian"]},
        {"actor": same_client},
        {"browser_id": None},
        {"browser_id": uuid4()},
    ):
        with pytest.raises(PermissionDenied):
            send(field_draft, **overrides)
    with pytest.raises(Submission.DoesNotExist):
        send(field_draft, actor=other_client, browser_id=other_device.browser_id)

    User.objects.filter(pk=actor.pk).update(client=lab["b"]["client"])
    with pytest.raises(PermissionDenied, match="client account has changed"):
        send(field_draft)
    User.objects.filter(pk=actor.pk).update(client=lab["a"]["client"], is_active=False)
    with pytest.raises(PermissionDenied):
        send(field_draft)
    User.objects.filter(pk=actor.pk).update(is_active=True)
    field_devices.revoke_device(actor=lab["custodian"], pk=device.pk, reason="Tablet replaced")
    with pytest.raises(PermissionDenied, match="active field device"):
        send(field_draft)
    assert not submission.snapshots.exists()
    assert not submitted_events(submission).exists()


@pytest.mark.parametrize(
    ("details", "problem"),
    [
        ({"collected_at": None}, "actual collection time"),
        ({"collector_name": " "}, "actual collector and collection location"),
        ({"collection_location": ""}, "actual collector and collection location"),
        ({"collection_type": "composite"}, "need a collection start time"),
        ({"collected_at": timedelta(hours=1)}, "cannot be in the future"),
    ],
)
def test_one_incomplete_sample_blocks_field_sending(field_draft, lab, details, problem):
    _, _, submission, _ = field_draft
    sample = add_sample(lab, submission, client_sample_id="SECOND-SAMPLE")
    whenever = details.get("collected_at")
    if isinstance(whenever, timedelta):
        details = {**details, "collected_at": timezone.now() + whenever}
    submission.samples.filter(pk=sample.pk).update(**details)

    assert problem in field_devices.field_shipment_blocker(submission)
    with pytest.raises(ValidationError, match=problem):
        send(field_draft)
    submission.refresh_from_db()
    assert submission.status == Submission.Status.DRAFT
    assert not submission.snapshots.exists()
    assert not submitted_events(submission).exists()


@pytest.mark.parametrize("missing", ["tests", "containers"])
def test_field_send_keeps_standard_tests_and_containers_validation(field_draft, missing):
    _, _, submission, sample = field_draft
    if missing == "tests":
        sample.tests.clear()
    else:
        sample.containers.all().delete()
    assert "needs tests and containers" in field_devices.field_shipment_blocker(submission)
    with pytest.raises(ValidationError, match="needs tests and containers"):
        send(field_draft)
    assert not submission.snapshots.exists()


def test_stale_and_returned_field_requests_cannot_send_a_later_version(field_draft, lab):
    _, _, submission, _ = field_draft
    reviewed_revision = current(submission)
    add_sample(lab, submission, client_sample_id="ADDED-IN-PORTAL")
    with pytest.raises(ValidationError, match="changed"):
        send(field_draft, expected_revision=reviewed_revision)
    assert not submission.snapshots.exists()

    sent_revision = send(field_draft).revision
    first = submission.snapshots.get()
    submissions.return_submission(
        actor=lab["custodian"],
        submission_id=submission.pk,
        snapshot_number=1,
        reason="Clarify plan",
    )
    confirmed = send(field_draft, expected_revision=sent_revision)
    assert confirmed.status == Submission.Status.RETURNED
    assert confirmed.revision > sent_revision
    assert submission.snapshots.count() == submitted_events(submission).count() == 1
    with pytest.raises(ValidationError, match="Only draft shipments"):
        send(field_draft)

    submit(lab, submission)
    with pytest.raises(ValidationError, match="changed"):
        send(field_draft, expected_revision=sent_revision)
    with pytest.raises(ValidationError, match="already been sent"):
        send(field_draft)
    earlier, later = submission.snapshots.all()
    assert earlier.data == first.data
    assert earlier.outcome == "returned"
    assert "field_submission" not in later.data
    assert submitted_events(submission).count() == 2


def test_retry_confirms_field_send_after_laboratory_acceptance(field_draft, lab):
    _, _, submission, _ = field_draft
    sent = send(field_draft)
    accepted = submissions.accept_submission(
        actor=lab["custodian"], submission_id=submission.pk, snapshot_number=1
    )

    confirmed = send(field_draft, expected_revision=sent.revision)

    assert confirmed.status == Submission.Status.ACCEPTED
    assert confirmed.revision == accepted.revision > sent.revision
    assert confirmed.order_id == accepted.order_id
    assert submission.snapshots.get().outcome == "accepted"
    assert submitted_events(submission).count() == 1


def test_portal_submit_can_send_before_collection_and_is_not_relabeled(field_draft, lab):
    _, _, submission, sample = field_draft
    submission.samples.filter(pk=sample.pk).update(collected_at=None)
    submit(lab, submission)
    with pytest.raises(ValidationError, match="already been sent"):
        send(field_draft)
    snapshot = submission.snapshots.get()
    assert snapshot.data["samples"][0]["collected_at"] is None
    assert "field_submission" not in snapshot.data
    assert "field_device_id" not in submitted_events(submission).get().after


def test_confirmation_retry_requires_the_sending_accounts_active_registration(field_draft, lab):
    actor, device, submission, _ = field_draft
    same_client = lab["a"]["user"]
    other_device = register(same_client)
    second_device = register(actor, name="Second tablet")
    send(field_draft)
    for retry_actor, retry_device in ((same_client, other_device), (actor, second_device)):
        with pytest.raises(ValidationError, match="already been sent"):
            send(field_draft, actor=retry_actor, browser_id=retry_device.browser_id)
    field_devices.revoke_device(actor=lab["custodian"], pk=device.pk, reason="Tablet replaced")
    with pytest.raises(PermissionDenied):
        send(field_draft)
    assert submission.snapshots.count() == submitted_events(submission).count() == 1


@pytest.mark.django_db(transaction=True)
def test_field_and_portal_send_race_creates_one_snapshot_with_its_winning_source(field_draft, lab):
    _, device, submission, _ = field_draft
    field_result, portal_result = race(lambda: send(field_draft), lambda: submit(lab, submission))

    assert isinstance(portal_result, Submission)
    snapshot = submission.snapshots.get()
    event = submitted_events(submission).get()
    assert event.actor_id == snapshot.submitted_by_id
    if isinstance(field_result, Submission):
        assert snapshot.data["field_submission"]["field_device_id"] == device.pk
        assert event.after["field_device_id"] == device.pk
    else:
        assert isinstance(field_result, ValidationError)
        assert "field_submission" not in snapshot.data
        assert "field_device_id" not in event.after
