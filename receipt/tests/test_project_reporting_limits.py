from decimal import Decimal

import pytest
from django.urls import reverse

from core.models import AuditEvent
from receipt.models import Client, Project, ProjectReportingLimit

pytestmark = pytest.mark.django_db


@pytest.fixture
def requirement_input(intake):
    return {
        "analyte": intake["definition"].analyte_id,
        "matrix": "water",
        "unit": "mg/L",
        "basis": "",
        "limit": "0.0050000001",
        "source": "Synthetic contract",
        "reason": "Initial project requirement",
    }


def test_requirement_history_duplicate_stale_edit_and_end(client, intake, requirement_input):
    manager = intake["user"]("project_limits_manager", "project_manager")
    client.force_login(manager)
    project = intake["project"]
    home = reverse("receipt:project-requirements", args=[project.pk])
    add = reverse("receipt:project-requirement-add", args=[project.pk])
    assert client.get(add).status_code == 200

    assert client.post(add, requirement_input).url == home
    limit = project.reporting_limits.get()
    assert limit.limit == Decimal("0.0050000001")
    duplicate = client.post(add, requirement_input)
    assert "A requirement already exists" in duplicate.content.decode()
    assert project.reporting_limits.count() == 1

    edit = reverse("receipt:project-requirement-edit", args=[project.pk, limit.pk])
    original_revision = limit.revision
    changes = requirement_input | {
        "expected_revision": original_revision,
        "limit": "0.02",
        "source": "Revised synthetic contract",
        "reason": "Changed contract",
    }
    assert client.post(edit, changes).url == home

    manager2 = intake["user"]("project_limits_manager_two", "project_manager")
    client.force_login(manager2)
    stale = client.post(edit, changes | {"limit": "0.03"})
    assert "Reload and review" in stale.content.decode()
    assert stale.context["form"]["limit"].value() == "0.03"
    limit.refresh_from_db()
    assert limit.limit == Decimal("0.02")

    end = reverse("receipt:project-requirement-end", args=[project.pk, limit.pk])
    assert client.get(end).status_code == 200
    assert (
        client.post(end, {"reason": "Contract ended", "expected_revision": limit.revision}).url
        == home
    )
    limit.refresh_from_db()
    assert not limit.is_active
    page = client.get(home).content.decode()
    for text in ("0.0050000001", "0.02", "Changed contract", "Contract ended", manager2.username):
        assert text in page
    history = AuditEvent.objects.filter(
        object_type="receipt.projectreportinglimit", object_id=str(limit.pk)
    ).order_by("occurred_at", "pk")
    assert history.count() == 3
    assert history[1].before["limit"] == "0.0050000001"
    assert history[1].actor == manager
    assert history[2].actor == manager2
    assert client.post(add, requirement_input).url == home


@pytest.mark.parametrize(
    ("invalid", "field"),
    [
        ({"limit": "0"}, "limit"),
        ({"limit": "0.00000000001"}, "limit"),
        ({"limit": "NaN"}, "limit"),
        ({"source": ""}, "source"),
        ({"reason": "   "}, "reason"),
        ({"matrix": "soil"}, "basis"),
        ({"basis": "dry"}, "basis"),
    ],
)
def test_validation_keeps_entered_values(client, intake, requirement_input, invalid, field):
    client.force_login(intake["user"]("requirements_manager", "project_manager"))
    url = reverse("receipt:project-requirement-add", args=[intake["project"].pk])
    response = client.post(url, requirement_input | invalid)
    assert response.status_code == 200
    form = response.context["form"]
    assert form.errors.get(field)
    assert form["unit"].value() == "mg/L"
    assert not ProjectReportingLimit.objects.exists()


def test_staff_read_and_scope_of_edit_and_lookup(client, intake, requirement_input):
    project = intake["project"]
    home = reverse("receipt:project-requirements", args=[project.pk])
    add = reverse("receipt:project-requirement-add", args=[project.pk])
    lookup = reverse("lookup", args=["analytes"])
    client.force_login(intake["actor"])
    response = client.get(home)
    assert response.status_code == 200
    assert not response.context["can_manage"]
    assert f'href="{add}"' not in response.content.decode()
    assert client.get(lookup, {"q": "Synthetic"}).status_code == 200
    assert client.post(add, requirement_input).status_code == 403

    for owner in [intake["client"], Client.objects.create(name="Other synthetic client")]:
        client.force_login(intake["user"](f"client_limits_{owner.pk}", client=owner))
        assert client.get(home).status_code == 403
        assert client.get(lookup).status_code == 403
        assert client.post(add, requirement_input).status_code == 403

    client.force_login(intake["user"]("requirements_manager", "project_manager"))
    assert client.post(add, requirement_input).status_code == 302
    limit = project.reporting_limits.get()
    other = Project.objects.create(client=project.client, name="Other synthetic project")
    edit = reverse("receipt:project-requirement-edit", args=[other.pk, limit.pk])
    assert (
        client.post(edit, requirement_input | {"expected_revision": limit.revision}).status_code
        == 404
    )
