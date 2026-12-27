"""Exercise the deployed PostgreSQL policies, including raw SQL, with an ordinary web role."""

from contextlib import nullcontext
from uuid import uuid4

import pytest
from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import CommandError, call_command
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client as Browser
from django.urls import reverse

from accounts.roles import can_authorize_release, has_role
from catalog.models import Analyte, Method, TestDefinition
from core import lab_profile
from core.lab_access import add_lab
from core.models import AuditEvent, Lab, LabCertificate
from core.workspaces import current_lab_id, isolation_ready, lab_scope, scoped_tables
from receipt.forms import ProjectForm
from receipt.models import Client, Order, Project
from receipt.services import create_project
from reporting.content import assemble
from reporting.models import ReportFile
from reporting.services import create_report, release_report

from .conftest import approve, make_sample, make_user

pytestmark = pytest.mark.django_db


@pytest.fixture
def owner(db):
    actor = make_user("lab-owner", "admin")
    actor.is_staff = actor.is_superuser = True
    actor.save()
    return actor


@pytest.fixture
def web_role(db):
    # Most tests roll back. Commit-boundary tests also need the same role in
    # the next transaction, so undo its temporary test grants explicitly.
    commits = connection.get_autocommit()
    role = f"lab_test_{uuid4().hex}"
    with connection.cursor() as cursor:
        cursor.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        if not cursor.fetchone()[0]:
            pytest.skip("Run the PostgreSQL role tests on an isolated superuser test cluster.")
        cursor.execute(f"CREATE ROLE {role} NOLOGIN")
        cursor.execute(f"GRANT USAGE ON SCHEMA public TO {role}")
        cursor.execute(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}"
        )
        cursor.execute(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role}")
        cursor.execute(f"SET ROLE {role}" if commits else f"SET LOCAL ROLE {role}")
    try:
        assert isolation_ready()
        yield role
    finally:
        with connection.cursor() as cursor:
            cursor.execute("RESET ROLE")
            if commits:
                cursor.execute(f"DROP OWNED BY {role}")
                cursor.execute(f"DROP ROLE {role}")


def switch(client, lab):
    return client.post(reverse("switch-lab", args=[lab.pk]))


def test_cannot_expand_under_a_database_owner(client, owner):
    Lab.objects.create(name="Main laboratory")
    with pytest.raises(ValidationError, match="separate web database"):
        add_lab(actor=owner, lab=Lab(name="Second laboratory"))
    Lab.objects.create(pk=2, name="Second laboratory")
    owner.labs.add(1, 2)
    client.force_login(owner)
    assert client.get(reverse("dashboard")).status_code == 403
    assert client.get(reverse("ready")).status_code == 503
    with pytest.raises(CommandError, match="separate web database"):
        call_command("check_lab_access")


def test_admin_expansion_and_account_assignment(client, owner, web_role):
    main = Lab.objects.create(name="Main laboratory")
    analyst = make_user("first-analyst", "analyst")
    portal = make_user("shared-client", client=Client.objects.create(name="Shared client"))
    client.force_login(owner)
    assert b"Add lab" in client.get(reverse("lab-profile")).content
    url = reverse("admin:core_lab_add")
    assert client.get(url).status_code == 200
    assert client.post(url, {"name": "West laboratory", "_save": "Save"}).status_code == 302
    west = Lab.objects.get(name="West laboratory")
    assert set(owner.labs.all()) == {main, west}
    assert list(analyst.labs.all()) == [main]
    assert not portal.labs.exists()
    assert client.get(reverse("dashboard")).wsgi_request.lab == west
    assert b"Manage access" in client.get(reverse("lab-profile")).content
    assert switch(client, main).status_code == 302
    assert client.post(url, {"name": "WEST LABORATORY"}).status_code == 200
    assert Lab.objects.count() == 2
    edit = reverse("admin:accounts_user_change", args=[analyst.pk])
    account = client.get(edit)
    assert b'id="add_id_labs"' not in account.content
    data = {
        "username": analyst.username,
        "email": analyst.email,
        "is_active": "on",
        "groups": [analyst.groups.get().pk],
        "labs": [main.pk, west.pk],
        "expected_labs": account.context["adminform"].form["expected_labs"].value(),
        "date_joined_0": "2026-01-01",
        "date_joined_1": "12:00:00",
        "_save": "Save",
    }
    response = client.post(edit, data)
    assert response.status_code == 302, response.context["adminform"].form.errors
    # An earlier copy of the form must not restore or remove a newer grant.
    stale = client.post(edit, {**data, "labs": [main.pk]})
    assert stale.status_code == 200
    assert b"Laboratory assignments changed" in stale.content
    assert set(analyst.labs.all()) == {main, west}
    users = reverse("admin:accounts_user_changelist")
    listing = client.get(users, {"labs__id__exact": west.pk})
    assert listing.status_code == 200
    assert set(listing.context["cl"].result_list) == {owner, analyst}
    assert b"Main laboratory, West laboratory" in listing.content
    edit_portal = reverse("admin:accounts_user_change", args=[portal.pk])
    forbidden = client.post(
        edit_portal,
        {
            **data,
            "username": portal.username,
            "email": portal.email,
            "client": portal.client_id,
            "groups": [],
            "expected_labs": "",
        },
    )
    assert b"Leave laboratory assignments empty for clients." in forbidden.content
    assert not portal.labs.exists()
    with lab_scope(owner, main.pk):
        event = AuditEvent.objects.get(action="account.updated")
        assert event.before["labs"] == [1] and event.after["labs"] == [1, 2]
        assert AuditEvent.objects.get(action="lab.created").actor == owner
    analyst.is_staff = True
    analyst.save()
    client.force_login(analyst)
    assert client.get(reverse("dashboard")).status_code == 200
    assert switch(client, west).status_code == 302
    assert client.get(url).status_code == 403
    analyst.labs.remove(west)
    assert client.post(reverse("receipt:project-create")).status_code == 403
    assert b"West laboratory" not in client.get(reverse("dashboard")).content
    assert switch(client, west).status_code == 403
    analyst.labs.clear()
    assert client.get(reverse("receipt:client-list")).status_code == 403


