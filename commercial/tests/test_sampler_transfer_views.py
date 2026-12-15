"""Each sampler signs for one side. Intake can compare both on the accepted shipment."""

import pytest
from django.test import Client
from django.urls import reverse

from commercial import field_devices, sampler_transfers
from core.models import AuditEvent

from .conftest import make_user
from .test_field_device_views import _register_browser
from .test_field_dispatch import receive
from .test_submissions import accepted

pytestmark = pytest.mark.django_db


def urls(shipment):
    ids = [shipment.pk, 1]
    return (
        reverse("field:sampler-transfer", args=ids),
        reverse("client_commercial:submission-detail", args=ids[:1]),
        reverse("commercial:submission-detail", args=ids[:1]),
    )


def observe(shipment, user):
    return {
        "receiver_id": user.pk,
        "condition": "Caps <closed>",
        "seal_numbers": "00A",
        "bottle_codes": shipment.snapshots.get().data["samples"][0]["containers"][0][
            "bottle_codes"
        ],
    }


@pytest.mark.parametrize("username", ["registered_receiver", "items"])
def test_both_sides_appear_in_order_on_authorized_shipment_and_at_intake(client, lab, username):
    shipment = accepted(lab)
    first, second = client, Client()
    sender = lab["a"]["user"]
    receiver = make_user(username, client=sender.client)
    _register_browser(first, sender)
    _register_browser(second, receiver)
    start, portal, staff = urls(shipment)
    assert start.encode() in first.get(portal).content
    form = first.get(start)
    assert form.status_code == 200
    assert list(form.context["form"].fields["receiver_id"].choices) == [
        ("", "Choose a sampler"),
        (receiver.pk, username),
    ]
    payload = observe(shipment, receiver)
    assert first.post(start, payload).url == portal
    event = AuditEvent.objects.get(action=sampler_transfers.RELINQUISHED)
    confirm, withdraw = (
        reverse("field:" + action + "-transfer", args=[shipment.pk, 1, event.pk])
        for action in ("confirm", "withdraw")
    )
    intake = Client()
    intake.force_login(lab["custodian"])
    for response in (first.get(portal), second.get(portal), intake.get(staff)):
        assert b"Awaiting confirmation" in response.content
        assert b"Caps &lt;closed&gt;" in response.content and b"00A" in response.content
        assert b"Last confirmed receiving sampler" not in response.content
    assert withdraw.encode() in first.get(portal).content
    assert withdraw.encode() not in second.get(portal).content
    assert confirm.encode() in second.get(portal).content
    assert confirm.encode() not in first.get(portal).content
    assert first.post(confirm, {"condition": "Closed"}).url == portal
    assert not AuditEvent.objects.filter(action=sampler_transfers.RECEIVED).exists()
    assert second.get(confirm).status_code == 200
    invalid = second.post(confirm, {"condition": "", "seal_numbers": "000B"})
    assert invalid.context["form"].has_error("condition", "required")
    assert b"000B" in invalid.content
    assert second.post(confirm, {"condition": "Dry caps", "seal_numbers": "000B"}).url == portal
    assert b"already confirmed" in second.post(confirm, {"condition": "Duplicate"}).content
    for response in (first.get(portal), second.get(portal), intake.get(staff)):
        text = response.content
        assert text.index(b"Caps &lt;closed&gt;") < text.index(b"Dry caps")
        assert b"000B" in text and username.encode() in text
        assert confirm.encode() not in text and withdraw.encode() not in text
    sample = shipment.samples.get()
    dispatch = reverse("field:carrier-dispatch", args=[shipment.pk, 1])
    direct = reverse("field:direct-handover", args=[shipment.pk, 1, sample.pk])
    receive_url = reverse("commercial:submission-receive", args=[shipment.pk, sample.pk])
    for response in (first.get(dispatch), first.get(direct), intake.get(receive_url)):
        assert response.status_code == 200
        assert b"Last confirmed receiving sampler" in response.content
        assert username.encode() in response.content
        assert response.context["last_receivers"] == [(receiver.username, payload["bottle_codes"])]
    assert (
        first.post(dispatch, {**payload, "carrier": "Example carrier", "tracking": "009"}).url
        == portal
    )
    receipt = intake.get(receive_url)
    assert b"Dry caps" in receipt.content and b"Example carrier" in receipt.content


def test_access_withdrawal_revocation_and_late_confirmation(client, lab):
    shipment = accepted(lab)
    start, portal, _ = urls(shipment)
    sender = lab["a"]["user"]
    client.force_login(sender)
    assert client.get(start).url == reverse("field:device")
    _register_browser(client, sender)
    assert b"Another active portal account" in client.get(start).content
    second = Client()
    receiver = make_user("active_receiver", client=sender.client)
    device = _register_browser(second, receiver)
    outsider = Client()
    _register_browser(outsider, lab["b"]["user"])
    wrong = client.post(start, observe(shipment, lab["b"]["user"]))
    assert wrong.context["form"].has_error("receiver_id")
    assert lab["b"]["user"].username.encode() not in wrong.content
    assert client.post(start, observe(shipment, receiver)).url == portal
    event = AuditEvent.objects.get(action=sampler_transfers.RELINQUISHED)
    confirm = reverse("field:confirm-transfer", args=[shipment.pk, 1, event.pk])
    withdraw = reverse("field:withdraw-transfer", args=[shipment.pk, 1, event.pk])
    for path in (start, confirm, withdraw):
        assert outsider.get(path).status_code == outsider.post(path, {}).status_code == 404
    assert second.post(withdraw, {"reason": "Other actor"}).url == portal
    assert client.get(withdraw).status_code == 200
    assert client.post(withdraw, {"reason": " "}).context["form"].has_error("reason")
    assert client.post(withdraw, {"reason": "Wrong bottle labels"}).url == portal
    assert b"Wrong bottle labels" in second.get(portal).content
    assert client.post(start, observe(shipment, receiver)).url == portal
    latest = AuditEvent.objects.filter(action=sampler_transfers.RELINQUISHED).last()
    confirm = reverse("field:confirm-transfer", args=[shipment.pk, 1, latest.pk])
    receive(lab, shipment, shipment.samples.get().pk)
    assert b"A bottle is unavailable" in second.post(confirm, {"condition": "Dry"}).content
    field_devices.revoke_device(actor=lab["pm"], pk=device.pk, reason="Tablet replaced")
    assert second.post(confirm, {"condition": "Dry"}).url == reverse("field:device")
    assert not AuditEvent.objects.filter(action=sampler_transfers.RECEIVED).exists()
