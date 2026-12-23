"""The narrow, account-scoped part of the Lab Ops inbound API used by this lab."""

import json
import re
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlencode, urlsplit

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import URLValidator
from django.db import transaction
from django.urls import reverse

from .workspaces import lab_scope, selected_lab_id

OPEN = {"open", "waiting_client", "waiting_third_party"}
STATUSES = OPEN | {"resolved", "closed"}
TICKET = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,19}")
MAX_RESPONSE = 128 * 1024


class Unavailable(Exception):
    """No usable answer. Do not surface request, response or connection details."""


def staff_path(view, pk):
    """Freeze the originating lab in new multi-lab links, before any delivery or retry."""
    lab_id = selected_lab_id()
    return reverse(view, args=[pk], query={"laboratory": lab_id} if lab_id else None)


def send_after_commit(send, report):
    """Only multi-lab requests have an outer transaction around the match and its audit."""
    lab_id = selected_lab_id()
    if not lab_id:
        report(send())
        return

    def deliver():
        try:
            linked = send(lab_id=lab_id)
        except PermissionDenied, ValidationError:
            # Assignment, registration or shipment eligibility changed after the match.
            # The match is committed. Leave its original link pending for staff.
            linked = False
        report(linked)

    transaction.on_commit(deliver)


def link_transaction(actor, lab_id):
    """Recheck the originating assignment for each database step, outside network calls."""
    return lab_scope(actor, lab_id) if lab_id else transaction.atomic()


def origin(url):
    """Only a configured HTTPS origin. No base path, redirect or request-supplied host."""
    try:
        URLValidator(schemes=["https"])(url)
        parts = urlsplit(url)
        if (
            parts.username is None
            and parts.password is None
            and not parts.path
            and not parts.query
            and not parts.fragment
            and parts.port != 0
            and url == f"https://{parts.netloc}"
        ):
            return parts.netloc
    except ValidationError, ValueError:
        pass
    return ""


def enabled(token):
    if (
        settings.LAB_OPS_SUPPLY_TOKEN
        and settings.LAB_OPS_SUPPLY_TOKEN == settings.LAB_OPS_PICKUP_TOKEN
    ):
        return False
    return bool(token and origin(settings.LAB_OPS_URL) and origin(settings.PUBLIC_BASE_URL))


def _request(token, path, *, body=None, key=None):
    if not enabled(token):
        raise Unavailable
    connection = HTTPSConnection(origin(settings.LAB_OPS_URL), timeout=4)
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if body is not None:
        headers.update({"Content-Type": "application/json", "Idempotency-Key": key})
    try:
        connection.request("GET" if body is None else "POST", path, body=body, headers=headers)
        response = connection.getresponse()
        if response.status == 404:
            return None
        if response.status != 200 or response.headers.get_content_type() != "application/json":
            raise Unavailable
        raw = response.read(MAX_RESPONSE + 1)
        if len(raw) > MAX_RESPONSE:
            raise Unavailable
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise Unavailable
        return data
    except (OSError, HTTPException, ValueError, RecursionError) as exc:
        raise Unavailable from exc
    finally:
        connection.close()


def short_text(fields, key, limit):
    value = fields.get(key, "")
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise Unavailable
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise Unavailable from exc
    return value


def read_order(token, account, number):
    if not account or len(account) > 40 or not TICKET.fullmatch(number):
        return None
    query = urlencode({"account_code": account})
    data = _request(token, f"/api/v1/orders/{number}/?{query}")
    if data is None or data.get("number") != number or data.get("account_code") != account:
        return None
    return _checked_order(data, account)


def _checked_order(data, account):
    if (
        not isinstance(data, dict)
        or data.get("account_code") != account
        or not TICKET.fullmatch(short_text(data, "number", 20))
    ):
        raise Unavailable
    status = data.get("status")
    if (
        not isinstance(status, str)
        or status not in STATUSES
        or not isinstance(data.get("fields"), dict)
    ):
        raise Unavailable
    return data


def open_orders(token, account, cursor=""):
    """One page of the same account's open tickets, including older unchanged requests."""
    if not account or len(account) > 40:
        raise Unavailable
    params = {"account_code": account, "changed_since": "1970-01-01T00:00:00Z", "limit": 10}
    if cursor:
        params["cursor"] = cursor
    data = _request(token, "/api/v1/orders/?" + urlencode(params))
    if not data or not isinstance(data.get("orders"), list) or "next_cursor" not in data:
        raise Unavailable
    following = data["next_cursor"]
    if following is not None and (not short_text(data, "next_cursor", 4096) or following == cursor):
        raise Unavailable
    rows = [_checked_order(row, account) for row in data["orders"]]
    return [row for row in rows if row["status"] in OPEN], following


def link(token, reference, key):
    # Exact request bytes and the same opaque key are required even after a lost reply.
    body = json.dumps(reference, sort_keys=True, separators=(",", ":")).encode()
    answer = _request(token, "/api/v1/ticket-links/", body=body, key=key)
    if not answer or type(answer.get("accepted")) is not int or answer["accepted"] != 1:
        raise Unavailable