def test_role_and_lab_checks_are_independent(world, people, owner, web_role, client):
    west = add_lab(actor=owner, lab=Lab(name="West laboratory"))
    pm = people["pm"]
    pm.labs.add(west)
    with pytest.raises(PermissionDenied), lab_scope(people["approver"], west.pk):
        pytest.fail("Unassigned release authority")
    with lab_scope(pm, west.pk):
        assert has_role(pm, "project_manager")
        assert not can_authorize_release(people["approver"])
        assert not has_role(people["custodian"], "custodian")
        assert not Project.objects.exists()
        assert Client.objects.count() == 2
        assert (
            not ProjectForm()
            .fields["project_manager"]
            .queryset.filter(pk=people["custodian"].pk)
            .exists()
        )
        with pytest.raises(ValidationError):
            create_project(
                actor=pm, client=world["client_a"], name="West", project_manager=people["custodian"]
            )
        project = create_project(actor=pm, client=world["client_a"], name="West")
        assert project.workspace_id == west.pk
        with pytest.raises(IntegrityError), transaction.atomic():
            Order.objects.create(
                project=world["project_a"], coc_reference="Wrong laboratory", created_by=pm
            )
        with connection.cursor() as cursor:
            cursor.execute("SELECT name FROM receipt_project")
            assert cursor.fetchall() == [("West",)]
    assert current_lab_id() == 1
    assert not Project.objects.exists()
    assert not has_role(pm, "project_manager")
    client.force_login(pm)
    assert b"Test Creek" in client.get(reverse("receipt:project-list")).content
    assert switch(client, west).status_code == 302
    assert b"Test Creek" not in client.get(reverse("receipt:project-list")).content
    assert b"Example Utilities" in client.get(reverse("receipt:client-list")).content
    assert b"Changes to this account apply" in client.get(reverse("receipt:client-create")).content
    assert (
        b"Changes to this account apply"
        not in client.get(reverse("receipt:project-create")).content
    )
    for name, pk in [
        ("receipt:project-edit", world["project_a"].pk),
        ("receipt:sample-detail", world["sample_a"].pk),
        ("receipt:sample-labels", world["sample_a"].pk),
        ("reporting:report-detail", world["report_a"].pk),
    ]:
        assert client.get(reverse(name, args=[pk])).status_code == 404
    lookup = client.get(reverse("lookup", args=["active-projects"]))
    assert [row["value"] for row in lookup.json()["results"]] == [str(project.pk)]
    assert (
        client.post(reverse("receipt:project-edit", args=[world["project_a"].pk])).status_code
        == 404
    )
    assert client.get(reverse("switch-lab", args=[1])).status_code == 405


def test_release_and_client_download_preserve_both_boundaries(
    world, people, owner, web_role, client
):
    west = add_lab(actor=owner, lab=Lab(name="West laboratory"))
    west.members.add(*people.values())
    with lab_scope(owner, 1):
        lab_profile.save_certificate(
            actor=owner,
            instance=LabCertificate(authority="Example", number="EAST", show_on_reports=True),
        )
        report = world["report_a"]
        east = release_report(
            actor=people["approver"],
            report_id=report.pk,
            expected_fingerprint=assemble(report, actor=people["approver"]).fingerprint,
        )
    with lab_scope(owner, west.pk):
        lab_profile.save_identity(actor=owner, values={"city": "Westville"})
        project = create_project(actor=owner, client=world["client_a"], name="West creek")
        method = Method.objects.create(code="DEMO-ICP", version="r1", title="West ICP")
        test = TestDefinition.objects.create(
            method=method,
            analyte=Analyte.objects.create(name="Lead (synthetic)"),
            matrix="water",
            unit="mg/L",
            reporting_limit="0.0100",
        )
        sample = make_sample(project, "VR-WEST", [test], people["custodian"])
        approve(sample, people)
        report = create_report(actor=owner, project=project, title="West report", samples=[sample])
        assembly = assemble(report, actor=people["approver"])
        assert assembly.content["lab"]["name"] == west.name
        assert assembly.content["lab"]["address"] == ["Westville"]
        assert "certificates" not in assembly.content["lab"]
        issued = release_report(
            actor=people["approver"], report_id=report.pk, expected_fingerprint=assembly.fingerprint
        )
        assert ReportFile.objects.get().version_id == issued.pk
        assert not AuditEvent.objects.filter(
            object_id=str(east.pk), action="report.released"
        ).exists()
    with lab_scope(owner, 1):
        assert (
            ReportFile.objects.get().snapshot["content"]["lab"]["certificates"][0]["number"]
            == "EAST"
        )
    url = reverse("portal:report-pdf", args=[report.pk, 1])
    link = reverse("portal:report-detail", args=[report.pk], query={"laboratory": west.pk})
    client.force_login(world["user_a"])
    assert client.get(url).status_code == 404
    confirmation = client.get(link)
    assert confirmation.status_code == 200
    assert b"Switch to West laboratory" in confirmation.content
    assert b"West report" not in confirmation.content
    assert client.get(url).status_code == 404
    assert client.post(link, {"switch_to": 1}).status_code == 403
    assert client.post(link, {"switch_to": west.pk}).url == link
    assert client.get(link).status_code == 200
    assert client.get(url).status_code == 200
    assert client.get(reverse("lab-profile")).status_code == 403
    client.force_login(world["user_b"])
    client.get(reverse("portal:home"))
    assert client.post(link, {"switch_to": west.pk}).url == link
    assert client.get(link).status_code == 404
    assert client.get(url).status_code == 404


