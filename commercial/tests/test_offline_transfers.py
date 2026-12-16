"""Two separately saved accounts of a transfer meet only at the laboratory."""

from uuid import uuid4

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse

from accounts.models import User
from commercial import field_custody, field_devices
from commercial import sampler_transfers as transfers
from commercial.field_collection_access import SCOPE_HEADER, STATE_HEADER, collection_scope
from commercial.models import Submission
from core.models import AuditEvent

from .conftest import make_user
from .test_concurrency import race
from .test_field_device_views import _register_browser
from .test_field_dispatch import receive
from .test_sampler_transfers import decide, offer
from .test_sampler_transfers import pair as pair
from .test_submissions import accepted, draft

pytestmark = pytest.mark.django_db


def entries(pair):
    shipment, sender, receiver = pair
    snapshot = shipment.snapshots.get()
    codes = snapshot.data["samples"][0]["containers"][0]["bottle_codes"]
    first = {
        "actor": sender.owner,
        "browser_id": sender.browser_id,
        "scope": collection_scope(sender),
        "delivery_id": str(uuid4()),
        "side": "sender",
        "other_id": str(receiver.owner_id),
        "submission_id": shipment.pk,
        "snapshot_number": snapshot.number,
        "condition": "Cold",
        "seal_numbers": "A-09",
        "bottle_codes": codes,
        "handed_over_at": "2026-11-01T05:32:17.321Z",
        "offset_minutes": -240,
    }
    second = {
        **first,
        "actor": receiver.owner,
        "browser_id": receiver.browser_id,
        "scope": collection_scope(receiver),
        "delivery_id": str(uuid4()),
        "side": "receiver",
        "other_id": str(sender.owner_id),
        "condition": "Condensation",
        "seal_numbers": "A-09\nB-02",
        "bottle_codes": codes[::-1],
        "handed_over_at": "2026-11-02T06:32:17.678Z",
        "offset_minutes": -300,
    }
    return first, second


@pytest.mark.parametrize("first_side", ["sender", "receiver"])
def test_either_order_is_one_transfer_with_original_observations(pair, first_side):
    shipment, sender, receiver = pair
    snapshot = shipment.snapshots.get()
    a, b = entries(pair)
    codes = a["bottle_codes"]
    if first_side == "receiver":
        a, b = b, a
    first = transfers.deliver(**a)
    assert transfers.deliver(**a) == first
    [row] = transfers.transfers(shipment, snapshot.pk)
    assert row.pending and row.status.startswith("Unpaired")
    assert not transfers.last_receivers([row], codes)
    [action] = field_custody._actions(snapshot)
    assert action["status"] == row.status
    with pytest.raises(ValidationError, match="already sent"):
        transfers.deliver(**{**a, "delivery_id": str(uuid4())})
    last = transfers.deliver(**b)
    assert transfers.deliver(**b) == last
    [row] = transfers.transfers(shipment, snapshot.pk, events=[last, first])
    assert row.first == first and row.confirmation == last
    assert not row.pending and row.status == "Confirmed"
    assert row.offer.actor == sender.owner and row.receipt.actor == receiver.owner
    assert (
        row.offer.after["condition"] == "Cold" and row.receipt.after["condition"] == "Condensation"
    )
    assert last.after["transfer_id"] == str(first.pk)
    assert transfers.last_receivers([row], codes) == [(transfers.name(receiver.owner), codes)]
    actions = list(field_custody._actions(snapshot))
    assert actions[0]["status"] == "Confirmed"
    assert [item["handed_over_at"] for item in actions] == [
        a["handed_over_at"],
        b["handed_over_at"],
    ]
    assert [item["offset_minutes"] for item in actions] == [
        a["offset_minutes"],
        b["offset_minutes"],
    ]
    # After a confirmed transfer the same bottles can change hands again.
    reverse_pair = (shipment, receiver, sender)
    onward = offer(reverse_pair)
    decide(reverse_pair, onward)
    rows = transfers.transfers(shipment, snapshot.pk)
    assert transfers.last_receivers(rows, codes) == [(transfers.name(sender.owner), codes)]


def test_mismatched_entries_stay_unpaired_even_for_an_overlapping_bottle(pair):
    shipment, _, receiver = pair
    a, b = entries(pair)
    codes = a["bottle_codes"]
    transfers.deliver(**a)
    transfers.deliver(**{**b, "bottle_codes": codes[:1]})
    third = make_user("third_sampler", client=receiver.owner.client)
    transfers.deliver(**{**b, "delivery_id": str(uuid4()), "other_id": str(third.pk)})
    rows = transfers.transfers(shipment, shipment.snapshots.get().pk)
    assert len(rows) == 3 and all(r.pending and r.status.startswith("Unpaired") for r in rows)
    assert not transfers.last_receivers(rows, codes)
    assert {tuple(r.first.after["bottle_codes"]) for r in rows} == {tuple(codes), tuple(codes[:1])}


