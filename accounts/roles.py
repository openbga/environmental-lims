from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.db.models import Q

from core.workspaces import assignment_filter

from .models import User

ROLES = ("admin", "custodian", "analyst", "reviewer", "approver", "project_manager")
RECEIPT_ROLES = ("custodian", "project_manager")
OPERATIONAL_ROLES = frozenset({"custodian", "analyst", "reviewer", "project_manager"})


def assigned_groups(user):
    """Recorded group names, before expanding the admin group's operational roles."""
    if not user.is_authenticated or not user.is_active or user.client_id is not None:
        return []
    return list(
        user.groups.filter(assignment_filter(user)).order_by("name").values_list("name", flat=True)
    )


def expand_roles(groups):
    """Expand the admin role without conferring approval or release authority."""
    roles = set(groups)
    if "admin" in roles:
        roles.update(OPERATIONAL_ROLES)
    return roles


def effective_roles(user):
    return expand_roles(assigned_groups(user))


def has_role(user, *roles):
    return bool(effective_roles(user).intersection(roles))


def require_role(user, *roles):
    if not has_role(user, *roles):
        raise PermissionDenied("Your role does not permit this action.")


def require_staff(user):
    require_role(user, *ROLES)


def release_holders():
    """Account-level grants for administration. Operations also require an assignment."""
    permission = Permission.objects.filter(
        codename="authorize_release", content_type__app_label="accounts"
    )
    return User.objects.filter(is_active=True, client=None).filter(
        Q(user_permissions__in=permission) | Q(groups__permissions__in=permission)
    )


def can_authorize_release(user):
    """Check the assignment and current grant together. Superuser status grants neither."""
    if not user.is_authenticated or not user.is_active or user.client_id is not None:
        return False
    return release_holders().filter(assignment_filter(user), pk=user.pk).exists()


def require_release_authority(user):
    if not can_authorize_release(user):
        raise PermissionDenied("Explicit report release permission is required.")