def test_menu_defaults_belong_to_the_selected_laboratory(owner, web_role, client):
    main = Lab.objects.create(name="Main")
    west = add_lab(actor=owner, lab=Lab(name="West"))
    url = reverse("menu-defaults")
    client.force_login(owner)
    first = client.get(url).context["form"]
    original = {key: field.initial for key, field in first.fields.items()}
    assert switch(client, west).status_code == 302
    assert client.post(url, original | {"admin": ["training"]}).context["form"].errors
    second = client.get(url).context["form"]
    data = {key: field.initial for key, field in second.fields.items()}
    assert client.post(url, data | {"admin": ["training"]}).status_code == 302
    main.refresh_from_db()
    west.refresh_from_db()
    assert main.menu_defaults == {}
    assert west.menu_defaults == {"admin": ["training"]}
    assert b'data-shortcut="training"' in client.get(reverse("dashboard")).content
    with lab_scope(owner, west.pk):
        assert AuditEvent.objects.get(action="lab.menu_defaults_changed").workspace_id == west.pk
    assert switch(client, main).status_code == 302
    assert b'data-shortcut="training"' not in client.get(reverse("dashboard")).content


def test_portal_link_waits_for_a_switch_and_keeps_its_filter(owner, web_role, client):
    main = Lab.objects.create(name="Main")
    user = make_user("customer", client=Client.objects.create(name="Shared client"))
    west = add_lab(actor=owner, lab=Lab(name="West"))
    url = reverse("portal:sample-list", query={"laboratory": west.pk, "status": "on_hold"})
    client.force_login(user)
    confirmation = client.get(url)
    assert confirmation.status_code == 200 and confirmation.wsgi_request.lab == main
    assert b"Switch to West" in confirmation.content and b"Stay in Main" in confirmation.content
    assert client.get(reverse("portal:sample-list"), {"laboratory": "missing"}).status_code == 404
    assert client.post(url, {"switch_to": west.pk}).url == url
    response = client.get(url)
    assert response.status_code == 200 and response.wsgi_request.lab == west
    assert response.context["filter_form"]["status"].value() == "on_hold"
    client.force_login(owner)
    assert client.get(url).status_code == 403


def test_notice_preferences_link_requires_client_confirmation(owner, web_role, client):
    main = Lab.objects.create(name="Main")
    west = add_lab(actor=owner, lab=Lab(name="West", notify_samples_received=True))
    url = reverse("account_notices", query={"laboratory": west.pk})
    client.force_login(owner)
    assert client.get(url).status_code == 403
    assert client.post(url, {"switch_to": west.pk}).status_code == 403

    client.force_login(make_user("customer", client=Client.objects.create(name="Shared client")))
    confirmation = client.get(url)
    assert confirmation.wsgi_request.lab == main
    assert b"Switch to West" in confirmation.content and b"Stay in Main" in confirmation.content
    assert client.post(url, {"switch_to": main.pk}).status_code == 403
    assert client.get(reverse("account_notices")).context["notices"] == []
    assert client.post(url, {"switch_to": west.pk}).url == url
    page = client.get(url)
    assert page.wsgi_request.lab == west
    assert [(row["label"], row["on"]) for row in page.context["notices"]] == [
        ("Samples received", True)
    ]


def test_switch_invalidates_open_forms(owner, web_role):
    Lab.objects.create(name="Main")
    west = add_lab(actor=owner, lab=Lab(name="West"))
    browser = Browser(enforce_csrf_checks=True)
    browser.force_login(owner)
    browser.get(reverse("dashboard"))
    token = browser.cookies["csrftoken"].value
    assert (
        browser.post(reverse("switch-lab", args=[west.pk]), HTTP_X_CSRFTOKEN=token).status_code
        == 302
    )
    assert (
        browser.post(reverse("receipt:project-create"), HTTP_X_CSRFTOKEN=token).status_code == 403
    )
    # Even if an old cookie is restored, a normal HTML form without an
    # X-VR-Lab header must still be refused.
    browser.cookies["csrftoken"] = token
    url = reverse("receipt:project-create")
    assert browser.post(url, {"csrfmiddlewaretoken": token}).status_code == 403
    assert browser.get(url).status_code == 200
    fresh = browser.cookies["csrftoken"].value
    assert fresh != token
    assert browser.post(url, {"csrfmiddlewaretoken": fresh}).status_code == 200
    stale = browser.get(reverse("receipt:project-create"), HTTP_X_VR_LAB="1", HTTP_X_VR_FORM="1")
    assert stale.status_code == 403 and stale["HX-Refresh"] == "true"
    assert browser.get(reverse("dashboard")).wsgi_request.lab == west


