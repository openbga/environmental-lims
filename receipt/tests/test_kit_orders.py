"""Lab Ops supply matching, including the disconnected and lost-reply paths."""

import json
from email.message import Message
from urllib.parse import urlencode, urlsplit
from uuid import UUID

import pytest
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.urls import reverse

from accounts.models import User
from core import lab_ops
from core.lab_access import add_lab
from core.models import AuditEvent, Lab
from core.workspaces import lab_scope
from receipt import kit_orders
from receipt.kit_models import Kit
from receipt.kits import save_kit_template
from receipt.tests.test_kits import lines
from receipt.tests.test_kits import template as template
from receipt.tests.test_kits import world as world
from reporting.tests.test_multi_lab import owner as owner
from reporting.tests.test_multi_lab import web_role as web_role

pytestmark = pytest.mark.django_db
NUMBER = "REQ-000123"
ACCOUNT = "SYN A+7"


@pytest.fixture
def remote(settings, monkeypatch, world):
    settings.LAB_OPS_URL = "https://orders.example.invalid"
    settings.PUBLIC_BASE_URL = "https://lab.example.invalid"
    settings.LAB_OPS_SUPPLY_TOKEN = "synthetic-supply"
    world["client"].account_number = ACCOUNT
    world["client"].save()
    order = {
        "number": NUMBER,
        "account_code": ACCOUNT,
        "status": "open",
        "fields": {"shipped-on": "2026-12-12", "tracking": "0012", "needed-by": "2026-12-18"},
        "items": [{"quantity": 24, "code": "SYN"}],
    }
    calls = []
    links = {}

    class Connection:
        def __init__(self, host, timeout):
            assert host == "orders.example.invalid" and 0 < timeout < 10

        def request(self, method, path, body, headers):
            assert headers["Authorization"] == "Bearer synthetic-supply"
            calls.append((method, path, body, headers))
            self.headers = Message()
            self.headers["Content-Type"] = "application/json"
            self.status = 200
            if method == "GET":
                assert path == f"/api/v1/orders/{NUMBER}/?" + urlencode({"account_code": ACCOUNT})
                assert body is None
                self.data = order
            else:
                assert method == "POST" and path == "/api/v1/ticket-links/"
                key = headers["Idempotency-Key"]
                assert UUID(key).version == 4
                assert headers["Content-Type"] == "application/json"
                if key not in links:
                    links[key] = body
                    raise TimeoutError  # The write succeeded but its reply never arrived.
                assert links[key] == body
                self.data = {"accepted": 1}

        def getresponse(self):
            return self

        def read(self, size):
            return json.dumps(self.data).encode()[:size]

        def close(self):
            pass

    monkeypatch.setattr(lab_ops, "HTTPSConnection", Connection)
    return order, calls, links


def checked(client, template):
    data = {"template": template.pk, "order_reference": NUMBER, "order_action": "check"}
    response = client.post(reverse("receipt:kit-create"), data)
    assert (
        response.status_code == 200 and b'name="order_action" value="confirm"' in response.content
    )
    return {
        **data,
        "order_check": response.context["form"]["order_check"].value(),
        "order_action": "confirm",
    }


