from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from commercial import field_devices, submissions
from commercial.models import FieldCollectionDelivery, Submission, SubmissionSample
from core.audit import record_event
from core.models import AuditEvent
from receipt.models import Sample

from .conftest import CONTAINERS, make_user, sample_data
from .test_concurrency import race
from .test_submissions import add_sample, current, draft, submit
from .test_workflow import formset, problems

pytestmark = pytest.mark.django_db


@pytest.fixture
def planned(lab):
    actor = make_user("field_sampler", client=lab["a"]["client"])
    device = field_devices.register_device(actor=actor, browser_id=uuid4(), name="Field tablet")
    submission = draft(lab)
    sample = add_sample(
        lab,
        submission,
        tests=("lead", "copper"),
        collected_at=None,
        planned_collection_on=timezone.localdate() + timedelta(days=2),
        field_notes="Use the north sampling port.",
    )
    return actor, device, submission, sample


def collection_values(planned, **overrides):
    actor, device, submission, sample = planned
    return {
        "actor": actor,
        "browser_id": device.browser_id,
        "submission_id": submission.pk,
        "sample_id": sample.pk,
        "expected_revision": current(submission),
        "collected_at": timezone.now() - timedelta(hours=1),
        "collector_name": "  Actual sampler ",
        "collection_location": " Actual north port  ",
        **overrides,
    }


def collection_events():
    return AuditEvent.objects.filter(action="submission.sample_collected")


def delivery_conflicts():
    return AuditEvent.objects.filter(action=field_devices.COLLECTION_DELIVERY_CONFLICT)


def test_collector_can_continue_another_users_draft_and_preserves_sample_identity(planned, lab):
    actor, device, submission, sample = planned
    assert submission.created_by_id != actor.pk
    containers = list(sample.containers.values())
    test_ids = list(sample.tests.values_list("pk", flat=True))
    values = collection_values(planned)

    result = field_devices.record_collection(**values)

    sample.refresh_from_db()
    submission.refresh_from_db()
    assert result.pk == sample.pk
    assert sample.collected_at == values["collected_at"]
    assert sample.collection_started_at is None
    assert sample.planned_collection_on is None
    assert (sample.collector_name, sample.collection_location) == (
        "Actual sampler",
        "Actual north port",
    )
    assert (sample.position, sample.client_sample_id, sample.matrix, sample.collection_type) == (
        1,
        "OF001-0001",
        "water",
        "grab",
    )
    assert sample.field_notes == "Use the north sampling port."
    assert list(sample.containers.values()) == containers
    assert list(sample.tests.values_list("pk", flat=True)) == test_ids
    assert submission.samples.count() == 1
    assert submission.status == Submission.Status.DRAFT
    assert submission.revision == values["expected_revision"] + 1
    assert not submission.snapshots.exists()
    assert not Sample.objects.exists()

    event = collection_events().get()
    assert event.actor_id == actor.pk
    assert (event.object_type, event.object_id) == ("commercial.submission", str(submission.pk))
    assert event.before["sample_id"] == event.after["sample_id"] == sample.pk
    assert event.before["field_device_id"] == event.after["field_device_id"] == device.pk
    assert event.before["revision"] == values["expected_revision"]
    assert event.after["revision"] == submission.revision
    assert event.before["planned_collection_on"] is not None
    assert event.before["collected_at"] is None
    assert event.before["collector_name"] == "J. Sampler"
    assert event.after["planned_collection_on"] is None
    assert event.after["collected_at"] == sample.collected_at.isoformat()
    assert event.after["collection_location"] == sample.collection_location

    # Once a real collection exists, a fresh revision cannot overwrite it.
    with pytest.raises(ValidationError, match="no longer awaiting"):
        field_devices.record_collection(
            **{**values, "expected_revision": submission.revision, "collector_name": "Retry"}
        )
    assert collection_events().count() == 1
    frozen = submit(lab, submission).snapshots.get().data["samples"][0]
    assert frozen["collected_at"] is not None
    assert frozen["planned_collection_on"] == ""
    assert frozen["collector_name"] == sample.collector_name
    assert frozen["collection_location"] == sample.collection_location