@pytest.mark.parametrize("portal", [False, True])
def test_late_page_does_not_block_a_current_lab_form(owner, web_role, portal):
    main = Lab.objects.create(name="Main")
    west = add_lab(actor=owner, lab=Lab(name="West"))
    shared = Client.objects.create(name="Shared client")
    browser = Browser(enforce_csrf_checks=True)
    if portal:
        browser.force_login(make_user("sampler", client=shared))
        url = reverse("field:device")
        data = {"name": "West tablet"}
    else:
        browser.force_login(owner)
        url = reverse("receipt:project-create")
        data = {"name": "West project", "client": shared.pk, "turnaround_days": 10}

    browser.get(reverse("dashboard"))
    old_token = browser.cookies["csrftoken"].value
    other_tab = Browser()
    other_tab.cookies.update(browser.cookies)
    late = other_tab.get(reverse("portal:sample-list" if portal else "receipt:sample-list"))
    assert late.status_code == 200 and late.wsgi_request.lab == main
    assert (
        browser.post(reverse("switch-lab", args=[west.pk]), HTTP_X_CSRFTOKEN=old_token).status_code
        == 302
    )
    form = browser.get(url)
    assert form.status_code == 200 and form.wsgi_request.lab == west

    # The first tab's response arrives after the browser has opened the West form.
    browser.cookies.update(late.cookies)
    saved = browser.post(url, {**data, "csrfmiddlewaretoken": str(form.context["csrf_token"])})
    assert saved.status_code == 302 and saved.wsgi_request.lab == west
    assert browser.post(url, data, HTTP_X_CSRFTOKEN=old_token).status_code == 403


@pytest.mark.parametrize("portal", [False, True])
def test_late_page_size_save_preserves_lab_switch(owner, web_role, client, monkeypatch, portal):
    from django.contrib.sessions.middleware import SessionMiddleware

    from commercial.field_collection_access import GRANT_COOKIE, LOGIN_COOKIE

    main = Lab.objects.create(name="Main")
    west = add_lab(actor=owner, lab=Lab(name="West"))
    if portal:
        user = make_user("sampler", client=Client.objects.create(name="Shared client"))
        client.post(reverse("account_login"), {"login": user.username, "password": "x"})
        url = reverse("portal:sample-list")
    else:
        client.force_login(owner)
        url = reverse("receipt:sample-list")
    assert client.get(url).wsgi_request.lab == main

    # The list has saved its preference, but Django hasn't written its session yet.
    other_tab = Browser()
    other_tab.cookies.update(client.cookies)
    finish = SessionMiddleware.process_response

    def switch_before_session_save(middleware, request, response):
        if request.path == url:
            assert switch(other_tab, west).status_code == 302
        return finish(middleware, request, response)

    with monkeypatch.context() as patch:
        patch.setattr(SessionMiddleware, "process_response", switch_before_session_save)
        late = client.get(url, {"per_page": 50})
    assert late.status_code == 200
    other_tab.cookies.update(late.cookies)
    current = other_tab.get(url)
    assert current.wsgi_request.lab == west
    assert current.context["page_obj"].paginator.per_page == 50
    if portal:
        marker = other_tab.cookies[f"{LOGIN_COOKIE}_{west.pk}"].value
        path = reverse("field:device")
        other_tab.get(path)
        assert other_tab.post(path, {"name": "West tablet"}).status_code == 302
        grant = other_tab.get(path).cookies[f"{GRANT_COOKIE}_{west.pk}"].value
        assert marker and grant.split(".")[0] == marker


def test_switch_retires_offline_plans_without_renewing_the_sign_in(owner, web_role, client):
    from commercial.field_collection_access import GRANT_COOKIE, LOGIN_COOKIE

    main = Lab.objects.create(name="Main")
    user = make_user("field-user", client=Client.objects.create(name="Shared client"))
    west = add_lab(actor=owner, lab=Lab(name="West"))
    path = reverse("field:device")
    login = client.post(reverse("account_login"), {"login": user.username, "password": "x"})
    marker = login.cookies[LOGIN_COOKIE].value

    def register(name, grant_cookie=GRANT_COOKIE):
        assert client.get(path).status_code == 200
        assert client.post(path, {"name": name}).status_code == 302
        window = client.get(path).cookies[grant_cookie].value
        return window.split(".")

    first = register("Main field device")
    assert first[0] == marker
    changed = switch(client, west)
    assert changed.cookies[GRANT_COOKIE]["max-age"] == 0
    assert changed.cookies[f"{LOGIN_COOKIE}_{west.pk}"].value != marker
    assert client.get(path).context["device"] is None
    second = register("West field device", f"{GRANT_COOKIE}_{west.pk}")
    assert second[0] == changed.cookies[f"{LOGIN_COOKIE}_{west.pk}"].value
    assert first[1] != second[1]
    assert first[2:] == second[2:]  # Verification time and deadline are unchanged.
    assert switch(client, main).status_code == 302
    restored = client.get(path).cookies[f"{GRANT_COOKIE}_{main.pk}"].value.split(".")
    assert restored == first
    # A late West response restored its grant while Main was selected.
    # Returning must wait for the registration to be checked again.
    client.cookies[f"{GRANT_COOKIE}_{west.pk}"] = ".".join(second)
    back = switch(client, west)
    assert back.cookies[f"{GRANT_COOKIE}_{west.pk}"]["max-age"] == 0
    assert client.get(path).cookies[f"{GRANT_COOKIE}_{west.pk}"].value.split(".") == second
    logout = client.post(reverse("account_logout"))
    assert logout.status_code == 302
    assert logout.cookies[f"{LOGIN_COOKIE}_{west.pk}"]["max-age"] == 0
    assert logout.cookies[f"{GRANT_COOKIE}_{west.pk}"]["max-age"] == 0
    client.post(reverse("account_login"), {"login": user.username, "password": "x"})
    client.get(path)
    assert switch(client, west).cookies[f"{LOGIN_COOKIE}_{west.pk}"].value not in (
        first[0],
        second[0],
    )


