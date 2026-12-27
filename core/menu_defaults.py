"""Starting favorites for staff in the selected laboratory."""

from django.core.exceptions import ValidationError
from django.db import transaction

from accounts.roles import ROLES, expand_roles, require_role

from .audit import record_event
from .concurrency import check_original_state
from .models import Lab
from .templatetags.navigation import role_items
from .workspaces import current_lab_id

BUILT_IN = {
    "admin": ["dashboard", "samples", "clients"],
    "custodian": ["dashboard", "samples", "client-submissions"],
    "analyst": ["dashboard", "worklist", "batches"],
    "reviewer": ["dashboard", "samples", "review"],
    "approver": ["dashboard", "reports", "training"],
    "project_manager": ["dashboard", "samples", "clients"],
}


def choices_for(role):
    """A personal permission or deployment-owner account is never a role-wide grant."""
    return role_items(expand_roles([role]))


def defaults_for(lab, role):
    settings = lab.menu_defaults if lab is not None else {}
    keys = settings.get(role) if isinstance(settings, dict) else None
    if not isinstance(keys, list):
        return BUILT_IN[role]
    # A destination may have gone away or moved to a different role since the last edit.
    allowed = choices_for(role)
    return list(dict.fromkeys(key for key in keys if key in allowed))


def starting_favorites(lab, groups):
    """Combine assigned roles once, in stable order. Admin's implied roles add no extras."""
    return list(
        dict.fromkeys(key for role in ROLES if role in groups for key in defaults_for(lab, role))
    )


@transaction.atomic
def save_defaults(*, actor, selections, expected_state):
    require_role(actor, "admin")
    if not expected_state or set(selections) != set(ROLES):
        raise ValidationError("Reload the role defaults before saving.")
    lab = Lab.objects.select_for_update().filter(pk=current_lab_id()).first()
    if lab is None:
        raise ValidationError("Set up the laboratory before saving role defaults.")
    check_original_state(lab, expected_state)
    before = {role: defaults_for(lab, role) for role in ROLES}
    for role, keys in selections.items():
        allowed = choices_for(role)
        if (
            not isinstance(keys, list)
            or any(key not in allowed for key in keys)
            or len(set(keys)) != len(keys)
        ):
            raise ValidationError("Choose each destination once from the role’s menu.")
    if selections == before:
        return False
    lab.menu_defaults = {r: keys for r, keys in selections.items() if keys != BUILT_IN[r]}
    lab.save(update_fields=["menu_defaults"])
    record_event(
        actor=actor,
        action="lab.menu_defaults_changed",
        obj=lab,
        before=before,
        after=selections,
    )
    return True