def test_checked_match_and_retry_never_repack_or_send_sample_information(
    client, world, template, remote
):
    order, calls, links = remote
    client.force_login(world["custodian"])
    form = checked(client, template)
    assert not Kit.objects.exists() and not links
    create = reverse("receipt:kit-create")
    page = client.post(create, form, follow=True)
    kit = Kit.objects.get()
    assert kit.order_reference == NUMBER and kit.bottles.count() == 3
    for expected in (
        b"Kit link pending",
        b"0012",
        b"2026-12-12",
        b"Checked",
        f'action="{reverse("receipt:kit-order-link", args=[kit.pk])}"'.encode(),
    ):
        assert expected in page.content
    assert len(links) == 1
    assert json.loads(next(iter(links.values()))) == {
        "ticket": NUMBER,
        "record_type": "other",
        "identifier_scheme": "bottle-kit",
        "identifier": kit.number,
        "url": "https://lab.example.invalid" + reverse("receipt:kit-detail", args=[kit.pk]),
    }
    assert client.get(reverse("receipt:kit-labels", args=[kit.pk])).content.startswith(b"%PDF")
    listing = reverse("receipt:kit-list")
    pending = client.get(listing, {"order_link": "pending"})
    assert pending.context["page_obj"].object_list[0].pk == kit.pk
    assert not client.get(listing, {"order_link": "linked"}).context["page_obj"]
    retry = reverse("receipt:kit-order-link", args=[kit.pk])
    assert client.get(retry).status_code == 405
    client.force_login(world["analyst"])
    assert client.post(retry).status_code == 403
    assert (
        f'action="{reverse("receipt:kit-order-link", args=[kit.pk])}"'.encode()
        not in client.get(reverse("receipt:kit-detail", args=[kit.pk])).content
    )
    client.force_login(world["portal"])
    assert (
        client.get(reverse("receipt:kit-detail", args=[kit.pk])).status_code
        == client.post(retry).status_code
        == 403
    )
    client.force_login(world["pm"])
    page = client.post(retry, follow=True)
    assert b"Lab Ops confirmed" in page.content and f'action="{retry}"'.encode() not in page.content
    assert [method for method, *_ in calls].count("POST") == 2
    assert not client.get(listing, {"order_link": "pending"}).context["page_obj"]
    confirmed = client.get(listing, {"order_link": "linked"})
    assert confirmed.context["page_obj"].object_list[0].pk == kit.pk
    n = len(calls)
    client.post(retry)
    client.force_login(world["custodian"])
    assert client.post(create, form).status_code == 302
    assert len(calls) == n and len(links) == Kit.objects.count() == 1
    for action in [kit_orders.MATCHED, kit_orders.LINKED]:
        assert AuditEvent.objects.filter(action=action, object_id=str(kit.pk)).count() == 1


@pytest.mark.parametrize(
    "change",
    [
        {"account_code": "OTHER"},
        {"number": "REQ-003333"},
        {"status": "closed"},
        {"status": "resolved"},
        {"status": {}},
        {"fields": {"courier": "SYN-PRIVATE"}},
        {"fields": {"shipped-on": "bad date"}},
        {"fields": {"tracking": 123}},
        {"fields": {"tracking": "\udfff"}},
        {"fields": {"tracking": "invalid\x00text"}},
    ],
)
def test_no_match_or_order_details_on_wrong_or_unusable_order(
    client, world, template, remote, change
):
    order, calls, links = remote
    order["fields"]["tracking"] = "SYN-PRIVATE"
    order.update(change)
    client.force_login(world["pm"])
    page = client.post(
        reverse("receipt:kit-create"),
        {"template": template.pk, "order_reference": NUMBER, "order_action": "check"},
    )
    assert page.status_code == 200 and page.context["form"].errors
    assert (
        b"SYN-PRIVATE" not in page.content
        and b'name="order_action" value="confirm"' not in page.content
    )
    assert not links and not Kit.objects.exists()


def test_stale_check_role_and_client_are_rechecked(client, world, template, remote):
    order, calls, links = remote
    with pytest.raises(PermissionDenied):
        kit_orders.check_order(
            actor=world["analyst"], template=template, number=NUMBER, expected_revision=None
        )
    assert not calls
    client.force_login(world["pm"])
    data = checked(client, template)
    url = reverse("receipt:kit-create")
    for fields in ({"order_reference": "REQ-000124"}, {"order_check": "wrong"}):
        assert client.post(url, {**data, **fields}).context["form"].non_field_errors()
    client.force_login(world["custodian"])
    assert client.post(url, data).context["form"].non_field_errors()
    client.force_login(world["pm"])
    order["fields"]["tracking"] = "0009"
    assert b"changed" in client.post(url, data).content
    world["client"].account_number = ""
    world["client"].save()
    page = client.post(url, {**data, "order_action": "check"})
    assert b"needs an account code" in page.content and not links and not Kit.objects.exists()