def test_revoked_field_registration_does_not_block_another_lab(owner, web_role, client):
    from commercial.field_collection_access import GRANT_COOKIE, LOGIN_COOKIE
    from commercial.field_devices import revoke_device

    main = Lab.objects.create(name="Main")
    user = make_user("field-user", client=Client.objects.create(name="Shared client"))
    west = add_lab(actor=owner, lab=Lab(name="West"))
    path = reverse("field:device")
    client.post(reverse("account_login"), {"login": user.username, "password": "x"})
    client.get(path)
    assert client.post(path, {"name": "Main tablet"}).status_code == 302
    original = client.get(path).cookies[GRANT_COOKIE].value

    assert switch(client, west).status_code == 302
    assert client.post(path, {"name": "West tablet"}).status_code == 302
    registered = client.get(path)
    west_marker = registered.cookies[f"{GRANT_COOKIE}_{west.pk}"].value.split(".")[0]
    with lab_scope(owner, west.pk):
        revoke_device(actor=owner, pk=registered.context["device"].pk, reason="West work ended")
    denied = client.get(path)
    assert denied.cookies[f"{GRANT_COOKIE}_{west.pk}"]["max-age"] == 0
    assert denied.cookies[f"{LOGIN_COOKIE}_{west.pk}"]["max-age"] == 0
    del client.cookies[f"{LOGIN_COOKIE}_{west.pk}"]  # Browsers drop expired cookies.

    # Returning to Main must recover the same prepared work and original deadline.
    assert switch(client, main).status_code == 302
    assert client.get(path).cookies[f"{GRANT_COOKIE}_{main.pk}"].value == original
    # A late preparation response from West must never match its login marker again.
    assert switch(client, west).cookies[f"{LOGIN_COOKIE}_{west.pk}"].value != west_marker
    assert client.get(path).cookies[f"{GRANT_COOKIE}_{west.pk}"]["max-age"] == 0


def test_late_revocation_response_cannot_undo_a_lab_switch(owner, web_role, client, monkeypatch):
    from commercial import field_device_views, field_devices
    from commercial.field_collection_access import GRANT_COOKIE, LOGIN_COOKIE

    main = Lab.objects.create(name="Main")
    user = make_user("field-user", client=Client.objects.create(name="Shared client"))
    west = add_lab(actor=owner, lab=Lab(name="West"))
    path = reverse("field:device")
    client.post(reverse("account_login"), {"login": user.username, "password": "x"})
    client.get(path)
    assert client.post(path, {"name": "Main tablet"}).status_code == 302
    pk = client.get(path).context["device"].pk
    assert switch(client, west).status_code == 302
    assert client.post(path, {"name": "West tablet"}).status_code == 302
    original = client.get(path).cookies[f"{GRANT_COOKIE}_{west.pk}"].value
    assert switch(client, main).status_code == 302
    main_marker = client.cookies[f"{LOGIN_COOKIE}_{main.pk}"].value
    with lab_scope(owner, main.pk):
        field_devices.revoke_device(actor=owner, pk=pk, reason="Retired")

    other_tab = Browser()
    other_tab.cookies.update(client.cookies)
    current_device = field_device_views._current_device

    def switch_during_field_check(request):
        device = current_device(request)
        assert switch(other_tab, west).status_code == 302
        return device

    monkeypatch.setattr(field_device_views, "_current_device", switch_during_field_check)
    late = client.get(path)
    assert late.context["device"].revoked_at
    monkeypatch.setattr(field_device_views, "_current_device", current_device)
    assert other_tab.get(reverse("dashboard")).wsgi_request.lab == west
    assert other_tab.get(path).cookies[f"{GRANT_COOKIE}_{west.pk}"].value == original

    # The tabs share a cookie jar. Apply the older response last, as a browser would.
    other_tab.cookies.update(late.cookies)
    assert other_tab.cookies[f"{LOGIN_COOKIE}_{west.pk}"].value == original.split(".")[0]
    assert other_tab.cookies[f"{GRANT_COOKIE}_{west.pk}"].value == original
    assert "csrftoken" not in late.cookies
    assert other_tab.get(path).wsgi_request.lab == west
    assert switch(other_tab, main).cookies[f"{LOGIN_COOKIE}_{main.pk}"].value != main_marker


