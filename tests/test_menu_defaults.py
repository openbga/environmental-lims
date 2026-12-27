"""Role starting links for the shared staff menu."""

import re

import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse

from accounts.models import User
from accounts.roles import ROLES
from core import menu_defaults
from core.concurrency import record_token
from core.models import AuditEvent, Lab
from receipt.models import Client

pytestmark = pytest.mark.django_db


def top_bar(client):
    response = client.get(reverse("dashboard"))
    assert response.status_code == 200
    return re.findall(r'data-shortcut="([^"]+)"', response.content.decode())


@pytest.mark.parametrize("role", ROLES)
def test_role_starts_with_its_own_visible_links_before_lab_setup(client, staff, role):
    client.force_login(staff("defaults-" + role, role))
    assert top_bar(client) == menu_defaults.BUILT_IN[role]
    assert set(menu_defaults.BUILT_IN[role]) <= set(menu_defaults.choices_for(role))


def test_combined_roles_deduplicate_and_recheck_each_role(client, staff):
    lab = Lab.objects.create(name="Example laboratory")
    user = staff("two-roles", "reviewer")
    user.groups.add(Group.objects.get_or_create(name="analyst")[0])
    client.force_login(user)
    assert top_bar(client) == ["dashboard", "worklist", "batches", "samples", "review"]
    # Old entries may have been removed from the role even if another role still grants them.
    lab.menu_defaults = {"analyst": ["review", "batches", "obsolete"], "reviewer": ["training"]}
    lab.save()
    assert top_bar(client) == ["batches", "training"]
    user.groups.remove(Group.objects.get(name="analyst"))
    assert top_bar(client) == ["training"]


def test_admin_saves_audited_role_choices_and_stale_edit_keeps_the_input(client, staff):
    lab = Lab.objects.create(name="Example laboratory")
    admin = staff("role-editor", "admin")
    client.force_login(admin)
    url = reverse("menu-defaults")
    page = client.get(url)
    assert page.status_code == 200
    form = page.context["form"]
    assert set(form.fields) == {*ROLES, "original_state"}
    assert "accounts-roles" not in dict(form.fields["admin"].choices)
    assert "reports" not in dict(form.fields["analyst"].choices)
    initial = {key: field.initial for key, field in form.fields.items()}
    assert client.post(url, initial).status_code == 302
    assert not AuditEvent.objects.filter(action="lab.menu_defaults_changed").exists()

    updates = {"analyst": ["training", "worklist"], "reviewer": []}
    response = client.post(url, initial | updates)
    assert response.url == reverse("dashboard")
    lab.refresh_from_db()
    assert lab.menu_defaults == updates
    event = AuditEvent.objects.get(action="lab.menu_defaults_changed")
    assert event.actor == admin
    assert event.before == menu_defaults.BUILT_IN
    assert event.after == menu_defaults.BUILT_IN | updates
    assert top_bar(client) == menu_defaults.BUILT_IN["admin"]
    assert client.get(url).context["form"]["analyst"].value() == ["training", "worklist"]

    stale = client.post(url, initial | {"analyst": ["batches"]})
    assert "changed after you opened" in stale.content.decode()
    assert stale.context["form"]["analyst"].value() == ["batches"]
    lab.refresh_from_db()
    assert lab.menu_defaults == updates
    assert AuditEvent.objects.filter(action="lab.menu_defaults_changed").count() == 1
    client.force_login(staff("starts-with-choices", "analyst"))
    assert top_bar(client) == ["training", "worklist"]
    client.force_login(staff("starts-empty", "reviewer"))
    assert top_bar(client) == []
    assert b'data-favorite="review"' in client.get(reverse("dashboard")).content


def test_admin_cannot_give_a_role_an_unavailable_or_repeated_destination(client, staff):
    lab = Lab.objects.create(name="Example laboratory")
    admin = staff("invalid-choices", "admin")
    client.force_login(admin)
    url = reverse("menu-defaults")
    data = menu_defaults.BUILT_IN | {"original_state": record_token(lab)}
    for keys in (["catalog"], ["reports"], ["worklist", "worklist"]):
        assert client.post(url, data | {"analyst": keys}).context["form"].errors
        with pytest.raises(ValidationError):
            menu_defaults.save_defaults(
                actor=admin,
                selections=menu_defaults.BUILT_IN | {"analyst": keys},
                expected_state=record_token(lab),
            )
    assert client.post(url, menu_defaults.BUILT_IN).context["form"].errors
    lab.refresh_from_db()
    assert lab.menu_defaults == {}
    assert not AuditEvent.objects.filter(action="lab.menu_defaults_changed").exists()


def test_roles_and_portal_users_cannot_edit_defaults(client, staff):
    lab = Lab.objects.create(name="Example laboratory")
    url = reverse("menu-defaults")
    assert client.get(url).status_code == 302
    portal = User.objects.create_user("client-menu", client=Client.objects.create(name="Example"))
    for actor in (staff("ordinary-user", "project_manager"), portal):
        client.force_login(actor)
        assert client.get(url).status_code == 403
        assert client.post(url, {"original_state": record_token(lab)}).status_code == 403
        assert f'href="{url}"' not in client.get(reverse("dashboard")).content.decode()
        with pytest.raises(PermissionDenied):
            menu_defaults.save_defaults(
                actor=actor, selections=menu_defaults.BUILT_IN, expected_state=record_token(lab)
            )
