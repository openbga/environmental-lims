"""Match a submitted shipment to one pickup, independently of acceptance and receipt."""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from uuid import uuid4

from django.conf import settings
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import CharField, Exists, OuterRef
from django.db.models.functions import Cast
from django.urls import reverse
from django.utils import timezone

from accounts.roles import require_role
from core import lab_ops
from core.audit import record_event
from core.models import AuditEvent
from receipt.models import Client, Project

from . import field_devices
from .models import Submission
from .permissions import INTAKE_ROLES
from .selectors import history

MANUAL = "submission.pickup_reference"
MATCHED = "submission.pickup_matched"
UPDATED = "submission.pickup_checked"
LINKED = "submission.pickup_linked"
TITLES = {
    MANUAL: "Pickup reference recorded",
    MATCHED: "Pickup matched",
    UPDATED: "Pickup checked",
    LINKED: "Pickup link confirmed",
}
UNAVAILABLE = "Cannot check pickups right now. Try again later or keep a typed reference."
NO_MATCH = "No open pickup with that number was found for this account."
RECHECK = "The shipment or pickup changed. Reopen the pickup form and check again."
SALT = "commercial.pickup"
STATES = (Submission.Status.SUBMITTED, Submission.Status.ACCEPTED)


def enabled():
    return lab_ops.enabled(settings.LAB_OPS_PICKUP_TOKEN)


def request_url():
    path = settings.LAB_OPS_PICKUP_FORM_PATH
    if enabled() and re.fullmatch(r"/[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*/?", path):
        return settings.LAB_OPS_URL + path
    return ""


def filter_links(shipments, state):
    if not state:
        return shipments
    events = AuditEvent.objects.filter(
        object_type=Submission._meta.label_lower, object_id=Cast(OuterRef("pk"), CharField())
    )
    return shipments.filter(Exists(events.filter(action=MATCHED))).filter(
        Exists(events.filter(action=LINKED))
        if state == "linked"
        else ~Exists(events.filter(action=LINKED))
    )


def details(shipment, *, events=None, staff=False):
    """Local projection only. Keep the courier (a possible staff-only answer) out of the portal."""
    if events is None:
        events = history(shipment).filter(action__in=TITLES)
    latest = {}
    for event in events:
        if event.action in TITLES:
            latest[event.action] = event
    event = latest.get(UPDATED) or latest.get(MATCHED) or latest.get(MANUAL)
    if not event:
        return None
    data = event.after
    return {
        "number": data["number"],
        "manual": event.action == MANUAL,
        "linked": LINKED in latest,
        "status": _status_label(data.get("status", "")),
        "ready_at": data.get("ready_at", ""),
        "count": data.get("count", ""),
        "picked_up_at": data.get("picked_up_at", ""),
        "site": data.get("site", ""),
        "courier": data.get("courier", "") if staff else "",
        "by": data["by"],
        "at": event.occurred_at
        if event.action == MANUAL
        else datetime.fromisoformat(data["checked_at"]),
    }


def _status_label(status):
    return {
        "waiting_client": "waiting for client",
        "waiting_third_party": "waiting for third party",
    }.get(status, status)


def _minutes(fields, key):
    value = lab_ops.short_text(fields, key, 16)
    if value:
        try:
            if (
                datetime.strptime(value, "%Y-%m-%d %H:%M").isoformat(" ", timespec="minutes")
                != value
            ):
                raise lab_ops.Unavailable
        except ValueError as exc:
            raise lab_ops.Unavailable from exc
    return value


def _projection(data):
    fields = data["fields"]
    site = data.get("site") or {}
    if not isinstance(site, dict):
        raise lab_ops.Unavailable
    count = lab_ops.short_text(fields, "container-count", 60)
    if count and not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", count):
        raise lab_ops.Unavailable
    return {
        "number": data["number"],
        "status": data["status"],
        "site": " · ".join(
            filter(
                None, (lab_ops.short_text(site, "code", 80), lab_ops.short_text(site, "name", 200))
            )
        ),
        "ready_at": _minutes(fields, "ready-at"),
        "count": count,
        "courier": lab_ops.short_text(fields, "courier", 160),
        "picked_up_at": _minutes(fields, "picked-up-at"),
    }


def _read(account, number, *, open_only=True):
    try:
        data = lab_ops.read_order(settings.LAB_OPS_PICKUP_TOKEN, account, number)
        if not data or (open_only and data["status"] not in lab_ops.OPEN):
            raise ValidationError(
                NO_MATCH
                if open_only
                else "This pickup cannot be verified for the shipment account."
            )
        return _projection(data)
    except lab_ops.Unavailable as exc:
        raise ValidationError(UNAVAILABLE) from exc