def test_explicit_switch_clears_overlapping_lab_markers(owner, web_role, client):
    from commercial.field_collection_access import GRANT_COOKIE, LOGIN_COOKIE

    main = Lab.objects.create(name="Main")
    user = make_user("field-user", client=Client.objects.create(name="Shared client"))
    west = add_lab(actor=owner, lab=Lab(name="West"))
    with lab_scope(owner, main.pk):
        east = add_lab(actor=owner, lab=Lab(name="East"))
    path = reverse("field:device")
    client.post(reverse("account_login"), {"login": user.username, "password": "x"})
    client.get(path)
    assert client.post(path, {"name": "Main tablet"}).status_code == 302
    original = client.get(path).cookies[GRANT_COOKIE].value
    assert switch(client, west).status_code == 302
    # Another switch from the original tab left its marker alongside West's.
    client.cookies[f"{LOGIN_COOKIE}_{east.pk}"] = uuid4().hex
    back = switch(client, main)
    for lab in (west, east):
        assert back.cookies[f"{LOGIN_COOKIE}_{lab.pk}"]["max-age"] == 0
    assert client.get(path).cookies[f"{GRANT_COOKIE}_{main.pk}"].value == original


def test_lab_switch_cannot_replace_a_missing_field_cookie_without_revocation(
    owner, web_role, client
):
    from commercial.field_collection_access import LOGIN_COOKIE

    Lab.objects.create(name="Main")
    user = make_user("field-user", client=Client.objects.create(name="Shared client"))
    west = add_lab(actor=owner, lab=Lab(name="West"))
    client.post(reverse("account_login"), {"login": user.username, "password": "x"})
    client.get(reverse("field:device"))
    del client.cookies[LOGIN_COOKIE]
    changed = switch(client, west)
    assert changed.status_code == 302
    assert not any(key.startswith(LOGIN_COOKIE) for key in changed.cookies)


def test_preflight_and_backup_logins_are_separate(owner, web_role, client):
    Lab.objects.create(name="Main")
    call_command("check_lab_access")
    add_lab(actor=owner, lab=Lab(name="West"))
    assert client.get(reverse("ready")).status_code == 200
    for command in ("verify_backup_records", "verify_stored_files"):
        with pytest.raises(CommandError, match="database owner"):
            call_command(command)
    with connection.cursor() as cursor:
        cursor.execute("RESET ROLE")
        cursor.execute(f"GRANT CREATE ON SCHEMA public TO {web_role}")
        cursor.execute(f"SET LOCAL ROLE {web_role}")
    with pytest.raises(CommandError, match="CREATE on the application schema"):
        call_command("check_lab_access")


def test_owner_can_repair_assignments_without_operational_access(owner, web_role, client):
    Lab.objects.create(name="Main")
    add_lab(actor=owner, lab=Lab(name="West"))
    owner.labs.clear()
    client.force_login(owner)
    blocked = client.get(reverse("dashboard"))
    assert blocked.status_code == 403
    assert b"Manage assignments" in blocked.content
    assert reverse("account_logout").encode() in blocked.content
    assert client.get(reverse("admin:accounts_user_changelist")).status_code == 200
    assert client.get(reverse("admin:core_lab_changelist")).status_code == 403
    assert client.get(reverse("receipt:client-list")).status_code == 403
    assert client.get(reverse("lab-profile")).status_code == 403
    assert client.get(reverse("account_logout")).status_code == 200


def test_nested_scope_restores_selection_on_database_error(world, owner, web_role):
    west = add_lab(actor=owner, lab=Lab(name="West"))
    with lab_scope(owner, 1):
        with pytest.raises(IntegrityError), lab_scope(owner, west.pk):
            assert not Project.objects.exists()
            with connection.cursor() as cursor:
                cursor.execute("INSERT INTO receipt_project (workspace_id) VALUES (%s)", [west.pk])
        assert current_lab_id() == 1
        assert Project.objects.filter(pk=world["project_a"].pk).exists()


def test_demo_seeds_refuse_a_second_laboratory(db, monkeypatch):
    from analytical.seed import seed_analytical_config

    Lab.objects.create(name="Example Environmental Lab")
    Lab.objects.create(pk=2, name="West")
    monkeypatch.setenv("DEMO_PASSWORD", "synthetic-test-only")
    for command in (
        "seed_demo",
        "seed_synthetic_dataset",
        "seed_commercial_demo",
        "seed_laboratory_demo",
        "seed_reporting_demo",
    ):
        with pytest.raises(CommandError, match="Refusing to seed"):
            call_command(command)
    with pytest.raises(ValidationError, match="Refusing to seed"):
        seed_analytical_config()


def test_deferred_equipment_correction_cannot_reference_another_lab(owner, web_role):
    from django.utils import timezone

    from laboratory.models import Equipment, EquipmentEvent

    Lab.objects.create(name="Main")
    west = add_lab(actor=owner, lab=Lab(name="West"))
    values = {
        "kind": "calibration",
        "performed_on": timezone.localdate(),
        "performed_by": owner,
        "recorded_by": owner,
        "outcome": "acceptable",
    }
    asset = {"asset_id": "BAL-1", "name": "Balance", "location": "Bench", "created_by": owner}
    with lab_scope(owner, 1):
        parent = EquipmentEvent.objects.create(
            equipment=Equipment.objects.create(**asset), **values
        )
    with lab_scope(owner, west.pk), transaction.atomic():
        EquipmentEvent.objects.create(
            equipment=Equipment.objects.create(**asset),
            corrects_id=parent.pk,
            correction_reason="Synthetic correction",
            **values,
        )
        # Force PostgreSQL's commit-time check inside the test transaction.
        with pytest.raises(IntegrityError, match="scope_corrects_id"), transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET CONSTRAINTS scope_corrects_id IMMEDIATE")
        transaction.set_rollback(True)


