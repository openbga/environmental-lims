"""A choice list must never offer another laboratory's records under the old heading."""

import pytest
from django.db import connection
from django.urls import reverse
from helpers import field, pick, sign_in
from playwright.sync_api import expect

from core.lab_access import add_lab
from core.lookups import LOOKUPS
from core.models import Lab
from core.workspaces import lab_scope
from receipt.models import Client
from receipt.services import create_project
from reporting.tests.test_multi_lab import owner as owner
from reporting.tests.test_multi_lab import web_role as web_role


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("scenario", ["initial", "pagination", "expansion"])
def test_project_lookup_after_another_tab_switches_laboratories(
    page, owner, web_role, monkeypatch, scenario
):
    Lab.objects.create(name="Main laboratory")
    west = Lab(name="West laboratory")
    if scenario != "expansion":
        add_lab(actor=owner, lab=west)
    client = Client.objects.create(name="Example Utilities")
    if scenario == "pagination":
        with lab_scope(owner, 1):
            for i in range(LOOKUPS["active-projects"].page_size + 1):
                create_project(actor=owner, client=client, name=f"Main Creek {i:02}")
    monkeypatch.setitem(connection.settings_dict["OPTIONS"], "assume_role", web_role)
    sign_in(page, owner.username, "x")
    url = reverse("receipt:order-create")
    page.goto(url)
    reference = field(page, "Chain of custody reference")
    reference.fill("E2E-MAIN")

    project = field(page, "Project")
    if scenario == "pagination":
        project.click()
        expect(page.get_by_role("option", name="Example Utilities / Main Creek 00")).to_be_visible()

    if scenario == "expansion":
        add_lab(actor=owner, lab=west)
    with lab_scope(owner, west.pk):
        create_project(actor=owner, client=client, name="West Creek")
    other = page.context.new_page()
    other.goto(reverse("dashboard"))
    other.get_by_role("button", name="Switch laboratory, current laboratory Main").click()
    other.get_by_role("button", name=west.name, exact=True).click()
    expect(
        other.get_by_role("button", name="Switch laboratory, current laboratory West")
    ).to_be_visible()

    with page.expect_response("**/active-projects/**") as response:
        if scenario == "pagination":
            page.locator(".ts-dropdown-content:visible").evaluate(
                "el => el.scrollTop = el.scrollHeight"
            )
        else:
            project.click()
    assert response.value.status == 403
    expect(page.get_by_role("alert").filter(has_text="The laboratory changed.")).to_be_visible()
    expect(page.locator(".ts-wrapper.loading")).to_have_count(0)
    expect(project).to_have_attribute("aria-expanded", "false")
    expect(page.get_by_role("option", name="Example Utilities / West Creek")).to_have_count(0)
    expect(reference).to_have_value("E2E-MAIN")

    other.goto(url)
    pick(field(other, "Project"), label="Example Utilities / West Creek")
