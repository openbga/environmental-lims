"""Exercise the public Lab Ops order and link projection with synthetic answers."""

import json
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from threading import Barrier
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, connections
from django.urls import reverse

from commercial import field_devices, pickups
from commercial.models import Submission
from commercial.selectors import history
from core import lab_ops
from receipt.models import Client

from .test_field_shipment_submission import register
from .test_submissions import accepted, draft

pytestmark = pytest.mark.django_db

ACCOUNT = "Creek + 1"
NUMBER = "REQ-777"
COURIER = "Synthetic route 7"


@pytest.fixture
def shipment(lab):
    client = lab["a"]["client"]
    client.account_number = ACCOUNT
    client.save()
    return accepted(lab)


@pytest.fixture
def remote(settings, monkeypatch):
    settings.LAB_OPS_URL = "https://ops.example.invalid"
    settings.PUBLIC_BASE_URL = "https://lab.example.invalid"
    settings.LAB_OPS_SUPPLY_TOKEN = "synthetic-supply"
    settings.LAB_OPS_PICKUP_TOKEN = "synthetic-pickup"
    settings.LAB_OPS_PICKUP_FORM_PATH = "/portal/request/collect/"
    ticket = {
        "number": NUMBER,
        "status": "waiting_third_party",
        "site": {"code": "NX", "name": "North station"},
        "account_code": ACCOUNT,
        "items": [],
        "fields": {
            "ready-at": "2026-12-15 09:00",
            "container-count": "3",
            "courier": COURIER,
            "picked-up-at": "2026-12-15 12:14",
            "handling": "Staff only value",
        },
    }
    state = {
        "ticket": ticket,
        "orders": [{**ticket, "number": "REQ-1", "status": "closed"}, ticket],
        "calls": [],
        "links": {},
        "cursor": None,
    }

    class Connection:
        def __init__(self, host, timeout):
            assert host == "ops.example.invalid" and 0 < timeout < 10

        def request(self, method, path, body, headers):
            assert headers["Authorization"] == "Bearer synthetic-pickup"
            state["calls"].append((method, path))
            self.status = state.get("status", 200)
            self.headers = Message()
            self.headers["Content-Type"] = "application/json"
            if method == "POST":
                assert path == "/api/v1/ticket-links/"
                key = headers["Idempotency-Key"]
                assert UUID(key).version == 4
                links = state["links"]
                if key not in links:
                    links[key] = body
                    raise TimeoutError
                assert links[key] == body
                self.data = {"accepted": 1}
            else:
                assert method == "GET" and body is None
                query = parse_qs(urlsplit(path).query)
                assert query.pop("account_code") == [ACCOUNT]
                if urlsplit(path).path == "/api/v1/orders/":
                    assert query.pop("changed_since") == ["1970-01-01T00:00:00Z"]
                    assert query.pop("limit") == ["10"]
                    if query:
                        assert query == {"cursor": ["cursor?x=1 + &"]}
                    self.data = {"orders": state["orders"], "next_cursor": state["cursor"]}
                else:
                    assert urlsplit(path).path == f"/api/v1/orders/{NUMBER}/" and not query
                    self.data = state["ticket"]

        def getresponse(self):
            return self

        def read(self, size):
            return json.dumps(self.data).encode()[:size]

        def close(self):
            pass

    monkeypatch.setattr(lab_ops, "HTTPSConnection", Connection)
    return state


def sampler(lab, shipment):
    device = register(lab["a"]["user"])
    return dict(actor=device.owner, browser_id=device.browser_id, submission_id=shipment.pk)


def staff(lab, shipment):
    return dict(actor=lab["custodian"], browser_id=None, submission_id=shipment.pk)


def lookup(*, number="", cursor="", **who):
    token = pickups.edit_state(**who).token
    return pickups.choices(**who, token=token, number=number, cursor=cursor)