def test_collection_requires_a_requested_test_before_changing_the_draft(planned):
    _, _, submission, sample = planned
    values = collection_values(planned)
    sample.tests.clear()

    with pytest.raises(ValidationError, match="Add a requested test"):
        field_devices.record_collection(**values)

    sample.refresh_from_db()
    assert sample.collected_at is None
    assert sample.planned_collection_on is not None
    assert current(submission) == values["expected_revision"]
    assert not collection_events().exists()


def test_composite_collection_keeps_both_times_without_a_planned_date(planned):
    actor, _, _, sample = planned
    sample.collection_type = "composite"
    sample.planned_collection_on = None
    sample.save(update_fields=["collection_type", "planned_collection_on"])
    assert list(field_devices.collection_candidates(actor)) == [sample]
    values = collection_values(planned)
    start = values["collected_at"] - timedelta(hours=2)

    field_devices.record_collection(**values, collection_started_at=start)

    sample.refresh_from_db()
    assert sample.collection_started_at == start
    assert sample.collected_at == values["collected_at"]
    assert collection_events().get().after["collection_started_at"] == start.isoformat()
    assert not field_devices.collection_candidates(actor).exists()


def test_portal_edit_keeps_both_exact_collected_times_across_the_repeated_hour(planned, client):
    actor, _, submission, sample = planned
    sample.collection_type = "composite"
    sample.save(update_fields=["collection_type"])
    started = datetime.fromisoformat("2020-11-01T01:53:11.123456-04:00").astimezone(UTC)
    collected = datetime.fromisoformat("2020-11-01T01:02:00.654321-05:00").astimezone(UTC)
    field_devices.record_collection(
        **collection_values(planned, collection_started_at=started, collected_at=collected)
    )
    revision = current(submission)
    sample.refresh_from_db()
    client.force_login(actor)
    edit_url = reverse("client_commercial:sample-edit", args=[submission.pk, sample.pk])

    with timezone.override(ZoneInfo("America/New_York")):
        page = client.get(edit_url)
        assert page.status_code == 200
        assert b'value="2020-11-01T01:53:11"' in page.content
        assert b'value="2020-11-01T01:02:00"' in page.content
        assert b"Saved time 2020-11-01 01:53:11.123456-04:00." in page.content
        assert b"Saved time 2020-11-01 01:02:00.654321-05:00." in page.content
        saved = client.post(
            edit_url,
            {
                "expected_revision": page.context["form"]["expected_revision"].value(),
                "client_sample_id": sample.client_sample_id,
                "matrix": sample.matrix,
                "collection_type": sample.collection_type,
                "collection_started_at": "2020-11-01T01:53:11",
                # Native datetime-local normalizes away zero seconds.
                "collected_at": "2020-11-01T01:02",
                "collector_name": sample.collector_name,
                "collection_location": sample.collection_location,
                "field_notes": "Revised notes after collection.",
                "tests": list(sample.tests.values_list("pk", flat=True)),
                **formset("containers", CONTAINERS, initial=1),
            },
        )

    assert saved.status_code == 302, problems(saved)
    sample.refresh_from_db()
    assert sample.field_notes == "Revised notes after collection."
    assert sample.collection_started_at == started
    assert sample.collected_at == collected
    assert current(submission) == revision + 1
    assert collection_events().count() == 1
    edited = AuditEvent.objects.get(
        action="submission.sample_saved", after__field_notes="Revised notes after collection."
    )
    for name, instant in (("collection_started_at", started), ("collected_at", collected)):
        assert edited.before[name] == edited.after[name] == instant.isoformat()


