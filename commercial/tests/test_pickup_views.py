import json

import pytest
from django.db import transaction
from django.urls import reverse

from commercial import direct_handover, field_devices, pickups, submissions
from commercial.models import Submission
from commercial.selectors import history
from core.lab_access import add_lab
from core.models import Lab
from core.workspaces import lab_scope
from reporting.tests.test_multi_lab import owner as owner
from reporting.tests.test_multi_lab import web_role as web_role

from .test_field_device_views import _register_browser
from .test_pickups import COURIER, NUMBER, lookup, staff
from .test_pickups import remote as remote
from .test_pickups import shipment as shipment
from .test_submissions import add_sample, draft, submit

pytestmark = pytest.mark.django_db


def test_field_match_intake_retry_and_receipt_are_separate(client, lab, shipment, remote):
    path = reverse("field:pickup", args=[shipment.pk])
    detail = reverse("client_commercial:submission-detail", args=[shipment.pk])
    intake = reverse("commercial:submission-pickup", args=[shipment.pk])
    review = reverse("commercial:submission-detail", args=[shipment.pk])
    client.force_login(lab["b"]["user"])
    assert (
        client.get(path).status_code == client.post(path, {"action": "browse"}).status_code == 404
    )
    client.force_login(lab["a"]["user"])
    assert client.get(path).url == reverse("field:device")
    device = _register_browser(client, lab["a"]["user"])
    assert path.encode() in client.get(detail).content
    assert client.get(intake).status_code == 403
    form = client.get(path)
    assert form.status_code == 200 and not remote["calls"]
    token = form.context["form"]["state"].value()
    remote["orders"] = []
    assert (
        b'href="https://ops.example.invalid/portal/request/collect/"'
        in client.post(path, {"action": "browse", "state": token}).content
    )
    result = client.post(path, {"action": "check", "reference": NUMBER, "state": token})
    assert COURIER not in result.content.decode() and b"Staff only value" not in result.content
    [option] = result.context["options"]
    assert option["number"] == NUMBER and b"Confirm pickup" in result.content
    assert client.post(path, {"confirm": option["token"]}).url == detail
    for url in (path, detail):
        response = client.get(url)
        assert b"Custody link pending" in response.content
        assert (
            b"Retry custody link" not in response.content
            and COURIER not in response.content.decode()
        )
    assert history(shipment).get(action=pickups.MATCHED).after["field_device_id"] == device.pk
    assert client.post(path, {"action": "retry"}).status_code == 200
    assert not pickups.details(shipment)["linked"]
    client.force_login(lab["analyst"])
    assert client.post(intake, {"action": "retry"}).status_code == 403
    client.force_login(lab["custodian"])
    assert client.get(path).status_code == 403
    listing = reverse("commercial:submission-list")
    pending = client.get(listing, {"pickup_link": "pending"})
    assert pending.context["page_obj"].object_list[0].pk == shipment.pk
    assert b"Pickup link" in pending.content
    assert intake.encode() in client.get(review).content
    assert b"Retry custody link" in client.get(intake).content
    assert client.post(intake, {"action": "retry"}).url == review
    assert not client.get(listing, {"pickup_link": "pending"}).context["page_obj"]
    assert client.post(intake, {"action": "refresh"}).url == review
    assert b"Custody link confirmed" in client.get(review).content
    sample = shipment.samples.get()
    receive = reverse("commercial:submission-receive", args=[shipment.pk, sample.pk])
    remote["calls"].clear()
    response = client.get(receive)
    for value in (
        COURIER,
        NUMBER,
        "2026-12-15 12:14",
        "North station",
        "Containers",
        "Last checked",
    ):
        assert value in response.content.decode()
    assert response.context["form"]["relinquished_by"].value() == COURIER
    attempt = client.post(receive, {"relinquished_by": "Different person"})
    assert attempt.context["form"]["relinquished_by"].value() == "Different person"
    event = direct_handover.record_handover(
        actor=device.owner,
        browser_id=device.browser_id,
        submission_id=shipment.pk,
        snapshot_number=1,
        sample_id=sample.pk,
        condition="Intact",
    )
    assert (
        client.get(receive).context["form"]["relinquished_by"].value()
        == event.after["sampler_name"]
    )
    assert not remote["calls"]


