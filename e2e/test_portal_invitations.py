"""Invite, activate, sign in and deactivate with the real portal pages."""

import re

import pytest
from django.core import mail
from django.urls import reverse
from helpers import field, make_user, sign_in
from playwright.sync_api import expect

from receipt.models import Client, Project

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("color_scheme, viewport", [("light", (1366, 860)), ("dark", (390, 844))])
def test_admin_invites_and_recipient_activates(page, live_server, settings, color_scheme, viewport):
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.PUBLIC_BASE_URL = live_server.url
    page.emulate_media(color_scheme=color_scheme)
    width, height = viewport
    page.set_viewport_size({"width": width, "height": height})
    lab_client = Client.objects.create(name="Example Metals Works")
    Project.objects.create(client=lab_client, name="Synthetic outfall")
    Project.objects.create(
        client=Client.objects.create(name="Example Other Works"), name="Synthetic private project"
    )
    password = "Synthetic-browser-account-92!"
    make_user("portal_admin", password, "admin")
    make_user("existing_portal", password, client=lab_client)
    sign_in(page, "portal_admin", password)
    detail = reverse("receipt:client-detail", args=[lab_client.pk])
    page.goto(detail)
    panel = page.get_by_role("region", name=re.compile("^Portal accounts"))
    expect(panel.get_by_role("row", name=re.compile("existing_portal"))).to_contain_text("Active")
    projects = page.get_by_role("region", name=re.compile("^Projects"))
    project = projects.get_by_role("row", name=re.compile("Synthetic outfall"))
    expect(project.get_by_role("cell")).to_have_count(6)
    panel.get_by_role("link", name="Invite to portal").click()
    dialog = page.get_by_role("dialog", name="Invite to portal")
    dialog.get_by_role("button", name="Help", exact=True).click()
    expect(
        page.get_by_text("Create an invitation for the selected client.", exact=False)
    ).to_be_visible()
    page.keyboard.press("Escape")
    dialog.get_by_label("First name").fill("Synthetic")
    dialog.get_by_label("Last name").fill("Invitee")
    dialog.get_by_label("Email").fill("invitee@example.invalid")
    dialog.get_by_role("button", name="Send invitation").click()
    row = panel.get_by_role("row", name=re.compile("Synthetic Invitee"))
    expect(row).to_contain_text("Invited")
    expect(row).to_contain_text("E2E portal_admin")
    row.get_by_role("button", name="Send new link").click()
    expect(page.get_by_text("Invitation link emailed.", exact=True)).to_be_visible()

    recipient = page.context.browser.new_context(
        color_scheme=color_scheme, viewport={"width": width, "height": height}
    )
    try:
        other = recipient.new_page()
        first_link, latest_link = [
            next(line for line in message.body.splitlines() if line.startswith(live_server.url))
            for message in mail.outbox
            if message.to == ["invitee@example.invalid"]
        ]
        other.goto(first_link)
        refusal = other.get_by_text("This invitation link can’t be used.", exact=False)
        expect(refusal).to_be_visible()
        other.goto(latest_link)
        expect(other.get_by_role("button", name="Activate account")).to_be_visible()
        assert "#" not in other.url

        def abort_exchange(route):
            if route.request.method == "POST":
                route.abort()
            else:
                route.continue_()

        other.route("**/portal/accept-invitation/", abort_exchange)
        other.goto(first_link)
        expect(refusal).to_be_visible()
        expect(other.get_by_role("button", name="Activate account")).to_have_count(0)
        other.unroute("**/portal/accept-invitation/", abort_exchange)
        other.goto(latest_link)
        expect(other.get_by_role("button", name="Activate account")).to_be_visible()

        other.get_by_role("button", name="Help", exact=True).click()
        expect(
            other.get_by_text("Follow the link from the laboratory", exact=False)
        ).to_be_visible()
        other.keyboard.press("Escape")
        field(other, "New password").fill(password)
        field(other, "New password confirmation").fill(password)
        other.get_by_role("button", name="Activate account").click()
        expect(other.get_by_text("Your portal account is active.", exact=False)).to_be_visible()
        sign_in(other, "invitee@example.invalid", password, visit=False)
        other.goto(live_server.url + reverse("portal:project-list"))
        expect(other.get_by_text("Synthetic outfall", exact=True)).to_be_visible()
        expect(other.get_by_text("Synthetic private project", exact=True)).to_have_count(0)
        other.goto(latest_link)
        expect(refusal).to_be_visible()
        page.reload()
        expect(row).to_contain_text("Active")
        row.get_by_role("button", name="Deactivate").click()
        expect(row).to_contain_text("Inactive")
        other.goto(live_server.url + reverse("portal:project-list"))
        expect(other.get_by_role("heading", name="Sign in", exact=True)).to_be_visible()
    finally:
        recipient.close()