def pending(pickup):
    return bool(pickup and not pickup["manual"] and not pickup["linked"])


def editable(shipment):
    return shipment.status in STATES and shipment.project.is_active and shipment.client.is_active


def _locked(actor, browser_id, submission_id, *, retry=False):
    device = None
    if browser_id is not None:
        actor = field_devices._lock_client_actor(actor)
        device = field_devices._lock_active_device(actor, browser_id)
    else:
        actor = field_devices._lock_actor(actor)
        require_role(actor, *INTAKE_ROLES)
    shipment = Submission.objects.select_for_update().get(pk=submission_id)
    if device and shipment.client_id != actor.client_id:
        raise PermissionDenied
    if shipment.status == Submission.Status.DRAFT:
        raise ValidationError("Choose a submitted or accepted shipment.")
    shipment.project = Project.objects.select_for_update(no_key=True).get(pk=shipment.project_id)
    shipment.client = Client.objects.select_for_update(no_key=True).get(pk=shipment.client_id)
    if shipment.project.client_id != shipment.client_id:
        raise PermissionDenied
    # Staff may finish the same committed link even if a return or cancellation
    # occurred after the original request. Recheck the exact account before sending.
    if not (retry and device is None) and not editable(shipment):
        raise ValidationError(
            "Choose a submitted or accepted shipment on an active project and client."
        )
    return actor, device, shipment


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _state(actor, device, shipment):
    last = history(shipment).filter(action__in=(MANUAL, MATCHED, UPDATED)).last()
    return _digest(
        [
            actor.pk,
            device.pk if device else None,
            shipment.pk,
            shipment.revision,
            shipment.client_id,
            shipment.client.account_number,
            str(last.pk) if last else None,
            settings.LAB_OPS_URL,
            settings.PUBLIC_BASE_URL,
        ]
    )


def _sign(state, kind, **data):
    return signing.dumps({"state": state, "kind": kind, **data}, salt=SALT)


def _verify(token, kind, state):
    try:
        data = signing.loads(token, salt=SALT, max_age=1200)
    except signing.BadSignature as exc:
        raise ValidationError(RECHECK) from exc
    if data["state"] != state or data["kind"] != kind:
        raise ValidationError(RECHECK)
    return data


@dataclass(frozen=True)
class EditState:
    shipment: Submission
    pickup: dict | None
    token: str | None


@transaction.atomic
def edit_state(*, actor, browser_id, submission_id):
    """Read the form and the revision it can replace under the same shipment lock."""
    actor, device, shipment = _locked(actor, browser_id, submission_id, retry=True)
    pickup = details(shipment, staff=device is None)
    if not editable(shipment):
        if device is None and pending(pickup):
            return EditState(shipment, pickup, None)
        raise ValidationError("There is no pending pickup link to retry.")
    return EditState(shipment, pickup, _sign(_state(actor, device, shipment), "form"))


def _check_account(shipment):
    if not shipment.client.account_number:
        raise ValidationError(
            "Ask the laboratory to set this client’s account code before checking Lab Ops."
        )
    if not enabled():
        raise ValidationError(UNAVAILABLE)


def choices(*, actor, browser_id, submission_id, token, number="", cursor=""):
    """List a page on demand. Bind each option to the actor, device and exact checked values."""
    with transaction.atomic():
        actor, device, shipment = _locked(actor, browser_id, submission_id)
        _check_account(shipment)
        state = _state(actor, device, shipment)
        _verify(token, "form", state)
        if history(shipment).filter(action=MATCHED).exists():
            raise ValidationError(RECHECK)
        account = shipment.client.account_number
    if cursor:
        cursor = _verify(cursor, "page", state)["cursor"]
    if number and not cursor:
        pickups, more = [_read(account, number)], None
    else:
        try:
            rows, more = lab_ops.open_orders(settings.LAB_OPS_PICKUP_TOKEN, account, cursor)
            pickups = [_projection(row) for row in rows]
        except lab_ops.Unavailable as exc:
            raise ValidationError(UNAVAILABLE) from exc
    # A lookup can outlast the registration or a change to the client account.
    with transaction.atomic():
        if state != _state(*_locked(actor, browser_id, submission_id)):
            raise ValidationError(RECHECK)
    options = []
    for pickup in pickups:
        token = _sign(state, "match", number=pickup["number"], digest=_digest(pickup))
        if device:
            pickup.pop("courier")
        options.append({**pickup, "status": _status_label(pickup["status"]), "token": token})
    return options, _sign(state, "page", cursor=more) if more else ""