def test_form_shows_the_reference_that_its_state_can_replace(
    client, lab, shipment, remote, monkeypatch
):
    client.force_login(lab["custodian"])
    path = reverse("commercial:submission-pickup", args=[shipment.pk])
    who = staff(lab, shipment)

    def save(number, state):
        pickups.record_manual(**who, number=number, token=state)

    save("Original", client.get(path).context["form"]["state"].value())
    old = client.get(path).context["form"]["state"].value()
    lock = pickups._locked

    def correct_before_lock(*args, **kwargs):
        monkeypatch.setattr(pickups, "_locked", lock)
        save("Corrected", old)
        return lock(*args, **kwargs)

    monkeypatch.setattr(pickups, "_locked", correct_before_lock)
    response = client.get(path)
    assert response.context["pickup"]["number"] == "Corrected"
    assert response.context["form"]["reference"].value() == "Corrected"
    for action in ("browse", "check", "manual"):
        stale = client.post(path, {"action": action, "state": old, "reference": NUMBER})
        assert pickups.RECHECK in stale.content.decode()
        assert not stale.context["options"] and not remote["calls"]
    assert pickups.details(shipment)["number"] == "Corrected"
    save("Final", response.context["form"]["state"].value())
    assert pickups.details(shipment)["number"] == "Final"


def test_typed_reference_no_connection_and_inactive_browser(
    client, lab, shipment, remote, settings
):
    settings.LAB_OPS_PICKUP_TOKEN = ""
    path = reverse("field:pickup", args=[shipment.pk])
    device = _register_browser(client, lab["a"]["user"])
    get = client.get(path)
    assert b'name="action" value="check"' not in get.content
    assert b'name="action" value="browse"' not in get.content
    payload = {
        "action": "manual",
        "reference": "External 77",
        "state": get.context["form"]["state"].value(),
    }
    assert client.post(path, payload).status_code == 302
    assert b"External 77" in client.get(path).content
    field_devices.revoke_device(actor=lab["pm"], pk=device.pk, reason="Replaced")
    assert client.post(path, payload).url == reverse("field:device")
    client.force_login(lab["pm"])
    sample = shipment.samples.get()
    receipt = client.get(reverse("commercial:submission-receive", args=[shipment.pk, sample.pk]))
    assert b"External 77" in receipt.content and not remote["calls"]
    assert not receipt.context["form"]["relinquished_by"].value()


def test_missing_code_and_unreachable_lookup_keep_typed_input(client, lab, shipment, remote):
    path = reverse("commercial:submission-pickup", args=[shipment.pk])
    client.force_login(lab["custodian"])
    get = client.get(path)
    token = get.context["form"]["state"].value()
    remote["status"] = 503
    response = client.post(path, {"state": token, "action": "check", "reference": NUMBER})
    assert b"Cannot check pickups" in response.content
    assert response.context["form"]["reference"].value() == NUMBER
    assert not pickups.details(shipment)
    assert (
        client.post(path, {"state": token, "action": "manual", "reference": NUMBER}).status_code
        == 302
    )
    assert pickups.details(shipment)["manual"] and not remote["links"]
    shipment.client.account_number = ""
    shipment.client.save()
    assert b"account code" in client.post(path, {"action": "browse"}).content


def test_no_courier_and_closed_request_preserve_receipt(client, lab, shipment, remote):
    who = staff(lab, shipment)
    remote["ticket"]["fields"] = {}
    [option], _ = lookup(**who)
    pickups.check(**who, option=option["token"])
    remote["ticket"]["status"] = "resolved"
    client.force_login(lab["pm"])
    path = reverse("commercial:submission-pickup", args=[shipment.pk])
    assert client.post(path, {"action": "refresh"}).status_code == 302
    receipt = client.get(
        reverse("commercial:submission-receive", args=[shipment.pk, shipment.samples.get().pk])
    )
    assert not receipt.context["form"]["relinquished_by"].value()
    assert b"Resolved" in receipt.content
    assert Submission.objects.get(pk=shipment.pk).status == "accepted"