def test_open_requests_paginate_match_and_retry_with_exact_scope(lab, shipment, remote):
    who = sampler(lab, shipment)
    remote["cursor"] = "cursor?x=1 + &"
    remote["orders"] = remote["orders"][:1]
    options, more = lookup(**who)
    assert not options and more
    remote.update(cursor=None, orders=[remote["ticket"]])
    [option], more = lookup(**who, cursor=more)
    assert option["number"] == NUMBER and option["count"] == "3" and not more
    assert "courier" not in option
    with pytest.raises(ValidationError):
        pickups.check(**staff(lab, shipment), option=option["token"])
    pickups.check(**who, option=option["token"])
    with pytest.raises(ValidationError):
        pickups.check(**who, option=option["token"])
    assert not pickups.send_link(**who)
    details = pickups.details(shipment)
    assert not details["linked"] and details["ready_at"] == "2026-12-15 09:00"
    assert not details["courier"] and "handling" not in details
    assert pickups.details(shipment, staff=True)["courier"] == COURIER
    assert pickups.filter_links(Submission.objects.all(), "pending").get() == shipment
    assert json.loads(next(iter(remote["links"].values()))) == {
        "ticket": NUMBER,
        "record_type": "custody_form",
        "identifier_scheme": "submission",
        "identifier": shipment.number,
        "url": "https://lab.example.invalid"
        + reverse("commercial:submission-detail", args=[shipment.pk]),
    }
    remote["status"] = 503
    with pytest.raises(ValidationError):
        pickups.check(**who)
    assert not pickups.send_link(**staff(lab, shipment))
    assert pickups.details(shipment) == details
    remote["status"] = 200
    remote["ticket"]["status"] = "closed"
    remote["ticket"]["fields"]["picked-up-at"] = "2026-12-15 12:25"
    pickups.check(**staff(lab, shipment))
    assert pickups.details(shipment)["picked_up_at"] == "2026-12-15 12:25"
    assert pickups.details(shipment)["status"] == "closed"
    assert pickups.send_link(**staff(lab, shipment))
    assert pickups.send_link(**staff(lab, shipment))
    assert len(remote["links"]) == 1
    assert pickups.filter_links(Submission.objects.all(), "linked").get() == shipment
    assert not pickups.filter_links(Submission.objects.all(), "pending").exists()
    for action in (pickups.MATCHED, pickups.LINKED, pickups.UPDATED):
        assert history(shipment).filter(action=action).count() == 1
    assert not shipment.order.samples.exists()


def test_manual_pickup_without_network_and_competing_confirmation(lab, shipment, remote, settings):
    who = staff(lab, shipment)
    [option], _ = lookup(**who, number=NUMBER)
    token = pickups.edit_state(**who).token
    remote["calls"].clear()
    pickups.record_manual(**who, number="Driver note 02", token=token)
    with pytest.raises(ValidationError):
        pickups.record_manual(**who, number="Stale note", token=token)
    with pytest.raises(ValidationError):
        pickups.check(**who, option=option["token"])
    assert pickups.details(shipment)["manual"] and not remote["calls"]
    settings.LAB_OPS_PICKUP_TOKEN = ""
    pickups.record_manual(**who, number="Driver 03", token=pickups.edit_state(**who).token)
    assert pickups.details(shipment)["number"] == "Driver 03" and not remote["calls"]
    with pytest.raises(ValidationError):
        lookup(**who)


def test_missing_or_shared_connection_and_unknown_code_fail_before_remote(
    lab, shipment, remote, settings
):
    who = staff(lab, shipment)
    assert pickups.request_url() == "https://ops.example.invalid/portal/request/collect/"
    settings.LAB_OPS_PICKUP_FORM_PATH = "//different.example.invalid/path"
    assert not pickups.request_url()
    settings.LAB_OPS_SUPPLY_TOKEN = settings.LAB_OPS_PICKUP_TOKEN
    assert not pickups.enabled()
    with pytest.raises(ValidationError):
        lookup(**who)
    settings.LAB_OPS_SUPPLY_TOKEN = ""
    Client.objects.filter(pk=shipment.client_id).update(account_number="")
    with pytest.raises(ValidationError, match="account code"):
        lookup(**who)
    assert not remote["calls"]