@pytest.mark.parametrize(
    ("collection_type", "field", "value"),
    [
        ("grab", "collected_at", None),
        ("grab", "collected_at", datetime(2026, 12, 1, 10)),
        ("grab", "collected_at", timedelta(hours=1)),
        ("grab", "collection_started_at", timedelta(hours=-2)),
        ("composite", "collection_started_at", None),
        ("composite", "collection_started_at", timedelta(minutes=-30)),
        ("grab", "collector_name", "   "),
        ("grab", "collector_name", "x" * 161),
        ("grab", "collection_location", ""),
        ("grab", "collection_location", "Port\x00"),
        ("grab", "time_zone", ""),
        ("grab", "time_zone", "America/Unknown"),
        ("grab", "time_zone", "/etc/localtime"),
        ("grab", "time_zone", "posixrules"),
        ("grab", "time_zone", UTC),
        ("grab", "device_position", {"latitude": "90"}),
    ],
)
def test_collection_rejects_invalid_actual_details(planned, collection_type, field, value):
    _, _, submission, sample = planned
    sample.collection_type = collection_type
    sample.save(update_fields=["collection_type"])
    if isinstance(value, timedelta):
        value = timezone.now() + value
    values = collection_values(planned, **{field: value})

    with pytest.raises(ValidationError) as error:
        field_devices.record_collection(**values)

    assert field in error.value.message_dict
    sample.refresh_from_db()
    assert sample.collected_at is None
    assert sample.planned_collection_on is not None
    assert current(submission) == values["expected_revision"]
    assert not collection_events().exists()


def test_collection_checks_account_device_client_and_sample_parent(planned, lab):
    actor, device, submission, sample = planned
    other = lab["b"]["user"]
    other_device = field_devices.register_device(actor=other, browser_id=uuid4(), name="Other")
    with pytest.raises(Submission.DoesNotExist):
        field_devices.record_collection(
            **collection_values(planned, actor=other, browser_id=other_device.browser_id)
        )

    same_client_user = lab["a"]["user"]
    for override in [
        {"actor": same_client_user},
        {"actor": lab["custodian"]},
        {"actor": AnonymousUser()},
        {"browser_id": uuid4()},
        {"browser_id": "malformed"},
        {"browser_id": other_device.browser_id},
    ]:
        with pytest.raises(PermissionDenied):
            field_devices.record_collection(**collection_values(planned, **override))

    different_draft = draft(lab)
    with pytest.raises(SubmissionSample.DoesNotExist):
        field_devices.record_collection(
            **collection_values(
                planned,
                submission_id=different_draft.pk,
                expected_revision=different_draft.revision,
            )
        )
    assert not field_devices.collection_candidates(other).exists()

    field_devices.revoke_device(actor=lab["custodian"], pk=device.pk, reason="Tablet replaced")
    with pytest.raises(PermissionDenied):
        field_devices.record_collection(**collection_values(planned))
    assert sample.pk == submission.samples.get().pk
    assert submission.samples.get().collected_at is None
    assert not collection_events().exists()


@pytest.mark.parametrize("account_change", ["inactive", "reassigned"])
def test_collection_rechecks_the_loaded_accounts_current_assignment(planned, lab, account_change):
    actor, _, _, sample = planned
    if account_change == "inactive":
        User.objects.filter(pk=actor.pk).update(is_active=False)
    else:
        User.objects.filter(pk=actor.pk).update(client=lab["b"]["client"])
    assert actor.is_active and actor.client_id == lab["a"]["client"].pk
    assert not field_devices.collection_candidates(actor).exists()

    with pytest.raises(PermissionDenied):
        field_devices.record_collection(**collection_values(planned))

    sample.refresh_from_db()
    assert sample.collected_at is None
    assert not collection_events().exists()


def test_submission_and_return_leave_the_frozen_plan_untouched(planned, lab):
    actor, _, submission, sample = planned
    submit(lab, submission)
    snapshot = submission.snapshots.get()
    for status in (Submission.Status.SUBMITTED, Submission.Status.RETURNED):
        submission.refresh_from_db()
        assert submission.status == status
        assert not field_devices.collection_candidates(actor).exists()
        with pytest.raises(ValidationError, match="no longer awaiting"):
            field_devices.record_collection(**collection_values(planned))
        if status == Submission.Status.SUBMITTED:
            submissions.return_submission(
                actor=lab["custodian"],
                submission_id=submission.pk,
                snapshot_number=snapshot.number,
                reason="Review collection plan",
            )

    sample.refresh_from_db()
    original = snapshot.data
    snapshot.refresh_from_db()
    assert snapshot.data == original
    assert sample.collected_at is None
    assert not collection_events().exists()