def test_rollback_cannot_combine_laboratory_histories(db):
    Lab.objects.create(name="Main")
    Lab.objects.create(pk=2, name="West")
    # The test keeps setup and rollback in one transaction. Finish the inserts' deferred
    # checks before reversing later Lab columns so PostgreSQL reaches the isolation guard.
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    with pytest.raises(RuntimeError, match="Cannot combine separate laboratory histories"):
        MigrationExecutor(connection).migrate([("core", "0008_lab_workspaces")])
    assert Lab.objects.count() == 2
    with connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM pg_policies WHERE policyname = 'active_lab'")
        assert cursor.fetchone()[0] == len(scoped_tables())


def test_rollback_reports_an_active_sample_writer_before_removing_policies(db):
    writer = connection.copy()
    try:
        writer.set_autocommit(False)
        with writer.cursor() as cursor:
            cursor.execute("LOCK TABLE receipt_sample IN ROW EXCLUSIVE MODE")
        with pytest.raises(RuntimeError, match="Stop the application, then reverse again"):
            MigrationExecutor(connection).migrate([("core", "0008_lab_workspaces")])
    finally:
        writer.close()
    with connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM pg_policies WHERE policyname = 'active_lab'")
        assert cursor.fetchone()[0] == len(scoped_tables())


def test_every_operational_table_has_a_policy(db):
    # Any new model must be classified explicitly, including implicit many-to-many rows.
    domains = {"analytical", "catalog", "commercial", "core", "laboratory", "receipt", "reporting"}
    shared = {
        "core_lab",
        "core_announcement",
        "core_userpreference",
        "receipt_client",
        "receipt_clientcontact",
    }
    operational = {
        model._meta.db_table
        for model in apps.get_models(include_auto_created=True)
        if model._meta.app_label in domains
    } - shared
    assert set(scoped_tables()) == operational
    with connection.cursor() as cursor:
        cursor.execute("SELECT tablename FROM pg_policies WHERE policyname = 'active_lab'")
        tables = {name for (name,) in cursor.fetchall()}
    assert tables == set(scoped_tables())


def test_equipment_settings_and_kit_bottles_belong_to_one_lab(world, owner, web_role):
    from catalog.models import BottleType
    from laboratory.equipment import set_use_checks
    from laboratory.models import EquipmentSetting
    from receipt.kit_models import KitTemplate, KitTemplateLine

    west = add_lab(actor=owner, lab=Lab(name="West"))
    bottle = dict(
        code="WATER",
        name="Water",
        nominal_volume="500",
        volume_unit="mL",
        container_type="Glass",
        preservative="None",
    )
    with lab_scope(owner, 1):
        set_use_checks(actor=owner, use_checks=True, expected_revision=1, reason="Synthetic test")
        assert EquipmentSetting.current_locked().use_checks
        original = BottleType.objects.create(**bottle)
        definition = TestDefinition.objects.first()
    with lab_scope(owner, west.pk):
        assert not EquipmentSetting.current_locked().use_checks
        assert EquipmentSetting.current().pk == west.pk
        local = BottleType.objects.create(**bottle)
        assert local != original
        project = create_project(actor=owner, client=world["client_a"], name="West creek")
        template = KitTemplate.objects.create(project=project, name="West")
        line = KitTemplateLine.objects.create(
            template=template, position=1, bottle_type=local, quantity=1
        )
        # The implicit through table must refuse an east-lab test even with a known PK.
        with pytest.raises(IntegrityError), transaction.atomic():
            line.tests.add(definition)
        assert not line.tests.exists()
    with lab_scope(owner, 1):
        assert EquipmentSetting.current().use_checks
        assert list(BottleType.objects.all()) == [original]


def test_invitation_activation_is_shared_and_attributed_to_its_origin(
    owner, web_role, client, settings
):
    from accounts import invitations

    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.PUBLIC_BASE_URL = "https://portal.example.invalid"
    Lab.objects.create(name="Main")
    west = add_lab(actor=owner, lab=Lab(name="West"))
    shared = Client.objects.create(name="Example")
    with lab_scope(owner, west.pk):
        _email, token = invitations.invite(
            actor=owner,
            client=shared,
            first_name="Synthetic",
            last_name="Sampler",
            email="synthetic@example.invalid",
        )
    url = reverse("portal_invitation_accept")
    assert client.post(url, {"invitation_token": token}).status_code == 204
    form = client.get(url).context["form"]
    password = "Synthetic-example-sampler-79!"
    response = client.post(
        url,
        {
            "invitation_id": form.initial["invitation_id"],
            "new_password1": password,
            "new_password2": password,
        },
    )
    assert response.status_code == 302
    with lab_scope(owner, 1):
        activation = AuditEvent.objects.get(action="portal_account.activated")
        assert activation.workspace_id == west.pk
        assert activation.actor.client_id == shared.pk
        assert not activation.actor.labs.exists()


