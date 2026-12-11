"""Client email notices in the browser: the admin turns one on, a failed send is retried by a
project manager, and a client user switches the notice off for themselves."""

import re
from smtplib import SMTPException

import pytest
from helpers import receive_water, sign_in, sign_out
from playwright.sync_api import Page, expect

from core.models import AuditEvent, ClientNotice, UserPreference

pytestmark = pytest.mark.django_db(transaction=True)


def test_notice_settings_failed_send_and_client_opt_out(page: Page, demo, settings):
    from django.core import mail

    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.PUBLIC_BASE_URL = "https://lims.example.invalid"
    mail.outbox.clear()

    # The admin role turns on one notice.
    sign_in(page, "demo_admin", demo.password)
    page.goto("/lab/client-notices/")
    expect(page.get_by_text("The laboratory has not turned any notice on")).to_be_visible()
    list_url = page.url
    dialog = page.locator("#vr-form-dialog")
    page.get_by_role("link", name="Settings", exact=True).click()
    expect(dialog).to_be_visible()
    expect(page.locator("#vr-form-title")).to_have_text("Client notice settings")
    dialog.get_by_role("link", name="Cancel", exact=True).click()
    expect(dialog).to_be_hidden()
    assert page.url == list_url
    page.get_by_role("link", name="Settings", exact=True).click()
    dialog.get_by_label(re.compile(r"^Samples received")).check()
    dialog.get_by_role("button", name="Save settings").click()
    expect(dialog).to_be_hidden()
    expect(page.get_by_text("Client notice settings saved.")).to_be_visible()
    expect(page.get_by_text("Samples received (on)")).to_be_visible()
    expect(page.get_by_role("heading", name="Settings history")).to_be_visible()
    assert page.url == list_url
    sign_out(page)

    # A receipt while the mail server is down still succeeds; the notice shows as failed.
    def refuse(self, messages):
        raise SMTPException("Connection refused by mail.example.invalid")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("django.core.mail.backends.locmem.EmailBackend.send_messages", refuse)
        (sample,) = receive_water("E2E-NOTICE-1")
    assert sample.pk and mail.outbox == []
    notice = ClientNotice.objects.get(recipient__username="demo_client")
    assert notice.status == ClientNotice.Status.FAILED

    sign_in(page, "demo_project_manager", demo.password)
    page.goto("/lab/client-notices/")
    row = page.get_by_role("row", name=re.compile("E2E-NOTICE-1"))
    expect(row.get_by_text("Failed")).to_be_visible()
    expect(row.get_by_text("Connection refused by mail.example.invalid")).to_be_visible()
    row.get_by_role("button", name="Send again").click()
    expect(page.get_by_text("Sent the notice to client@example.invalid")).to_be_visible()
    expect(
        page.get_by_role("row", name=re.compile("E2E-NOTICE-1")).get_by_text("Sent")
    ).to_be_visible()
    assert len(mail.outbox) == 1
    assert (
        "E2E-NOTICE-1" in mail.outbox[0].body
        and "https://lims.example.invalid" in mail.outbox[0].body
    )
    assert AuditEvent.objects.filter(action="client_notice.resent").count() == 1
    sign_out(page)

    # The client switches the notice off for themselves; the next receipt raises none for them.
    sign_in(page, "demo_client", demo.password)
    page.get_by_role("button", name=re.compile("demo_client|Demo|Client")).click()
    page.get_by_role("link", name="Email notices").click()
    expect(page.get_by_role("heading", level=1, name="Email notices")).to_be_visible()
    expect(page.get_by_text("You receive this").first).to_be_visible()
    state_url = page.url
    dialog = page.locator("#vr-form-dialog")
    page.get_by_role("link", name="Change choices", exact=True).click()
    expect(dialog).to_be_visible()
    box = dialog.get_by_label(re.compile(r"^Samples received"))
    expect(box).to_be_checked()
    box.uncheck()
    dialog.get_by_role("button", name="Save choices").click()
    expect(dialog).to_be_hidden()
    expect(page.get_by_text("Your email notice choices are saved.")).to_be_visible()
    expect(page.get_by_text("Switched off by you")).to_have_count(1)
    assert page.url == state_url
    assert UserPreference.objects.filter(user__username="demo_client", key="notices.off").exists()
    receive_water("E2E-NOTICE-2")
    assert not ClientNotice.objects.filter(order__coc_reference="E2E-NOTICE-2").exists()
    assert page.console_errors == []