def test_collection_cannot_apply_a_stale_revision_to_a_still_planned_sample(planned, lab):
    _, _, submission, sample = planned
    values = collection_values(planned)
    add_sample(lab, submission, client_sample_id="NEW-PLAN", collected_at=None)

    with pytest.raises(ValidationError, match="changed since you opened"):
        field_devices.record_collection(**values)

    sample.refresh_from_db()
    assert sample.collected_at is None
    assert current(submission) == values["expected_revision"] + 1
    assert not collection_events().exists()


def test_collection_rolls_back_if_the_audit_write_fails(planned, monkeypatch):
    _, _, submission, sample = planned
    values = collection_values(planned)
    write_audit = field_devices.record_event

    def fail_after_audit_write(**kwargs):
        write_audit(**kwargs)
        raise RuntimeError("audit write failed")

    monkeypatch.setattr(field_devices, "record_event", fail_after_audit_write)
    with pytest.raises(RuntimeError, match="audit write failed"):
        field_devices.record_collection(**values)

    sample.refresh_from_db()
    assert sample.collected_at is None
    assert sample.planned_collection_on is not None
    assert current(submission) == values["expected_revision"]
    assert not collection_events().exists()


def test_delivery_replays_normalized_values_after_the_draft_changes_and_is_submitted(
    planned, lab, settings
):
    settings.TIME_ZONE = "America/Los_Angeles"
    _, device, submission, sample = planned
    sample.collection_type = "composite"
    sample.save(update_fields=["collection_type"])
    start = datetime.fromisoformat("2020-11-01T01:53:11.123456-04:00")
    end = datetime.fromisoformat("2020-11-01T01:02:00.654321-05:00")
    delivery_id = uuid4()
    values = collection_values(
        planned, collection_started_at=start, collected_at=end, time_zone="America/New_York"
    )

    assert field_devices.deliver_collection(delivery_id=delivery_id, **values) == "recorded"
    event = collection_events().get()
    receipt = FieldCollectionDelivery.objects.get(device=device, delivery_id=delivery_id)
    assert receipt.event == event
    assert event.after["delivery_id"] == str(delivery_id)
    assert event.after["collection_type"] == "composite"
    assert event.after["time_zone"] == "America/New_York"
    submissions.save_sample(
        actor=lab["a"]["user"],
        submission_id=submission.pk,
        sample_id=sample.pk,
        expected_revision=current(submission),
        tests=list(sample.tests.all()),
        containers=CONTAINERS,
        **sample_data(lab, collected_at=end.astimezone(UTC), collector_name="Edited sampler"),
    )
    frozen = submit(lab, submission).snapshots.get()
    revision = current(submission)

    assert (
        field_devices.deliver_collection(
            delivery_id=delivery_id,
            **{
                **values,
                "collection_started_at": start.astimezone(UTC),
                "collected_at": end.astimezone(UTC),
                "collector_name": "Actual sampler",
                "collection_location": "Actual north port",
            },
        )
        == "replayed"
    )
    assert (
        field_devices.deliver_collection(delivery_id=delivery_id, **{**values, "time_zone": None})
        == "replayed"
    )
    sample.refresh_from_db()
    assert sample.collection_started_at is None
    assert sample.collected_at == end.astimezone(UTC)
    assert sample.collector_name == "Edited sampler"
    assert event.after["collection_started_at"] == start.astimezone(UTC).isoformat()
    assert event.after["collected_at"] == end.astimezone(UTC).isoformat()
    assert event.after["collector_name"] == "Actual sampler"
    assert datetime.fromisoformat(
        frozen.data["samples"][0]["collected_at"]["iso"]
    ) == end.astimezone(UTC)
    assert current(submission) == revision
    assert collection_events().count() == FieldCollectionDelivery.objects.count() == 1
    assert not delivery_conflicts().exists()


@pytest.mark.parametrize("time_zone", [None, "America/Los_Angeles"])
def test_unkeyed_delivery_records_the_zone_without_a_receipt(planned, time_zone, settings):
    settings.TIME_ZONE = "Etc/GMT+5"
    values = collection_values(planned, time_zone=time_zone)

    assert field_devices.deliver_collection(**values) == "recorded"
    audit = collection_events().get().after
    assert "delivery_id" not in audit
    assert audit["time_zone"] == (time_zone or "Etc/GMT+5")
    assert not FieldCollectionDelivery.objects.exists()


