import json

import pytest
from django.test import Client
from django.urls import reverse

from commercial import field_devices, submissions
from commercial.models import Submission

from .conftest import make_user
from .test_field_device_views import _register_browser
from .test_submissions import add_sample, current, draft

pytestmark = pytest.mark.django_db


def test_review_lists_the_whole_draft_before_explicit_send(client, lab):
    shipment = draft(lab, declared_seal_numbers="SEAL-123")
    portal = add_sample(lab, shipment, client_sample_id="PORTAL-GRAB")
    pending = add_sample(
        lab, shipment, client_sample_id="FIELD-GRAB", collected_at=None, tests=("nitrate",)
    )
    device = _register_browser(client, lab["a"]["user"])
    prepare = reverse("field:prepare-shipment", args=[shipment.pk])
    path = reverse("field:review-shipment", args=[shipment.pk])
    detail = reverse("client_commercial:submission-detail", args=[shipment.pk])

    assert f'href="{path}"'.encode() in client.get(prepare).content
    assert f'href="{prepare}"'.encode() in client.get(detail).content
    first_revision = current(shipment)
    blocked = client.get(path, {"expected_revision": first_revision})
    assert blocked.status_code == 200 and "no-store" in blocked["Cache-Control"]
    assert blocked.context["submit_blocker"]
    assert b'<button class="btn btn-primary" type="button" disabled' in blocked.content
    assert [sample["id"] for sample in blocked.context["declaration"]["samples"]] == [
        portal.pk,
        pending.pk,
    ]
    assert b"Not collected yet" in blocked.content
    assert client.post(path, {"expected_revision": first_revision})["Location"] == path
    assert not shipment.snapshots.exists()

    collection = reverse("field:collect-sample", args=[shipment.pk, pending.pk])
    recorded = client.post(
        collection,
        {
            "expected_revision": first_revision,
            "time_zone": "America/Los_Angeles",
            "collected_at": "2025-01-06 09:15",
            "collector_name": "Jordan Sampler",
            "collection_location": "Outfall grab point",
            "device_position": json.dumps(
                {
                    "latitude": "0.123456789",
                    "longitude": "-0.23456789",
                    "accuracy_m": "4.25",
                    "captured_at": "2025-01-06T17:14:55.400Z",
                }
            ),
        },
    )
    assert recorded.status_code == 302
    completed_detail = client.get(detail)
    assert f'href="{path}"'.encode() in completed_detail.content
    assert f'href="{prepare}"'.encode() in completed_detail.content
    assert not shipment.snapshots.exists()

    ready = client.get(path)
    assert ready.status_code == 200 and ready.context["submit_blocker"] is None
    assert client.head(path).status_code == 200
    assert ready.context["submit_form"]["expected_revision"].value() == current(shipment)
    prepared = client.get(prepare)
    assert prepared.context["samples"] == []
    assert prepared.context["declaration"] == ready.context["declaration"]
    assert b"Prepared shipment declaration" in prepared.content
    assert b"Read-only copy of the draft as saved at the laboratory" in prepared.content
    assert f'action="{path}"'.encode() not in prepared.content
    for sample in (portal, pending):
        edit_url = reverse("client_commercial:sample-edit", args=[shipment.pk, sample.pk])
        assert f'href="{edit_url}"'.encode() not in prepared.content
    for expected in (
        "PORTAL-GRAB",
        "FIELD-GRAB",
        "America/Los_Angeles",
        "2025-01-06 09:15 UTC-08:00",
        "Jordan Sampler",
        "Outfall grab point",
        "0.123456789",
        "-0.23456789",
        "4.25",
        "2025-01-06T17:14:55.400Z",
        "250 mL HDPE",
        f"PLN-{shipment.pk}-{pending.pk}-02",
        "Nitrate · SYN-M (1)",
        "SEAL-123",
        device.name,
    ):
        assert expected.encode() in ready.content
        assert expected.encode() in prepared.content
    assert not shipment.snapshots.exists()

    sent = client.post(path, {"expected_revision": current(shipment)}, follow=True)
    assert sent.redirect_chain == [(detail, 302)]
    assert b"Download paper custody sheet" in sent.content
    assert b"Shipment submitted for laboratory review." in sent.content
    assert shipment.snapshots.get().data["samples"] == ready.context["declaration"]["samples"]
    assert client.get(path)["Location"] == detail


def test_send_requires_csrf_and_the_revision_the_sampler_reviewed(lab, settings):
    shipment = draft(lab)
    add_sample(lab, shipment)
    client = Client(enforce_csrf_checks=True)
    actor = lab["a"]["user"]
    client.force_login(actor)
    registration_path = reverse("field:device")
    client.get(registration_path)
    csrf = client.cookies[settings.CSRF_COOKIE_NAME].value
    headers = {"X-CSRFToken": csrf}
    assert (
        client.post(registration_path, {"name": "Field tablet"}, headers=headers).status_code == 302
    )
    path = reverse("field:review-shipment", args=[shipment.pk])
    reviewed = client.get(path).context["submit_form"]["expected_revision"].value()
    assert client.post(path, {"expected_revision": reviewed}).status_code == 403
    assert client.post(path, {}, headers=headers)["Location"] == path
    assert not shipment.snapshots.exists()

    updated = submissions.update_submission(
        actor=actor,
        submission_id=shipment.pk,
        expected_revision=reviewed,
        project=shipment.project,
        coc_reference="COC-CORRECTION",
    )
    stale = client.post(path, {"expected_revision": reviewed}, headers=headers, follow=True)
    assert stale.redirect_chain == [(path, 302)]
    assert b"This submission changed." in stale.content
    assert b"COC-CORRECTION" in stale.content
    assert stale.context["submit_form"]["expected_revision"].value() == updated.revision
    assert not shipment.snapshots.exists()


def test_review_and_send_require_an_active_registration_for_the_authenticated_client(client, lab):
    shipment = draft(lab)
    add_sample(lab, shipment)
    path = reverse("field:review-shipment", args=[shipment.pk])
    registration = reverse("field:device")
    payload = {"expected_revision": current(shipment)}

    assert client.get(path).status_code == 302
    client.force_login(lab["custodian"])
    assert client.get(path).status_code == 403
    assert client.post(path, payload).status_code == 403

    device = _register_browser(client, lab["a"]["user"])
    client.force_login(make_user("same_client", client=lab["a"]["client"]))
    assert client.get(path)["Location"] == registration
    assert client.post(path, payload)["Location"] == registration

    _register_browser(client, lab["b"]["user"])
    assert client.get(path).status_code == 404
    assert client.post(path, payload).status_code == 404

    client.force_login(lab["a"]["user"])
    assert client.get(path).status_code == 200
    field_devices.revoke_device(actor=lab["admin"], pk=device.pk, reason="Synthetic retirement")
    assert client.get(path)["Location"] == registration
    assert client.post(path, payload)["Location"] == registration
    shipment.refresh_from_db()
    assert shipment.status == Submission.Status.DRAFT
    assert not shipment.snapshots.exists()
