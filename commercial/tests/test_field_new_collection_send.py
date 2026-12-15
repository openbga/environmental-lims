"""Send a new offline field collection after reconnecting (#214)."""

import uuid
from datetime import UTC, datetime

import pytest
from django.test import Client
from django.urls import reverse

from catalog.models import TestDefinition
from commercial import field_devices, submissions
from commercial.field_collection_access import RECORDED_HEADER, SCOPE_HEADER, STATE_HEADER
from commercial.field_new_collections import NEW_COLLECTION_CONFLICT
from commercial.models import FieldCollectionDelivery, Submission, SubmissionSnapshot
from core.models import AuditEvent

from .conftest import make_user

pytestmark = pytest.mark.django_db

SEND = reverse("field:send-new-collection")
SAMPLE_ID = "SYN-UNPLANNED-214"
FUTURE = "Collection time cannot be in the future."
NO_START = "Composite samples need a collection start time."
SKIPPED = "The clock change skipped this local time. Enter the actual collection time."


def register(client, user):
    # Sending needs the registration only, not the offline window, so no sign-in form is used
    # (repeated sign-ins would meet the account rate limit shared by the whole test run).
    client.force_login(user)
    path = reverse("field:device")
    client.get(path)
    assert client.post(path, {"name": "Field tablet"}).status_code == 302
    page = client.get(path)
    return page.context["device"], page.context["field_scope"]


def entry(project, tests, **overrides):
    """The saved entry as the browser sends it: the form's own field names."""
    data = {
        "project": str(project.pk),
        "delivery_id": str(uuid.uuid4()),
        "client_sample_id": SAMPLE_ID,
        "sample_type": "sample",
        "collection_type": "grab",
        "matrix": "water",
        "source_type": "surface_water",
        "time_zone": "America/Chicago",
        "collected_at": "2025-01-15T08:45",
        "collector_name": "Example field sampler",
        "collection_location": "Synthetic creek footbridge",
        "tests": [str(test.pk) for test in tests],
        "containers-TOTAL_FORMS": "1",
        "containers-INITIAL_FORMS": "0",
        "containers-MIN_NUM_FORMS": "1",
        "containers-MAX_NUM_FORMS": "20",
        "containers-0-description": "1 L plastic (HDPE)",
        "containers-0-preservation": "HNO3 (nitric acid)",
        "containers-0-quantity": "2",
        "device_sent_at": "2025-01-16T10:00:00.000Z",
        "device_utc_offset_minutes": "-360",
    }
    data.update(overrides)
    return data


def send(client, scope, data):
    return client.post(SEND, data, headers={SCOPE_HEADER: scope})


@pytest.fixture
def sampler(lab):
    client = Client()
    device, scope = register(client, lab["a"]["user"])
    return client, device, scope


def records():
    return (
        Submission.objects.count(),
        SubmissionSnapshot.objects.count(),
        FieldCollectionDelivery.objects.count(),
        AuditEvent.objects.filter(object_type="commercial.submission").count(),
    )