def test_legacy_receipt_remains_positionless_when_a_retry_adds_evidence(planned):
    values = collection_values(planned, delivery_id=uuid4())
    position = {
        "latitude": "90",
        "longitude": "-180",
        "accuracy_m": "0",
        "captured_at": "2025-01-06T14:15:06.789Z",
    }
    assert field_devices.deliver_collection(**values) == "recorded"
    assert field_devices.deliver_collection(**values, device_position=position) == "conflict"
    assert field_devices.deliver_collection(**values) == "replayed"
    assert "device_position" not in FieldCollectionDelivery.objects.get().event.after
    assert "device_position" not in delivery_conflicts().get().before
    assert delivery_conflicts().get().after["device_position"] == position


def test_delivery_keeps_the_original_outcome_after_its_sample_is_removed(planned, lab):
    actor, _, submission, sample = planned
    values = collection_values(planned, delivery_id=uuid4())
    assert field_devices.deliver_collection(**values) == "recorded"
    original = collection_events().get()
    submissions.delete_sample(
        actor=actor,
        submission_id=submission.pk,
        sample_id=sample.pk,
        expected_revision=current(submission),
    )
    revision = current(submission)

    assert field_devices.deliver_collection(**values) == "replayed"
    assert (
        field_devices.deliver_collection(**{**values, "collection_location": "Different port"})
        == "conflict"
    )
    conflict = delivery_conflicts().get(object_id=str(submission.pk))
    assert conflict.after["sample_id"] == sample.pk
    assert conflict.after["client_sample_id"] == sample.client_sample_id
    assert conflict.after["collection_location"] == "Different port"
    assert conflict.before["collection_location"] == original.after["collection_location"]
    assert conflict.before["original_event_id"] == str(original.pk)

    other_submission = draft(lab)
    with pytest.raises(SubmissionSample.DoesNotExist):
        field_devices.deliver_collection(**{**values, "submission_id": other_submission.pk})
    with pytest.raises(SubmissionSample.DoesNotExist):
        field_devices.deliver_collection(**{**values, "delivery_id": uuid4()})
    assert not submission.samples.exists()
    assert current(submission) == revision
    assert collection_events().count() == FieldCollectionDelivery.objects.count() == 1
    assert delivery_conflicts().count() == 1

    submissions.discard_draft(actor=actor, submission_id=submission.pk)
    with pytest.raises(Submission.DoesNotExist):
        field_devices.deliver_collection(**values)


@pytest.mark.parametrize(
    "field", ["collector_name", "expected_revision", "collected_at", "time_zone"]
)
def test_delivery_keeps_original_and_attempt_for_a_conflict(planned, field):
    actor, device, submission, sample = planned
    values = collection_values(planned, delivery_id=uuid4(), time_zone="America/New_York")
    replacement = {
        "collector_name": "Different sampler",
        "expected_revision": values["expected_revision"] + 1,
        "collected_at": values["collected_at"] - timedelta(seconds=1),
        "time_zone": "America/Detroit",
    }[field]

    assert field_devices.deliver_collection(**values) == "recorded"
    for _ in range(2):
        assert field_devices.deliver_collection(**{**values, field: replacement}) == "conflict"

    original = collection_events().get()
    conflict = delivery_conflicts().get()
    assert conflict.actor == actor
    assert conflict.object_id == str(submission.pk)
    for state in (conflict.before, conflict.after):
        assert state["original_event_id"] == str(original.pk)
        assert state["delivery_id"] == str(values["delivery_id"])
        assert state["field_device_id"] == device.pk
        assert state["sample_id"] == sample.pk
    field = "revision" if field == "expected_revision" else field
    original_value = original.before[field] if field == "revision" else original.after[field]
    attempted_value = replacement.isoformat() if isinstance(replacement, datetime) else replacement
    assert conflict.before[field] == original_value
    assert conflict.after[field] == attempted_value
    if field == "time_zone":
        assert conflict.before["collected_at"] == conflict.after["collected_at"]
    sample.refresh_from_db()
    assert sample.collector_name == "Actual sampler"
    assert sample.collected_at == values["collected_at"]
    assert current(submission) == values["expected_revision"] + 1
    assert FieldCollectionDelivery.objects.get().event == original
    assert field_devices.deliver_collection(**values) == "replayed"


