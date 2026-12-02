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
from commercial.models import Submission, SubmissionSample
from core.models import AuditEvent
from receipt.models import Sample

from .conftest import CONTAINERS, make_user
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