@pytest.mark.parametrize("cancel", [True, False])
def test_pending_link_is_recoverable_after_return_or_cancellation(
    client, lab, shipment, remote, cancel
):
    if not cancel:
        shipment = draft(lab)
        add_sample(lab, shipment)
        submit(lab, shipment)
        shipment.refresh_from_db()
    args = staff(lab, shipment)
    [option], _ = lookup(**args)
    pickups.check(**args, option=option["token"])
    assert not pickups.send_link(**args)
    if cancel:
        submissions.cancel_expected_submission(
            actor=lab["custodian"],
            submission_id=shipment.pk,
            expected_revision=shipment.revision,
            reason="Never arrived",
        )
    else:
        submissions.return_submission(
            actor=lab["custodian"],
            submission_id=shipment.pk,
            snapshot_number=1,
            reason="Correct location",
        )
    shipment.refresh_from_db()
    assert shipment.status == ("cancelled" if cancel else "returned")
    before = shipment.revision, shipment.status, shipment.order_id
    client.force_login(lab["custodian"])
    path = reverse("commercial:submission-pickup", args=[shipment.pk])
    detail = reverse("commercial:submission-detail", args=[shipment.pk])
    assert path.encode() in client.get(detail).content
    form = client.get(path)
    assert b'value="retry"' in form.content and b'value="refresh"' not in form.content
    assert client.post(path, {"action": "refresh"}).status_code == 200
    assert not history(shipment).filter(action=pickups.UPDATED).exists()
    assert client.post(path, {"action": "retry"}).url == detail
    assert len(remote["links"]) == 1 and pickups.details(shipment)["linked"]
    shipment.refresh_from_db()
    assert (shipment.revision, shipment.status, shipment.order_id) == before
    if cancel:
        assert shipment.order.is_cancelled
    assert path.encode() not in client.get(detail).content


def test_last_checked_time_belongs_to_lab_ops_read_not_the_later_audit_insert(
    lab, shipment, remote
):
    from datetime import timedelta

    args = staff(lab, shipment)
    pickups.record_manual(**args, number="Example", token=pickups.edit_state(**args).token)
    manual = history(shipment).get(action=pickups.MANUAL)
    assert pickups.details(shipment)["at"] == manual.occurred_at
    [option], _ = lookup(**args)
    pickups.check(**args, option=option["token"])
    pickups.check(**args)
    for action in (pickups.MATCHED, pickups.UPDATED):
        event = history(shipment).get(action=action)
        checked = event.occurred_at - timedelta(minutes=3)
        event.after["checked_at"] = checked.isoformat()
        assert pickups.details(shipment, events=[event])["at"] == checked


@pytest.mark.django_db(transaction=True)
def test_multi_lab_pickup_link_waits_for_commit(client, lab, shipment, remote, owner, web_role):
    main = Lab.objects.create(name="Main")
    west = add_lab(actor=owner, lab=Lab(name="West"))
    actor = lab["custodian"]
    client.force_login(actor)
    path = reverse("commercial:submission-pickup", args=[shipment.pk])
    token = client.get(path).context["form"]["state"].value()
    result = client.post(path, {"action": "check", "reference": NUMBER, "state": token})
    data = {"confirm": result.context["options"][0]["token"]}
    with transaction.atomic():
        assert client.post(path, data).status_code == 302
        transaction.set_rollback(True)
    assert not remote["links"]
    with lab_scope(actor, main.pk):
        assert not pickups.details(shipment)

    page = client.post(path, data, follow=True)
    assert b"Custody link pending" in page.content and len(remote["links"]) == 1
    page = client.post(path, {"action": "retry"}, follow=True)
    assert b"Custody link confirmed" in page.content
    with lab_scope(actor, main.pk):
        assert history(shipment).get(action=pickups.LINKED).actor == actor
    assert len(remote["links"]) == 1

    url = json.loads(next(iter(remote["links"].values())))["url"]
    link = url.removeprefix("https://lab.example.invalid")
    west.members.add(actor)
    assert client.post(reverse("switch-lab", args=[west.pk])).status_code == 302
    confirmation = client.get(link)
    assert confirmation.status_code == 200 and confirmation.wsgi_request.lab == west
    assert b"Switch to Main" in confirmation.content
    assert shipment.number.encode() not in confirmation.content
    main.members.remove(actor)
    assert client.post(link, {"switch_to": main.pk}).status_code == 404
    assert client.get(link).status_code == 404
    main.members.add(actor)
    assert client.post(link, {"switch_to": main.pk}).url == link
    assert client.get(link).context["submission"] == shipment


@pytest.mark.django_db(transaction=True)
def test_sampler_revoked_before_commit_leaves_pickup_pending(
    client, lab, shipment, remote, owner, web_role
):
    main = Lab.objects.create(name="Main")
    add_lab(actor=owner, lab=Lab(name="West"))
    device = _register_browser(client, lab["a"]["user"])
    path = reverse("field:pickup", args=[shipment.pk])
    token = client.get(path).context["form"]["state"].value()
    result = client.post(path, {"action": "check", "reference": NUMBER, "state": token})
    with transaction.atomic():
        option = result.context["options"][0]["token"]
        assert client.post(path, {"confirm": option}).status_code == 302
        with lab_scope(owner, main.pk):
            field_devices.revoke_device(actor=owner, pk=device.pk, reason="Tablet retired")
    assert not remote["links"]
    with lab_scope(owner, main.pk):
        assert pickups.pending(pickups.details(shipment))