def test_delivery_replays_the_key_for_a_historical_fixed_offset_zone(planned, monkeypatch):
    values = collection_values(planned, delivery_id=uuid4())

    def record_historical_zone(**event):
        event["after"]["time_zone"] = "-05"
        return record_event(**event)

    with monkeypatch.context() as patch:
        patch.setattr(field_devices, "record_event", record_historical_zone)
        assert field_devices.deliver_collection(**values) == "recorded"

    zone_key = "Etc/GMT+5"
    assert field_devices.deliver_collection(**values) == "replayed"
    assert field_devices.deliver_collection(**values, time_zone=zone_key) == "replayed"
    assert not delivery_conflicts().exists()

    retry = {**values, "collector_name": "Different sampler"}
    assert field_devices.deliver_collection(**retry) == "conflict"
    assert field_devices.deliver_collection(**retry, time_zone=zone_key) == "conflict"
    conflict = delivery_conflicts().get()
    assert conflict.before["time_zone"] == collection_events().get().after["time_zone"] == "-05"
    assert conflict.after["time_zone"] == zone_key


@pytest.mark.parametrize("same_target", [True, False])
def test_delivery_keeps_a_conflict_from_before_time_zone_selection_idempotent(
    planned, lab, settings, same_target
):
    settings.TIME_ZONE = "America/New_York"
    actor, device, submission, sample = planned
    values = collection_values(planned, delivery_id=uuid4())
    assert field_devices.deliver_collection(**values) == "recorded"
    event = collection_events().get()
    target = submission if same_target else draft(lab)
    target_sample = sample if same_target else add_sample(lab, target, client_sample_id="OTHER")
    target_revision = values["expected_revision"] if same_target else current(target)
    # Legacy conflicts recorded the details of the attempt but omitted the zone on both sides.
    original = {
        field: event.after[field]
        for field in (
            "sample_id",
            "client_sample_id",
            "submission_number",
            "collection_started_at",
            "collected_at",
            "collector_name",
            "collection_location",
        )
    }
    original.update(
        revision=event.before["revision"],
        submission_id=str(submission.pk),
        delivery_id=str(values["delivery_id"]),
        field_device_id=device.pk,
        original_event_id=str(event.pk),
    )
    refused = dict(
        original,
        submission_id=str(target.pk),
        submission_number=target.number,
        sample_id=target_sample.pk,
        client_sample_id=target_sample.client_sample_id,
        revision=target_revision,
        collector_name="Different sampler",
    )
    record_event(
        actor=actor,
        action=field_devices.COLLECTION_DELIVERY_CONFLICT,
        obj=target,
        before=original,
        after=refused,
    )

    retry = dict(
        values,
        submission_id=target.pk,
        sample_id=target_sample.pk,
        expected_revision=target_revision,
        collector_name=refused["collector_name"],
    )
    assert field_devices.deliver_collection(**retry) == "conflict"
    assert delivery_conflicts().count() == 1
    if same_target:
        assert field_devices.deliver_collection(**retry, time_zone=settings.TIME_ZONE) == "conflict"
        assert delivery_conflicts().count() == 1
    # The old cross-target evidence cannot establish that an explicit zone was the same.
    declared_zone = "America/Detroit" if same_target else settings.TIME_ZONE
    assert field_devices.deliver_collection(**retry, time_zone=declared_zone) == "conflict"
    assert delivery_conflicts().count() == 2
    conflict = delivery_conflicts().get(after__time_zone=declared_zone)
    assert conflict.before["time_zone"] == event.after["time_zone"]