def test_sending_freezes_one_submitted_version_intake_can_accept_and_receive(lab, sampler):
    client, device, scope = sampler
    account = lab["a"]
    lead, copper = lab["tests"]["lead"], lab["tests"]["copper"]
    data = entry(account["project"], [copper, lead])

    response = send(client, scope, data)

    assert response.status_code == 200, response.content
    submission = Submission.objects.get()
    assert response.json() == {
        "state": "recorded",
        "submission": submission.number,
        "url": reverse("client_commercial:submission-detail", args=[submission.pk]),
    }
    assert response[RECORDED_HEADER] == data["delivery_id"]
    assert submission.status == Submission.Status.SUBMITTED
    assert submission.project == account["project"] and submission.client == account["client"]
    assert submission.coc_reference == submission.number
    assert submission.created_by == account["user"]
    [snapshot] = submission.snapshots.all()
    assert snapshot.submitted_by == account["user"]
    assert snapshot.data["field_submission"] == {
        "field_device_id": device.pk,
        "field_device_name": device.name,
        "delivery_id": data["delivery_id"],
    }
    assert snapshot.data["project"] == {
        "id": account["project"].pk,
        "name": account["project"].name,
    }
    [sample] = snapshot.data["samples"]
    assert sample["client_sample_id"] == SAMPLE_ID
    assert (sample["matrix"], sample["source_type"]) == ("water", "surface_water")
    assert (sample["sample_type"], sample["collection_type"]) == ("sample", "grab")
    # The site zone and its local time are frozen as the sampler entered them.
    assert sample["collection_time_zone"] == "America/Chicago"
    assert sample["collected_at"] == {
        "iso": "2025-01-15T08:45:00-06:00",
        "display": "2025-01-15 08:45 UTC-06:00",
    }
    assert sample["collection_started_at"] is None
    assert sample["collector_name"] == "Example field sampler"
    assert sample["collection_location"] == "Synthetic creek footbridge"
    assert sorted(test["id"] for test in sample["tests"]) == sorted([lead.pk, copper.pk])
    assert [
        (row["description"], row["preservation"], row["quantity"]) for row in sample["containers"]
    ] == [("1 L plastic (HDPE)", "HNO3 (nitric acid)", 2)]

    # One keyed delivery on the collection event, with the device clock comparison.
    delivery = FieldCollectionDelivery.objects.get()
    assert (delivery.device, str(delivery.delivery_id)) == (device, data["delivery_id"])
    assert delivery.event.action == "submission.sample_collected"
    assert delivery.event.object_id == str(submission.pk)
    assert delivery.event.after["delivery_clock"]["device_utc_offset_minutes"] == -360
    actions = list(
        AuditEvent.objects.filter(
            object_type="commercial.submission", object_id=str(submission.pk)
        ).values_list("action", flat=True)
    )
    assert sorted(actions) == sorted(
        [
            "submission.created",
            "submission.sample_saved",
            "submission.sample_collected",
            "submission.submitted",
        ]
    )
    submitted = AuditEvent.objects.get(action="submission.submitted")
    assert submitted.after["field_device_name"] == device.name

    # Intake reviews it like any submission and receives the sample with the declaration.
    staff = Client()
    staff.force_login(lab["custodian"])
    detail = staff.get(reverse("commercial:submission-detail", args=[submission.pk]))
    assert detail.status_code == 200
    assert f"submitted from field device {device.name}".encode() in detail.content
    submissions.accept_submission(
        actor=lab["custodian"], submission_id=submission.pk, snapshot_number=1
    )
    expected = submission.samples.get()
    receive = staff.get(reverse("commercial:submission-receive", args=[submission.pk, expected.pk]))
    assert receive.status_code == 200
    initial = receive.context["form"].initial
    assert initial["client_sample_id"] == SAMPLE_ID
    assert initial["collected_at"] == datetime(2025, 1, 15, 14, 45, tzinfo=UTC)
    assert initial["collector_name"] == "Example field sampler"
    assert sorted(initial["tests"]) == sorted([lead.pk, copper.pk])
    assert not expected.sample_id  # no sample ID or custody event before physical receipt


def test_composite_with_a_repeated_local_time_keeps_the_chosen_occurrence(lab, sampler):
    client, _, scope = sampler
    lead = lab["tests"]["lead"]
    data = entry(
        lab["a"]["project"],
        [lead],
        collection_type="composite",
        collection_started_at="2024-11-03T00:30",
        collected_at="2024-11-03T01:30",
    )
    response = send(client, scope, data)
    assert response.status_code == 422
    assert response.json()["problems"] == [
        {
            "field": "collected_at",
            "label": "Collected at",
            "messages": [
                "This local time occurs twice in America/Chicago. Choose the actual occurrence."
            ],
        }
    ]
    assert Submission.objects.count() == 0

    data["collected_at_occurrence"] = "America/Chicago 2024-11-03T07:30:00+00:00"
    response = send(client, scope, data)
    assert response.status_code == 200, response.content
    [sample] = Submission.objects.get().snapshots.get().data["samples"]
    assert sample["collected_at"]["iso"] == "2024-11-03T01:30:00-06:00"
    assert sample["collection_started_at"]["iso"] == "2024-11-03T00:30:00-05:00"