@pytest.mark.parametrize(
    "change",
    [
        {"account_code": "Creek + 2"},
        {"status": "closed"},
        {"number": "OTHER"},
        {"fields": {"container-count": 3}},
        {"fields": {"ready-at": "2025-13-16 06:10"}},
        {"fields": {"courier": ["Different"]}},
        {"fields": {"courier": "Changed"}},
    ],
)
def test_match_rechecks_the_open_request_and_projected_values(lab, shipment, remote, change):
    who = staff(lab, shipment)
    [option], _ = lookup(**who)
    remote["ticket"].update(change)
    with pytest.raises(ValidationError):
        pickups.check(**who, option=option["token"])
    assert not pickups.details(shipment) and not remote["links"]


def test_current_account_browser_and_client_are_required(lab, shipment, remote):
    who = sampler(lab, shipment)
    staff_args = staff(lab, shipment)
    for actor in (lab["analyst"], lab["a"]["user"]):
        with pytest.raises(PermissionDenied):
            lookup(**{**staff_args, "actor": actor})
    other = register(lab["b"]["user"])
    with pytest.raises(PermissionDenied):
        lookup(actor=other.owner, browser_id=other.browser_id, submission_id=shipment.pk)
    with pytest.raises(ValidationError):
        lookup(**staff(lab, draft(lab)))
    assert not remote["calls"]
    [option], _ = lookup(**who)
    device = field_devices.current_device(who["actor"], who["browser_id"])
    field_devices.revoke_device(actor=lab["pm"], pk=device.pk, reason="Replaced")
    with pytest.raises(PermissionDenied):
        pickups.check(**who, option=option["token"])
    remote["ticket"]["account_code"] = "another client"
    with pytest.raises(ValidationError):
        lookup(**staff_args)
    assert not pickups.details(shipment)


def test_stale_account_or_unmatched_retry_never_posts(lab, shipment, remote):
    who = staff(lab, shipment)
    remote["ticket"]["fields"] = {}
    [option], _ = lookup(**who)
    pickups.check(**who, option=option["token"])
    assert pickups.details(shipment)["count"] == ""
    remote["ticket"]["account_code"] = "different"
    assert not pickups.send_link(**who)
    Client.objects.filter(pk=shipment.client_id).update(account_number="different")
    assert not pickups.send_link(**who) and not remote["links"]


@pytest.mark.django_db(transaction=True)
def test_concurrent_checks_can_record_only_one_match(lab, shipment, remote, monkeypatch):
    who = staff(lab, shipment)
    [option], _ = lookup(**who)
    both = Barrier(2)
    original = pickups._read

    def check_first(*args, **kwargs):
        result = original(*args, **kwargs)
        both.wait(timeout=10)
        return result

    def confirm():
        close_old_connections()
        try:
            pickups.check(**who, option=option["token"])
            return True
        except ValidationError:
            return False
        finally:
            connections.close_all()

    monkeypatch.setattr(pickups, "_read", check_first)
    with ThreadPoolExecutor(2) as pool:
        assert sorted(f.result(timeout=20) for f in [pool.submit(confirm) for _ in range(2)]) == [
            False,
            True,
        ]
    assert history(shipment).filter(action=pickups.MATCHED).count() == 1


@pytest.mark.parametrize("step", ["lookup", "link"])
def test_revocation_during_a_read_prevents_exposure_or_sending(
    lab, shipment, remote, monkeypatch, step
):
    who = sampler(lab, shipment)
    if step == "link":
        [option], _ = lookup(**who)
        pickups.check(**who, option=option["token"])
    device = field_devices.current_device(who["actor"], who["browser_id"])
    read = lab_ops.read_order

    def revoke_during_read(*args):
        response = read(*args)
        field_devices.revoke_device(actor=lab["pm"], pk=device.pk, reason="Tablet retired")
        return response

    monkeypatch.setattr(lab_ops, "read_order", revoke_during_read)
    with pytest.raises(PermissionDenied):
        if step == "link":
            pickups.send_link(**who)
        else:
            lookup(**who, number=NUMBER)
    assert not remote["links"]
    assert not history(shipment).filter(action=pickups.LINKED).exists()