def test_notice_creation_and_retry_reopen_only_the_originating_lab_after_commit(
    owner, web_role, settings, django_capture_on_commit_callbacks, mailoutbox
):
    from core import notices
    from core.concurrency import record_token
    from core.models import ClientNotice

    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.PUBLIC_BASE_URL = "https://portal.example.invalid"
    settings.CLIENT_NOTICE_INLINE_SECONDS = 10
    Lab.objects.create(name="Main")
    west = add_lab(actor=owner, lab=Lab(name="West", notify_samples_received=True))
    shared = Client.objects.create(name="Example")
    portal = make_user("shared", client=shared)
    with pytest.raises(CommandError, match="database owner"):
        call_command("send_client_notices")
    with django_capture_on_commit_callbacks(execute=True):
        with lab_scope(owner, west.pk):
            project = create_project(actor=owner, client=shared, name="West bank")
            sample = make_sample(project, "VR-WEST", [], owner)
            notices.raise_samples_received(order=sample.order, received_at=sample.received_at)
            assert ClientNotice.objects.get().status == ClientNotice.Status.PENDING
        assert not ClientNotice.objects.exists()
    assert len(mailoutbox) == 1 and mailoutbox[0].to == [portal.email]
    assert "West" in mailoutbox[0].subject
    assert reverse("portal:sample-list", query={"laboratory": west.pk}) in mailoutbox[0].body
    assert reverse("account_notices", query={"laboratory": west.pk}) in mailoutbox[0].body
    with lab_scope(owner, 1):
        assert not ClientNotice.objects.exists()
    with django_capture_on_commit_callbacks(execute=True):
        with lab_scope(owner, west.pk):
            notice = ClientNotice.objects.get(status=ClientNotice.Status.SENT)
            notice.status = ClientNotice.Status.FAILED
            notice.save(update_fields=["status"])
            notices.resend(actor=owner, notice_id=notice.pk, expected_state=record_token(notice))
            assert len(mailoutbox) == 1
    assert len(mailoutbox) == 2
    with lab_scope(owner, west.pk):
        assert ClientNotice.objects.get().status == ClientNotice.Status.SENT
        assert AuditEvent.objects.get(action="client_notice.resent").actor == owner


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("work", ["kit", "failure review"])
def test_lab_records_seal_under_the_web_role_at_commit(owner, web_role, nested, work):
    from django.utils import timezone

    from catalog.models import BottleType
    from laboratory.equipment import record_equipment_event
    from laboratory.models import Equipment, FailureReview
    from receipt.kit_models import Kit, KitTemplate, KitTemplateLine
    from receipt.kits import pack_kit

    Lab.objects.create(name="Main")
    west = add_lab(actor=owner, lab=Lab(name="West"))
    # Use a real COMMIT. A rolled-back test never runs PostgreSQL's deferred
    # seals, and a table owner can read the rows even without a selected lab.
    with transaction.atomic() if nested else nullcontext():
        with lab_scope(owner, west.pk):
            if work == "kit":
                project = create_project(
                    actor=owner, client=Client.objects.create(name="Water district"), name="Creek"
                )
                template = KitTemplate.objects.create(project=project, name="West")
                bottle = BottleType.objects.create(
                    code="WATER",
                    name="Water",
                    nominal_volume="500",
                    volume_unit="mL",
                    container_type="Glass",
                    preservative="None",
                )
                KitTemplateLine.objects.create(
                    template=template, position=1, bottle_type=bottle, quantity=1
                )
                pack_kit(actor=owner, template=template)
                model = Kit
            else:
                asset = Equipment.objects.create(
                    asset_id="BAL-1", name="Balance", location="Bench", created_by=owner
                )
                record_equipment_event(
                    actor=owner,
                    equipment_id=asset.pk,
                    kind="calibration",
                    performed_on=timezone.localdate(),
                    performed_by=owner,
                    outcome="not_acceptable",
                )
                model = FailureReview
            if nested:
                # Finish the first site's pending checks before querying a second site.
                with lab_scope(owner, 1):
                    assert not model.objects.exists()
    assert not model.objects.exists()
    with lab_scope(owner, 1):
        assert not model.objects.exists()
        with lab_scope(owner, west.pk):
            assert model.objects.get().sealed
        assert not model.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_assignment_removal_waits_for_release_without_blocking_its_account_check(
    world, people, owner, web_role, client, monkeypatch
):
    import threading

    from reporting import services

    from .test_release_serialization import assert_waiting, worker

    add_lab(actor=owner, lab=Lab(name="West"))
    approver = people["approver"]
    client.force_login(owner)
    url = reverse("admin:accounts_user_change", args=[approver.pk])
    form = client.get(url).context["adminform"].form
    data = {
        "username": approver.username,
        "email": approver.email,
        "is_active": "on",
        "expected_labs": form["expected_labs"].value(),
        "labs": [],
        "groups": list(approver.groups.values_list("pk", flat=True)),
        "user_permissions": list(approver.user_permissions.values_list("pk", flat=True)),
        "date_joined_0": "2026-01-01",
        "date_joined_1": "12:00:00",
        "_save": "Save",
    }
    started = {"event": threading.Event()}
    responses = []
    request = None

    def revoke():
        with connection.cursor() as cursor:
            cursor.execute(f"SET ROLE {web_role}")
        return client.post(url, data).status_code

    render = services.render_pdf

    def during_render(*args, **kwargs):
        nonlocal request
        request = worker(revoke, responses, started)
        assert started["event"].wait(10)
        assert_waiting(started["pid"])
        return render(*args, **kwargs)

    monkeypatch.setattr(services, "render_pdf", during_render)
    report = world["report_a"]
    try:
        with lab_scope(approver, 1):
            version = release_report(
                actor=approver,
                report_id=report.pk,
                expected_fingerprint=assemble(report, actor=approver).fingerprint,
            )
            assert version.released_by == approver
    finally:
        if request:
            request.join(timeout=15)
    assert responses == [302]
    with pytest.raises(PermissionDenied), lab_scope(approver, 1):
        pytest.fail("A revoked assignment cannot open a new request.")