def test_lost_confirmation_resent_returns_the_same_submission(lab, sampler):
    client, _, scope = sampler
    data = entry(lab["a"]["project"], [lab["tests"]["lead"]])
    first = send(client, scope, data)
    assert first.status_code == 200
    counts = records()

    again = send(client, scope, {**data, "device_sent_at": "2025-01-16T11:00:00.000Z"})

    assert again.status_code == 200
    assert again.json() == {**first.json(), "state": "replayed"}
    assert records() == counts


def test_retry_after_the_test_was_retired_still_confirms_the_original(lab, sampler):
    client, _, scope = sampler
    lead = lab["tests"]["lead"]
    data = entry(lab["a"]["project"], [lead])
    assert send(client, scope, data).status_code == 200
    TestDefinition.objects.filter(pk=lead.pk).update(is_active=False)
    lab["a"]["project"].is_active = False
    lab["a"]["project"].save()

    again = send(client, scope, data)

    assert again.status_code == 200 and again.json()["state"] == "replayed"


def test_changed_content_under_the_same_identity_keeps_the_original(lab, sampler):
    client, _, scope = sampler
    data = entry(lab["a"]["project"], [lab["tests"]["lead"]])
    assert send(client, scope, data).status_code == 200
    submission = Submission.objects.get()
    original = submission.snapshots.get().data
    changed = {**data, "collector_name": "Another sampler", "collected_at": "2025-01-15T09:15"}

    response = send(client, scope, changed)

    assert response.status_code == 409
    body = response.json()
    assert body["state"] == "delivery-conflict" and body["submission"] == submission.number
    assert submission.number in body["error"]
    assert submission.snapshots.get().data == original
    assert submission.samples.get().collector_name == "Example field sampler"
    conflict = AuditEvent.objects.get(action=NEW_COLLECTION_CONFLICT)
    assert conflict.actor == lab["a"]["user"]
    assert conflict.before["collector_name"] == "Example field sampler"
    assert conflict.after["collector_name"] == "Another sampler"
    assert conflict.after["collected_at"] == "2025-01-15T15:15:00+00:00"
    assert conflict.after["delivery_id"] == data["delivery_id"]

    # The same refused attempt is recorded once; a different one is recorded too.
    assert send(client, scope, changed).status_code == 409
    assert AuditEvent.objects.filter(action=NEW_COLLECTION_CONFLICT).count() == 1
    other_tests = {**data, "tests": [str(lab["tests"]["copper"].pk)]}
    assert send(client, scope, other_tests).status_code == 409
    assert AuditEvent.objects.filter(action=NEW_COLLECTION_CONFLICT).count() == 2
    assert Submission.objects.count() == 1

    # Intake sees what was originally recorded beside the refused retry.
    staff = Client()
    staff.force_login(lab["custodian"])
    page = staff.get(reverse("commercial:submission-detail", args=[submission.pk]))
    content = page.content.decode()
    assert "Field collection retry refused" in content
    assert "Another sampler" in content and "Example field sampler" in content
    assert "Collected at (UTC)" in content


@pytest.mark.parametrize(
    ("change", "field", "message"),
    [
        ("retire_test", "tests", "A chosen test is no longer offered by the laboratory."),
        ("retire_method", "tests", "A chosen test is no longer offered by the laboratory."),
        ("deactivate_project", "project", "This project is inactive; contact the laboratory."),
        ("deactivate_client", "project", "This project is inactive; contact the laboratory."),
    ],
)
def test_retired_test_or_inactive_project_refuses_the_send_and_records_nothing(
    lab, sampler, change, field, message
):
    client, _, scope = sampler
    lead = lab["tests"]["lead"]
    project = lab["a"]["project"]
    if change == "retire_test":
        TestDefinition.objects.filter(pk=lead.pk).update(is_active=False)
    elif change == "retire_method":
        lead.method.is_active = False
        lead.method.save()
    elif change == "deactivate_project":
        project.is_active = False
        project.save()
    else:
        project.client.is_active = False
        project.client.save()
    before = records()

    response = send(client, scope, entry(project, [lead]))

    assert response.status_code == 422
    body = response.json()
    assert body["state"] == "collection-invalid"
    assert any(
        problem["field"] == field and message in problem["messages"] for problem in body["problems"]
    ), body
    assert records() == before


