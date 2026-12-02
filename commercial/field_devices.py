"""Register browsers for client accounts and record revocations by lab intake staff."""

from uuid import UUID

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import ProhibitNullCharactersValidator
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from core.audit import record_event

from .models import FieldDevice
from .permissions import INTAKE_ROLES, require_client_user, require_role


def current_device(user, browser_id):
    """Read this account's registration for its current client, including a revocation."""
    if not user.is_authenticated or not user.is_active or user.client_id is None:
        return None
    try:
        browser_id = UUID(str(browser_id))
    except ValueError:
        return None
    return FieldDevice.objects.filter(
        owner=user,
        client_id=user.client_id,
        owner__is_active=True,
        owner__client_id=F("client_id"),
        browser_id=browser_id,
    ).first()


def _lock_actor(actor):
    actor = get_user_model().objects.select_for_update(no_key=True).filter(pk=actor.pk).first()
    if actor is None:
        raise PermissionDenied("This action requires an active account.")
    return actor


def _device_state(device):
    return {
        "owner": device.owner_id,
        "client": device.client_id,
        "name": device.name,
        "registered_at": device.registered_at.isoformat(),
        "revoked_at": device.revoked_at.isoformat() if device.revoked_at else None,
        "revoked_by": device.revoked_by_id,
    }


@transaction.atomic
def register_device(*, actor, browser_id, name):
    require_client_user(actor)
    requested_client = actor.client_id
    # Hold the account's current client assignment through registration, including the first
    # request for a browser for which there is no device row to lock yet.
    actor = _lock_actor(actor)
    require_client_user(actor)
    if actor.client_id != requested_client:
        raise PermissionDenied("The client account has changed. Reload the page and try again.")
    try:
        browser_id = UUID(str(browser_id))
    except ValueError as exc:
        raise ValidationError({"browser_id": "A valid browser identifier is required."}) from exc
    try:
        name = FieldDevice._meta.get_field("name").clean((name or "").strip(), None)
        ProhibitNullCharactersValidator()(name)
    except ValidationError as exc:
        raise ValidationError({"name": exc}) from exc

    device, created = FieldDevice.objects.select_for_update().get_or_create(
        owner=actor, client_id=actor.client_id, browser_id=browser_id, defaults={"name": name}
    )
    if created:
        record_event(
            actor=actor, action="field_device.registered", obj=device, after=_device_state(device)
        )
    elif device.revoked_at is not None:
        raise ValidationError({"name": "The laboratory revoked this registration."})
    elif device.name != name:
        raise ValidationError({"name": "This browser is already registered with a different name."})
    return device


@transaction.atomic
def revoke_device(*, actor, pk, reason):
    actor = _lock_actor(actor)
    require_role(actor, *INTAKE_ROLES)
    # Keep a qualifying intake membership through the mutation. The admin group inherits it.
    membership = (
        get_user_model()
        .groups.through.objects.select_for_update(of=("self",))
        .filter(user_id=actor.pk, group__name__in=(*INTAKE_ROLES, "admin"))
        .order_by("pk")
        .first()
    )
    if membership is None:
        raise PermissionDenied("Your role does not permit this action.")
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError({"reason": "Enter a reason for revoking this registration."})
    try:
        ProhibitNullCharactersValidator()(reason)
    except ValidationError as exc:
        raise ValidationError({"reason": exc}) from exc

    device = FieldDevice.objects.select_for_update().get(pk=pk)
    if device.revoked_at is not None:
        return device

    before = _device_state(device)
    device.revoked_at = timezone.now()
    device.revoked_by = actor
    device.revocation_reason = reason
    device.save(update_fields=["revoked_at", "revoked_by", "revocation_reason"])
    record_event(
        actor=actor,
        action="field_device.revoked",
        obj=device,
        before=before,
        after=_device_state(device),
        reason=reason,
    )
    return device