def test_failed_check_shows_a_preview_that_guards_manual_packing(client, world, template, remote):
    order, calls, links = remote
    client.force_login(world["custodian"])
    url = reverse("receipt:kit-create")
    data = {"template": template.pk, "order_reference": NUMBER}
    order["status"] = "closed"
    failed = client.post(url, {**data, "order_action": "check"})
    form = failed.context["form"]
    assert form.errors["order_reference"] and form["order_reference"].value() == NUMBER
    assert b"HDPE-500-HNO3" in failed.content

    save_kit_template(
        actor=world["pm"], template=template, name="Changed", lines=lines(world), reason="Edit"
    )
    manual = {**data, **{field.name: field.value() or "" for field in form.hidden_fields()}}
    refused = client.post(url, {**manual, "order_action": "manual"})
    assert refused.status_code == 200 and b"changed after you opened" in refused.content
    assert not Kit.objects.exists() and len(calls) == 1 and not links
    latest = refused.context["form"]["previewed"].value()
    assert latest == f"{template.pk}:2"
    assert (
        client.post(url, {**data, "previewed": latest, "order_action": "manual"}).status_code == 302
    )
    assert Kit.objects.get().order_reference == NUMBER and len(calls) == 1


def test_changed_template_can_be_checked_again_from_the_confirmation_error(
    client, world, template, remote
):
    client.force_login(world["pm"])
    url = reverse("receipt:kit-create")
    data = {**checked(client, template), "previewed": f"{template.pk}:1"}
    save_kit_template(
        actor=world["pm"], template=template, name="Changed", lines=lines(world), reason="Edit"
    )
    stale = client.post(url, data)
    form = stale.context["form"]
    assert form.non_field_errors() and b"Changed" in stale.content
    retry = {**data, **{field.name: field.value() or "" for field in form.hidden_fields()}}
    refreshed = client.post(url, {**retry, "order_action": "check"})
    assert b'name="order_action" value="confirm"' in refreshed.content
    assert refreshed.context["form"]["previewed"].value() == f"{template.pk}:2"
    assert not Kit.objects.exists()


def test_no_connection_or_lost_lookup_still_allows_reference_and_printing(
    client, world, template, remote, settings, monkeypatch
):
    order, calls, links = remote
    client.force_login(world["pm"])
    url = reverse("receipt:kit-create")

    def unavailable(*args, **kwargs):
        raise lab_ops.Unavailable

    monkeypatch.setattr(lab_ops, "read_order", unavailable)
    data = {"template": template.pk, "order_reference": NUMBER}
    assert b"could not confirm" in client.post(url, {**data, "order_action": "check"}).content
    settings.LAB_OPS_SUPPLY_TOKEN = ""
    assert b'name="order_action" value="check"' not in client.get(url).content
    assert client.post(url, data).status_code == 302
    kit = Kit.objects.get()
    assert kit.order_reference == NUMBER and not calls
    assert (
        f'action="{reverse("receipt:kit-order-link", args=[kit.pk])}"'.encode()
        not in client.get(reverse("receipt:kit-detail", args=[kit.pk])).content
    )
    assert client.get(reverse("receipt:kit-labels", args=[kit.pk])).content.startswith(b"%PDF")


def test_retry_requires_the_original_client_server_and_grant(
    client, world, template, remote, settings
):
    order, calls, links = remote
    client.force_login(world["pm"])
    order["fields"] = {"tracking": "郵便番号" * 125}
    client.post(reverse("receipt:kit-create"), checked(client, template))
    kit = Kit.objects.get()
    retry = reverse("receipt:kit-order-link", args=[kit.pk])
    calls.clear()
    settings.LAB_OPS_URL = "https://replacement.example.invalid"
    client.post(retry)
    settings.LAB_OPS_URL = "https://orders.example.invalid"
    world["client"].account_number = "SYN-B"
    world["client"].save()
    client.post(retry)
    assert not calls
    world["client"].account_number = ACCOUNT
    world["client"].save()
    order["account_code"] = "SYN-B"
    page = client.post(retry, follow=True)
    assert [method for method, *_ in calls] == ["GET"]
    assert len(links) == Kit.objects.count() == 1
    assert b"Kit link pending" in page.content
    assert not AuditEvent.objects.filter(action=kit_orders.LINKED).exists()