@pytest.mark.parametrize("same_submission", [True, False])
def test_delivery_key_cannot_collect_a_different_owned_target(
    planned, lab, settings, same_submission
):
    settings.TIME_ZONE = "America/New_York"
    _, _, submission, sample = planned
    other_submission = submission if same_submission else draft(lab)
    other = add_sample(lab, other_submission, client_sample_id="OTHER-PLAN", collected_at=None)
    values = collection_values(planned, delivery_id=uuid4())
    assert field_devices.deliver_collection(**values, time_zone="America/Los_Angeles") == "recorded"
    revision = current(other_submission)

    assert (
        field_devices.deliver_collection(
            **{
                **values,
                "submission_id": other_submission.pk,
                "sample_id": other.pk,
                "expected_revision": revision,
            },
        )
        == "conflict"
    )

    conflict = delivery_conflicts().get(object_id=str(other_submission.pk))
    assert conflict.before["submission_id"] == str(submission.pk)
    assert conflict.before["sample_id"] == sample.pk
    assert conflict.before["client_sample_id"] == sample.client_sample_id
    assert conflict.before["time_zone"] == "America/Los_Angeles"
    assert conflict.after["submission_id"] == str(other_submission.pk)
    assert conflict.after["sample_id"] == other.pk
    assert conflict.after["client_sample_id"] == other.client_sample_id
    assert conflict.after["time_zone"] == "America/New_York"
    other.refresh_from_db()
    assert other.collected_at is None
    assert current(other_submission) == revision
    assert FieldCollectionDelivery.objects.count() == collection_events().count() == 1


def test_delivery_checks_account_device_and_sample_ownership_before_comparing(planned, lab):
    actor, device, submission, sample = planned
    other_client = lab["b"]["user"]
    other_device = field_devices.register_device(
        actor=other_client, browser_id=uuid4(), name="Other tablet"
    )
    other_submission = draft(lab, "b")
    other_sample = add_sample(lab, other_submission, key="b", collected_at=None)
    values = collection_values(planned, delivery_id=uuid4())
    assert field_devices.deliver_collection(**values) == "recorded"

    with pytest.raises(PermissionDenied):
        field_devices.deliver_collection(**{**values, "actor": lab["a"]["user"]})
    with pytest.raises(Submission.DoesNotExist):
        field_devices.deliver_collection(
            **{**values, "actor": other_client, "browser_id": other_device.browser_id}
        )
    with pytest.raises(Submission.DoesNotExist):
        field_devices.deliver_collection(
            **{**values, "submission_id": other_submission.pk, "sample_id": other_sample.pk}
        )
    with pytest.raises(SubmissionSample.DoesNotExist):
        field_devices.deliver_collection(**{**values, "sample_id": other_sample.pk})
    field_devices.revoke_device(actor=lab["custodian"], pk=device.pk, reason="Tablet replaced")
    with pytest.raises(PermissionDenied):
        field_devices.deliver_collection(**values)

    assert not delivery_conflicts().exists()
    assert current(submission) == values["expected_revision"] + 1
    assert (
        field_devices.deliver_collection(
            **collection_values(
                (other_client, other_device, other_submission, other_sample),
                delivery_id=values["delivery_id"],
            ),
        )
        == "recorded"
    )
    assert FieldCollectionDelivery.objects.filter(delivery_id=values["delivery_id"]).count() == 2
    assert collection_events().get(after__sample_id=sample.pk).actor == actor


def test_delivery_receipt_rolls_back_with_collection_and_audit(planned, monkeypatch):
    _, _, submission, sample = planned
    position = {
        "latitude": "-10.0123456789012345",
        "longitude": "180",
        "accuracy_m": "5e-324",
        "captured_at": "2025-01-06T14:15:06.789Z",
    }
    values = collection_values(planned, delivery_id=uuid4(), device_position=position)
    create_receipt = FieldCollectionDelivery.objects.create

    def fail_after_receipt_write(**kwargs):
        create_receipt(**kwargs)
        raise RuntimeError("receipt write failed")

    with monkeypatch.context() as patch:
        patch.setattr(FieldCollectionDelivery.objects, "create", fail_after_receipt_write)
        with pytest.raises(RuntimeError, match="receipt write failed"):
            field_devices.deliver_collection(**values)

    sample.refresh_from_db()
    assert sample.collected_at is None
    assert sample.planned_collection_on is not None
    assert current(submission) == values["expected_revision"]
    assert not collection_events().exists()
    assert not FieldCollectionDelivery.objects.exists()
    assert field_devices.deliver_collection(**values) == "recorded"
    assert FieldCollectionDelivery.objects.get().event.after["device_position"] == position