@pytest.mark.parametrize(
    ("overrides", "field", "message"),
    [
        ({"collected_at": "2999-01-01T08:00"}, "collected_at", FUTURE),
        (
            {"collection_type": "composite", "collection_started_at": "2025-01-15T09:00"},
            "collection_started_at",
            "Start must not be after the end time.",
        ),
        ({"collection_type": "composite"}, "collection_started_at", NO_START),
        ({"collected_at": "2025-03-09T02:30"}, "collected_at", SKIPPED),
        ({"source_type": "sediment"}, "source_type", "This source does not belong to Water."),
        ({"time_zone": "Mars/Base"}, "time_zone", "Choose a time zone from the list."),
        ({"client_sample_id": ""}, "client_sample_id", "This field is required."),
        ({"containers-0-quantity": "21"}, "__all__", None),
    ],
)
def test_the_server_rechecks_the_saved_entry(lab, sampler, overrides, field, message):
    client, _, scope = sampler
    before = records()
    response = send(client, scope, entry(lab["a"]["project"], [lab["tests"]["lead"]], **overrides))
    assert response.status_code == 422
    problems = {problem["field"]: problem["messages"] for problem in response.json()["problems"]}
    assert field in problems, problems
    if message:
        assert message in problems[field]
    assert records() == before


def test_a_test_for_another_matrix_is_refused(lab, sampler):
    client, _, scope = sampler
    response = send(client, scope, entry(lab["a"]["project"], [lab["tests"]["soil_lead"]]))
    assert response.status_code == 422
    [problem] = response.json()["problems"]
    assert problem["field"] == "tests"
    assert problem["messages"][0].startswith("These tests do not match Water:")


def test_another_client_cannot_send_to_a_project_it_does_not_own(lab):
    other = Client()
    _, scope = register(other, lab["b"]["user"])
    before = records()
    response = send(other, scope, entry(lab["a"]["project"], [lab["tests"]["lead"]]))
    assert response.status_code == 404
    assert response.json()["state"] == "project-unavailable"
    assert records() == before


def test_only_the_registration_that_saved_it_can_send(lab, sampler):
    client, device, scope = sampler
    data = entry(lab["a"]["project"], [lab["tests"]["lead"]])
    other = Client()
    _, other_scope = register(other, lab["b"]["user"])
    # Another client's scope on this browser, and this scope on another client's browser.
    for http, value in ((client, other_scope), (other, scope)):
        response = send(http, value, data)
        assert response.status_code == 403
        assert response[STATE_HEADER] == "scope-mismatch"
    assert records() == (0, 0, 0, 0)


def test_a_revoked_browser_cannot_send(lab, sampler):
    client, device, scope = sampler
    field_devices.revoke_device(actor=lab["custodian"], pk=device.pk, reason="Lost tablet")
    before = records()
    response = send(client, scope, entry(lab["a"]["project"], [lab["tests"]["lead"]]))
    assert response.status_code == 403
    assert response[STATE_HEADER] == "registration-revoked"
    assert records() == before


def test_sign_in_staff_and_method_rules(lab, sampler):
    _, _, scope = sampler
    data = entry(lab["a"]["project"], [lab["tests"]["lead"]])
    anonymous = Client()
    response = anonymous.post(SEND, data, headers={SCOPE_HEADER: scope})
    assert response.status_code == 401 and response[STATE_HEADER] == "sign-in-required"
    staff = Client()
    staff.force_login(make_user("intake_send", "custodian"))
    response = staff.post(SEND, data, headers={SCOPE_HEADER: scope})
    assert response.status_code == 403 and response[STATE_HEADER] == "registration-required"
    client, _, _ = sampler
    assert client.get(SEND).status_code == 405
    assert send(client, scope, {**data, "project": "x"}).status_code == 400
    assert send(client, scope, {**data, "delivery_id": "not-a-uuid"}).status_code == 422
    assert records() == (0, 0, 0, 0)


def test_csrf_is_required(lab):
    signed_in = Client()
    _, scope = register(signed_in, lab["a"]["user"])
    client = Client(enforce_csrf_checks=True)
    client.cookies = signed_in.cookies
    response = client.post(
        SEND, entry(lab["a"]["project"], [lab["tests"]["lead"]]), headers={SCOPE_HEADER: scope}
    )
    assert response.status_code == 403
    assert Submission.objects.count() == 0