def test_failed_audit_rolls_back_packing_before_any_link(
    client, world, template, remote, monkeypatch
):
    _, _, links = remote
    client.force_login(world["pm"])
    data = checked(client, template)

    def fail(**kwargs):
        raise RuntimeError("synthetic audit failure")

    monkeypatch.setattr(kit_orders, "record_event", fail)
    with pytest.raises(RuntimeError, match="synthetic audit failure"):
        client.post(reverse("receipt:kit-create"), data)
    assert not links and not Kit.objects.exists()
    assert not AuditEvent.objects.filter(action="receipt.kit.packed").exists()


@pytest.mark.django_db(transaction=True)
def test_multi_lab_kit_link_waits_for_commit(client, world, template, remote, owner, web_role):
    _, _, links = remote
    main = Lab.objects.create(name="Main")
    west = add_lab(actor=owner, lab=Lab(name="West"))
    actor = world["custodian"]
    client.force_login(actor)
    create = reverse("receipt:kit-create")
    client.get(create)
    data = checked(client, template)
    with transaction.atomic():
        assert client.post(create, data).status_code == 302
        transaction.set_rollback(True)
    assert not links
    with lab_scope(actor, main.pk):
        assert not Kit.objects.exists()

    page = client.post(create, data, follow=True)
    assert b"Kit link pending" in page.content and len(links) == 1
    with lab_scope(actor, main.pk):
        kit = Kit.objects.get()
    retry = reverse("receipt:kit-order-link", args=[kit.pk])
    assert b"Lab Ops confirmed the kit link" in client.post(retry, follow=True).content
    with lab_scope(actor, main.pk):
        assert AuditEvent.objects.get(action=kit_orders.LINKED).actor == actor
    assert len(links) == 1

    url = json.loads(next(iter(links.values())))["url"]
    link = url.removeprefix("https://lab.example.invalid")
    west.members.add(actor)
    assert client.post(reverse("switch-lab", args=[west.pk])).status_code == 302
    confirmation = client.get(link)
    assert confirmation.status_code == 200 and confirmation.wsgi_request.lab == west
    assert (
        b"Switch to Main" in confirmation.content
        and kit.number.encode() not in confirmation.content
    )
    assert client.post(link, {"switch_to": west.pk}).status_code == 403
    assert client.get(urlsplit(link).path).status_code == 404
    assert client.post(link, {"switch_to": main.pk}).url == link
    assert client.get(link).context["kit"] == kit
    client.force_login(world["portal"])
    assert client.get(link).status_code == 403


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("during_lookup", [False, True])
def test_kit_link_rechecks_active_packer(
    client, world, template, remote, owner, web_role, monkeypatch, during_lookup
):
    _, calls, links = remote
    main = Lab.objects.create(name="Main")
    add_lab(actor=owner, lab=Lab(name="West"))
    actor = world["custodian"]
    client.force_login(actor)
    create = reverse("receipt:kit-create")
    client.get(create)
    data = checked(client, template)
    read_order = lab_ops.read_order

    def deactivate(*args):
        order = read_order(*args)
        User.objects.filter(pk=actor.pk).update(is_active=False)
        return order

    with transaction.atomic():
        assert client.post(create, data).status_code == 302
        calls.clear()
        if during_lookup:
            monkeypatch.setattr(lab_ops, "read_order", deactivate)
        else:
            User.objects.filter(pk=actor.pk).update(is_active=False)
    assert [method for method, *_ in calls] == (["GET"] if during_lookup else [])
    assert not links
    with lab_scope(owner, main.pk):
        assert Kit.objects.count() == 1
        assert AuditEvent.objects.filter(action=kit_orders.MATCHED).exists()
        assert not AuditEvent.objects.filter(action=kit_orders.LINKED).exists()
