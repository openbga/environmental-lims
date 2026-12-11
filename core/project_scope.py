"""The project-manager scope of a list: "My projects".

`Project.project_manager` is the laboratory person who looks after a project. Clients and projects
opens on the projects the signed-in person manages, so every list that page links to takes the
same filter (`manager=me`), built here once: the dashboard figure and the list it opens read the
same lookup.
"""

from django.db.models import Q

MANAGER_CHOICES = [("", "Any project"), ("me", "My projects")]


def managed_by(user, prefix="project"):
    """A Q matching rows whose project (reached through `prefix`, for example
    "sample__order__project") is managed by `user`."""
    return Q(**{f"{prefix}__project_manager": user})


def apply_manager(queryset, value, user, prefix="project"):
    """Narrow `queryset` to the projects `user` manages when `value` is "me"."""
    return queryset.filter(managed_by(user, prefix)) if value == "me" else queryset
