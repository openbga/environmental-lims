"""Match a kit to a supply order without making packing depend on Lab Ops."""

from datetime import date, datetime
from uuid import uuid4

from django.conf import settings
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from accounts.roles import require_role
from core import lab_ops
from core.audit import record_event
from core.models import AuditEvent
from core.workspaces import assigned

from .kit_models import Kit, KitTemplate
from .kits import PACK_ROLES, STALE, pack_kit

MATCHED = "receipt.kit.order_matched"
LINKED = "receipt.kit.order_linked"
SALT = "receipt.kit.supply-order"
RECHECK = "Check the supply order again before confirming this match."
UNAVAILABLE = (
    "Lab Ops could not confirm the order. Check again or pack without a match to keep "
    "the typed reference."
)


def enabled():
    return lab_ops.enabled(settings.LAB_OPS_SUPPLY_TOKEN)


def _order(template, number):
    client = template.project.client
    if not client.account_number:
        raise ValidationError("The template's client needs an account code to check an order.")
    if not template.is_active or not client.is_active or not template.project.is_active:
        raise ValidationError("Choose an active template, project and client.")
    try:
        data = lab_ops.read_order(settings.LAB_OPS_SUPPLY_TOKEN, client.account_number, number)
        if not data or data["status"] not in lab_ops.OPEN:
            raise ValidationError(
                {"order_reference": "No open supply order matches this client and order number."}
            )
        fields = data["fields"]
        if {"ready-at", "container-count", "courier", "picked-up-at"}.intersection(fields):
            raise lab_ops.Unavailable
        shipped = fields.get("shipped-on", "")
        tracking = lab_ops.short_text(fields, "tracking", 500)
        if not isinstance(shipped, str) or (
            shipped and date.fromisoformat(shipped).isoformat() != shipped
        ):
            raise lab_ops.Unavailable
    except (lab_ops.Unavailable, ValueError) as exc:
        raise ValidationError(UNAVAILABLE) from exc
    return {
        "client": client.pk,
        "account": client.account_number,
        "template": template.pk,
        "revision": template.revision,
        "number": number,
        "status": data["status"],
        "shipped_on": shipped,
        "tracking": tracking,
        "server": settings.LAB_OPS_URL,
        "public_url": settings.PUBLIC_BASE_URL,
    }


def check_order(*, actor, template, number, expected_revision):
    require_role(actor, *PACK_ROLES)
    if expected_revision is not None and template.revision != expected_revision:
        raise ValidationError(STALE)
    if not number:
        raise ValidationError({"order_reference": "Enter a supply order number to check."})
    order = _order(template, number)
    token = signing.dumps(
        {"order": order, "actor": actor.pk, "key": str(uuid4())}, salt=SALT, compress=True
    )
    return {**order, "checked_at": timezone.now()}, token


def _already_packed(actor, key):
    match = AuditEvent.objects.filter(
        actor=actor, object_type="receipt.kit", action=MATCHED, after__key=key
    ).first()
    return Kit.objects.get(pk=match.object_id) if match else None


def pack_matched(*, actor, template, number, token):
    require_role(actor, *PACK_ROLES)
    try:
        checked = signing.loads(token, salt=SALT, max_age=1200)
    except signing.BadSignature as exc:
        raise ValidationError(RECHECK) from exc
    order, key = checked["order"], checked["key"]
    if (
        actor.pk != checked["actor"]
        or template.pk != order["template"]
        or number != order["number"]
        or template.project.client_id != order["client"]
        or template.project.client.account_number != order["account"]
    ):
        raise ValidationError(RECHECK)
    if existing := _already_packed(actor, key):
        return existing
    # Recheck the live projection before opening the packing transaction.
    if _order(template, number) != order:
        raise ValidationError("The order or template changed. " + RECHECK)
    checked_at = timezone.now()
    with transaction.atomic():
        template = KitTemplate.objects.select_for_update().get(pk=template.pk)
        if existing := _already_packed(actor, key):
            return existing
        kit = pack_kit(
            actor=actor,
            template=template,
            order_reference=number,
            expected_revision=order["revision"],
        )
        # pack_kit holds the template, project and client locks until this block commits.
        if (
            kit.project.client_id != order["client"]
            or kit.project.client.account_number != order["account"]
        ):
            raise ValidationError(RECHECK)
        reference = {
            "ticket": number,
            "record_type": "other",
            "identifier_scheme": "bottle-kit",
            "identifier": kit.number,
            "url": order["public_url"] + reverse("receipt:kit-detail", args=[kit.pk]),
        }
        record_event(
            actor=actor,
            action=MATCHED,
            obj=kit,
            after={
                **order,
                "checked_at": checked_at.isoformat(),
                "key": key,
                "reference": reference,
            },
        )
    return kit


def order_details(events):
    """Read the immutable check and confirmation already loaded for an authorized kit."""
    match = next((event.after for event in events if event.action == MATCHED), None)
    if not match:
        return None
    return {
        **match,
        "checked_at": datetime.fromisoformat(match["checked_at"]),
        "linked": any(event.action == LINKED for event in events),
    }


def _same_client(kit, match):
    return Kit.objects.filter(
        pk=kit.pk,
        project__client_id=match["client"],
        project__client__account_number=match["account"],
    ).exists()


def _require_link_access(actor):
    # The request's user can outlive a deactivation during commit or the order lookup.
    if not assigned(actor):
        raise PermissionDenied
    require_role(actor, *PACK_ROLES)


def send_link(*, actor, kit, lab_id=None):
    """Send only after packing commits. Concurrent retries use exactly the same request."""
    with lab_ops.link_transaction(actor, lab_id):
        _require_link_access(actor)
        history = AuditEvent.objects.filter(object_type="receipt.kit", object_id=str(kit.pk))
        if history.filter(action=LINKED).exists():
            return True
        event = history.filter(action=MATCHED).first()
        if not event:
            raise ValidationError("This kit has no matched supply order.")
        match = event.after
        if (
            match["server"] != settings.LAB_OPS_URL
            or match["public_url"] != settings.PUBLIC_BASE_URL
            or not _same_client(kit, match)
        ):
            return False
    try:
        # The write endpoint accepts no account code. Recheck membership before each attempt.
        if not lab_ops.read_order(settings.LAB_OPS_SUPPLY_TOKEN, match["account"], match["number"]):
            return False
        with lab_ops.link_transaction(actor, lab_id):
            _require_link_access(actor)
            if not _same_client(kit, match):
                return False
        lab_ops.link(settings.LAB_OPS_SUPPLY_TOKEN, match["reference"], match["key"])
    except lab_ops.Unavailable:
        return False
    with lab_ops.link_transaction(actor, lab_id):
        Kit.objects.select_for_update().get(pk=kit.pk)
        if not history.filter(action=LINKED).exists():
            record_event(actor=actor, action=LINKED, obj=kit, after={"number": match["number"]})
    return True