@pytest.mark.django_db(transaction=True)
def test_simultaneous_keyed_siblings_advance_the_shipment_once_each(planned, lab):
    _, _, shipment, first = planned
    second = add_sample(lab, shipment, client_sample_id="SIBLING-2", collected_at=None)
    third = add_sample(lab, shipment, client_sample_id="SIBLING-3", collected_at=None)
    first_values = collection_values(planned, delivery_id=uuid4())
    second_values = {**first_values, "sample_id": second.pk, "delivery_id": uuid4()}
    assert race(
        lambda: field_devices.deliver_collection(**first_values),
        lambda: field_devices.deliver_collection(**second_values),
    ) == ["recorded", "recorded"]

    revision = first_values["expected_revision"]
    assert current(shipment) == revision + 2
    assert sorted(collection_events().values_list("before__revision", "after__revision")) == [
        (revision, revision + 1),
        (revision + 1, revision + 2),
    ]
    for values in (first_values, second_values):
        assert field_devices.deliver_collection(**values) == "replayed"

    # Legacy unkeyed requests, future revisions and another key for an already
    # collected sample cannot use the sibling allowance.
    for overrides in (
        {"sample_id": third.pk, "delivery_id": None},
        {"sample_id": third.pk, "expected_revision": revision + 3},
        {"sample_id": third.pk, "expected_revision": 0},
        {"sample_id": first.pk},
    ):
        with pytest.raises(ValidationError, match="changed since you opened"):
            field_devices.deliver_collection(
                **{**first_values, "delivery_id": uuid4(), **overrides}
            )
    assert current(shipment) == revision + 2
    assert FieldCollectionDelivery.objects.count() == 2


@pytest.mark.django_db(transaction=True)
def test_simultaneous_retries_get_one_collection_and_one_receipt(planned):
    _, _, submission, sample = planned
    values = collection_values(planned, delivery_id=uuid4())

    assert sorted(race(*[lambda: field_devices.deliver_collection(**values)] * 2)) == [
        "recorded",
        "replayed",
    ]

    sample.refresh_from_db()
    assert sample.collected_at == values["collected_at"]
    assert current(submission) == values["expected_revision"] + 1
    assert FieldCollectionDelivery.objects.get().event == collection_events().get()
    assert not delivery_conflicts().exists()


@pytest.mark.django_db(transaction=True)
def test_two_devices_cannot_collect_the_same_planned_sample(planned, lab):
    _, _, submission, sample = planned
    coworker = lab["a"]["user"]
    second = field_devices.register_device(actor=coworker, browser_id=uuid4(), name="Phone")
    values = collection_values(planned)
    other_values = {
        **values,
        "actor": coworker,
        "browser_id": second.browser_id,
        "collector_name": "Second sampler",
    }
    outcomes = race(
        lambda: field_devices.record_collection(**values),
        lambda: field_devices.record_collection(**other_values),
    )

    sample.refresh_from_db()
    assert sum(isinstance(result, SubmissionSample) for result in outcomes) == 1
    assert sum(isinstance(result, ValidationError) for result in outcomes) == 1
    assert submission.samples.count() == 1
    assert current(submission) == values["expected_revision"] + 1
    assert collection_events().get().after["collector_name"] == sample.collector_name


@pytest.mark.django_db(transaction=True)
def test_collection_and_portal_submit_share_the_revision_lock(planned, lab):
    _, _, submission, sample = planned
    values = collection_values(planned)
    outcomes = race(
        lambda: field_devices.record_collection(**values),
        lambda: submissions.submit_submission(
            actor=lab["a"]["user"],
            submission_id=submission.pk,
            expected_revision=values["expected_revision"],
        ),
    )

    submission.refresh_from_db()
    sample.refresh_from_db()
    assert sum(isinstance(result, ValidationError) for result in outcomes) == 1
    if submission.status == Submission.Status.SUBMITTED:
        assert submission.revision == values["expected_revision"]
        assert sample.collected_at is None
        assert submission.snapshots.get().data["samples"][0]["collected_at"] is None
        assert not collection_events().exists()
    else:
        assert submission.status == Submission.Status.DRAFT
        assert submission.revision == values["expected_revision"] + 1
        assert sample.collected_at == values["collected_at"]
        assert not submission.snapshots.exists()
        assert collection_events().count() == 1