def _who(actor, device):
    return {
        "by": actor.get_full_name() or actor.username,
        **({"field_device_id": device.pk, "field_device_name": device.name} if device else {}),
    }


@transaction.atomic
def record_manual(*, actor, browser_id, submission_id, number, token):
    actor, device, shipment = _locked(actor, browser_id, submission_id)
    _verify(token, "form", _state(actor, device, shipment))
    if history(shipment).filter(action=MATCHED).exists():
        raise ValidationError(RECHECK)
    number = number.strip()
    if not number or len(number) > 80 or "\x00" in number:
        raise ValidationError({"reference": "Enter a pickup reference of up to 80 characters."})
    record_event(
        actor=actor, action=MANUAL, obj=shipment, after={"number": number, **_who(actor, device)}
    )


def _same_account(shipment, match):
    return (
        match["client"] == shipment.client_id
        and match["account"] == shipment.client.account_number
        and match["server"] == settings.LAB_OPS_URL
        and match["public_url"] == settings.PUBLIC_BASE_URL
    )


def check(*, actor, browser_id, submission_id, option=None):
    """Recheck a selected pickup, or refresh a previously matched one even after closure."""
    with transaction.atomic():
        actor, device, shipment = _locked(actor, browser_id, submission_id)
        _check_account(shipment)
        state = _state(actor, device, shipment)
        match = history(shipment).filter(action=MATCHED).first()
        if option is not None:
            if match:
                raise ValidationError(RECHECK)
            choice = _verify(option, "match", state)
            number = choice["number"]
        else:
            if not match or not _same_account(shipment, match.after):
                raise ValidationError(RECHECK)
            number = match.after["number"]
    # No network call holds a shipment, account or device lock.
    account = shipment.client.account_number
    data = _read(account, number, open_only=not match)
    checked_at = timezone.now()
    if not match and choice["digest"] != _digest(data):
        raise ValidationError(RECHECK)
    with transaction.atomic():
        actor, device, shipment = _locked(actor, browser_id, submission_id)
        if state != _state(actor, device, shipment):
            raise ValidationError(RECHECK)
        after = {**data, **_who(actor, device), "checked_at": checked_at.isoformat()}
        if not match:
            after.update(
                client=shipment.client_id,
                account=account,
                server=settings.LAB_OPS_URL,
                public_url=settings.PUBLIC_BASE_URL,
                reference={
                    "ticket": number,
                    "record_type": "custody_form",
                    "identifier_scheme": "submission",
                    "identifier": shipment.number,
                    "url": settings.PUBLIC_BASE_URL
                    + reverse("commercial:submission-detail", args=[shipment.pk]),
                },
                key=str(uuid4()),
            )
        record_event(actor=actor, action=UPDATED if match else MATCHED, obj=shipment, after=after)


def send_link(*, actor, browser_id, submission_id, lab_id=None):
    """Only after local commit. A retry sends the original link with the original key."""
    with lab_ops.link_transaction(actor, lab_id):
        actor, device, shipment = _locked(actor, browser_id, submission_id, retry=True)
        events = history(shipment)
        if events.filter(action=LINKED).exists():
            return True
        event = events.filter(action=MATCHED).first()
        if not event:
            raise ValidationError("This shipment has no checked pickup.")
        match = event.after
        if not _same_account(shipment, match) or not enabled():
            return False
    try:
        if not lab_ops.read_order(settings.LAB_OPS_PICKUP_TOKEN, match["account"], match["number"]):
            return False
        with lab_ops.link_transaction(actor, lab_id):
            actor, device, shipment = _locked(actor, browser_id, submission_id, retry=True)
            if not _same_account(shipment, match):
                return False
        lab_ops.link(settings.LAB_OPS_PICKUP_TOKEN, match["reference"], match["key"])
    except lab_ops.Unavailable:
        return False
    with lab_ops.link_transaction(actor, lab_id):
        shipment = Submission.objects.select_for_update().get(pk=submission_id)
        if not history(shipment).filter(action=LINKED).exists():
            record_event(
                actor=actor,
                action=LINKED,
                obj=shipment,
                after={"number": match["number"], **_who(actor, device)},
            )
    return True