def test_intake_closes_the_window_for_new_entries_but_retries_still_identify_the_original(
    pair, lab
):
    shipment, sender, _ = pair
    a, b = entries(pair)
    sent = transfers.deliver(**b)
    receive(lab, shipment, shipment.samples.get().pk)
    with pytest.raises(ValidationError, match="unavailable|no longer open"):
        transfers.deliver(**a)
    User.objects.filter(pk=sender.owner_id).update(is_active=False)
    assert transfers.deliver(**b) == sent
    for change in (
        {"condition": "Edited"},
        {"bottle_codes": b["bottle_codes"][:1]},
        {"side": "sender"},
        {"offset_minutes": 60},
    ):
        with pytest.raises(ValidationError, match="already used"):
            transfers.deliver(**{**b, **change})
    assert AuditEvent.objects.filter(action__in=transfers.OFFLINE_ACTIONS).count() == 1


def test_actor_browser_account_and_accepted_labels_checked_on_each_side(pair, lab):
    shipment, sender, receiver = pair
    a, b = entries(pair)
    other = lab["b"]["user"]
    for change in (
        {"other_id": str(sender.owner_id)},
        {"other_id": str(other.pk)},
        {"other_id": str(lab["pm"].pk)},
        {"other_id": True},
        {"other_id": "9" * 25},
        {"side": ["receiver"]},
        {"offset_minutes": True},
        {"handed_over_at": "invalid"},
        {"bottle_codes": ["unknown"]},
        {"delivery_id": "invalid"},
        {"snapshot_number": 2},
        {"submission_id": draft(lab).pk},
    ):
        with pytest.raises(ValidationError):
            transfers.deliver(**{**a, **change})
    with pytest.raises(Submission.DoesNotExist):
        transfers.deliver(**{**a, "submission_id": draft(lab, "b").pk})
    with pytest.raises(PermissionDenied):
        transfers.deliver(**{**a, "scope": b["scope"]})
    transfers.deliver(**a)
    shared = field_devices.register_device(
        actor=receiver.owner, browser_id=sender.browser_id, name="Borrowed"
    )
    with pytest.raises(ValidationError, match="own registered"):
        transfers.deliver(
            **{**b, "scope": collection_scope(shared), "browser_id": shared.browser_id}
        )
    field_devices.revoke_device(actor=lab["pm"], pk=receiver.pk, reason="Lost")
    with pytest.raises(PermissionDenied):
        transfers.deliver(**b)
    [row] = transfers.transfers(shipment, shipment.snapshots.get().pk)
    assert row.pending


@pytest.mark.django_db(transaction=True)
def test_concurrent_delivery_and_retries_create_only_two_events(pair):
    shipment, _, _ = pair
    a, b = entries(pair)
    first, second, retry = race(
        lambda: transfers.deliver(**a),
        lambda: transfers.deliver(**b),
        lambda: transfers.deliver(**a),
    )
    assert first == retry and first.pk != second.pk
    [row] = transfers.transfers(shipment, shipment.snapshots.get().pk)
    assert row.offer == first and row.receipt == second and row.confirmation


def test_preparation_delivery_permissions_and_scope(client, lab):
    shipment = accepted(lab)
    sender = lab["a"]["user"]
    partner = make_user("second_sampler", client=sender.client)
    args = [shipment.pk, 1]
    prepare = reverse("field:prepare-transfer", args=args)
    deliver = reverse("field:deliver-transfer", args=args)
    assert client.post(deliver).status_code == 401
    device = _register_browser(client, sender)
    scope = collection_scope(device)
    assert client.get(deliver).status_code == 405
    page = client.get(prepare)
    assert page.status_code == 200 and b"data-prepare-transfer" in page.content
    assert b"second_sampler" in page.content and b"no-store" in page["Cache-Control"].encode()
    assert client.get(prepare, headers={SCOPE_HEADER: "bad"}).status_code == 403
    data = {
        "delivery_id": str(uuid4()),
        "side": "sender",
        "other_id": str(partner.pk),
        "bottle_codes": shipment.snapshots.get().data["samples"][0]["containers"][0][
            "bottle_codes"
        ],
        "condition": "Dry",
        "seal_numbers": "",
        "handed_over_at": "2026-11-01T05:32:17.321Z",
        "offset_minutes": -240,
    }

    def post(values, supplied=scope):
        return client.post(
            deliver, data=values, content_type="application/json", headers={SCOPE_HEADER: supplied}
        )

    assert post(data, "bad").status_code == 403
    assert post({**data, "sender_id": partner.pk}).status_code == 400
    assert post({**data, "photo": {}}).status_code == 400
    assert post(data).json() == {"delivery_id": data["delivery_id"]}
    assert post({**data, "condition": "Overwritten"}).status_code == 409
    for route in ("client_commercial:submission-detail", "commercial:submission-detail"):
        if route.startswith("commercial:"):
            client.force_login(lab["pm"])
        html = client.get(reverse(route, args=args[:1])).content
        assert b"Unpaired" in html and b"2026-11-01 01:32:17.321 UTC-04:00" in html
    client.force_login(sender)
    field_devices.revoke_device(actor=lab["pm"], pk=device.pk, reason="Lost phone")
    revoked = post(data)
    assert revoked.status_code == 403 and revoked[STATE_HEADER] == "registration-revoked"
    foreign = _register_browser(client, lab["b"]["user"])
    assert client.get(prepare).status_code == 404
    assert post(data, collection_scope(foreign)).status_code == 404
