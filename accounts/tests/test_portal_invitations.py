import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth import SESSION_KEY
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import close_old_connections, connections
from django.test import Client as Browser
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from accounts import invitations
from accounts.models import PortalInvitation, User
from commercial.field_devices import current_device, register_device
from core.models import AuditEvent
from core.notices import recipients
from receipt.models import Client, Project

pytestmark = pytest.mark.django_db

PERSON = {"first_name": "Synthetic", "last_name": "Sampler", "email": "new@example.invalid"}
PASSWORD = "Synthetic-sampler-password-61!"


@pytest.fixture(autouse=True)
def invitation_mail(settings):
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.PUBLIC_BASE_URL = "https://portal.example.invalid"
    settings.ACCOUNT_LOGIN_BY_CODE_ENABLED = True
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def lab_client(db):
    return Client.objects.create(name="Synthetic Metals Works")


@pytest.fixture
def admin_browser(client, make_user):
    admin = make_user("invite_admin", "admin")
    client.force_login(admin)
    return client, admin


def staff_url(name, lab_client, account=None):
    args = [lab_client.pk, account.pk] if account else [lab_client.pk]
    return reverse(f"receipt:{name}", args=args)


def invite(browser, lab_client, data=PERSON):
    response = browser.post(staff_url("portal-invite", lab_client), data)
    assert response.url == staff_url("client-detail", lab_client)
    account = User.objects.get(email=data["email"].lower())
    return account, mailed_token()


def mailed_token():
    url = next(line for line in mail.outbox[-1].body.splitlines() if line.startswith("https://"))
    return url.split("#invite=")[1]


def open_link(browser, token):
    url = reverse("portal_invitation_accept")
    response = browser.post(url, {"invitation_token": token})
    assert response.status_code == 204
    return browser.get(url)


def activate(browser, page):
    return browser.post(
        reverse("portal_invitation_accept"),
        {
            "invitation_id": page.context["form"].initial["invitation_id"],
            "new_password1": PASSWORD,
            "new_password2": PASSWORD,
        },
    )


def test_inactive_until_link_used_and_deactivation_ends_access(admin_browser, lab_client):
    staff, admin = admin_browser
    account, token = invite(staff, lab_client)
    detail = staff.get(staff_url("client-detail", lab_client))
    assert b"Invited" in detail.content
    assert admin.username.encode() in detail.content
    assert not account.is_active and not account.has_usable_password()
    assert not recipients(lab_client.pk, "receipt").filter(pk=account.pk).exists()
    assert not EmailAddress.objects.filter(user=account).exists()
    assert mail.outbox[-1].to == [account.email]

    browser = Browser()
    login_url = reverse("account_login")
    browser.post(login_url, {"login": account.email, "password": PASSWORD})
    assert SESSION_KEY not in browser.session
    for route in ("account_reset_password", "account_request_login_code"):
        browser.post(reverse(route), {"email": account.email})
        invited_mail = mail.outbox[-1]
        other = Browser()
        other.post(reverse(route), {"email": "unknown@example.invalid"})
        assert invited_mail.body == mail.outbox[-1].body
        assert "link in your invitation" in invited_mail.body
        assert SESSION_KEY not in browser.session

    page = open_link(browser, token)
    assert "no-store" in page["Cache-Control"]
    assert page["Referrer-Policy"] == "same-origin"
    assert token.encode() not in page.content
    response = activate(browser, page)
    assert response.url == login_url
    assert SESSION_KEY not in browser.session
    account.refresh_from_db()
    assert account.is_active and account.check_password(PASSWORD)
    assert EmailAddress.objects.get(user=account).verified
    assert recipients(lab_client.pk, "receipt").filter(pk=account.pk).exists()
    assert page.context["form"].initial["invitation_id"] == PortalInvitation.objects.get().pk

    own = Project.objects.create(client=lab_client, name="Synthetic own project")
    other = Project.objects.create(
        client=Client.objects.create(name="Synthetic other client"), name="Synthetic other project"
    )
    signed_in = browser.post(login_url, {"login": account.email, "password": PASSWORD})
    assert browser.session.get(SESSION_KEY) == str(account.pk), signed_in.headers.get("Location")
    portal_response = browser.get(reverse("portal:project-list"))
    assert own.name.encode() in portal_response.content
    assert other.name.encode() not in portal_response.content

    device = register_device(actor=account, browser_id=uuid4(), name="Synthetic field browser")
    assert current_device(account, device.browser_id)
    staff.post(staff_url("portal-account-deactivate", lab_client, account))
    assert browser.get(reverse("portal:project-list")).status_code == 302
    assert current_device(account, device.browser_id) is None
    account.refresh_from_db()
    assert not account.is_active
    assert not recipients(lab_client.pk, "receipt").filter(pk=account.pk).exists()

    history = AuditEvent.objects.filter(object_type="receipt.client", object_id=str(lab_client.pk))
    assert set(history.values_list("action", "actor_id")) == {
        ("portal_account.invited", admin.pk),
        ("portal_account.activated", account.pk),
        ("portal_account.deactivated", admin.pk),
    }
    assert token not in json.dumps(list(history.values()), default=str)
    assert PASSWORD not in json.dumps(list(history.values()), default=str)


def test_resend_revokes_proof_and_expired_used_cancelled_and_unknown_links_match(
    admin_browser, lab_client, monkeypatch
):
    staff, admin = admin_browser
    account, first = invite(staff, lab_client)
    waiting = Browser()
    stale_form = open_link(waiting, first)
    staff.post(staff_url("portal-invite-resend", lab_client, account))
    newest = mailed_token()
    cancelled = activate(waiting, stale_form)
    assert invitations.REFUSAL.encode() in cancelled.content

    fresh = Browser()
    assert activate(fresh, open_link(fresh, newest)).status_code == 302
    for token in (first, newest, "x" * 43):
        refused = open_link(Browser(), token)
        assert refused.context["form"] is None
        assert refused.context["refusal"] == invitations.REFUSAL
        assert account.email.encode() not in refused.content
    assert AuditEvent.objects.get(action="portal_account.link_renewed").actor == admin

    unopened, unused = invite(staff, lab_client, {**PERSON, "email": "expired@example.invalid"})
    created = PortalInvitation.objects.get(account=unopened).created_at
    monkeypatch.setattr(invitations.timezone, "now", lambda: created + timedelta(days=7))
    assert open_link(Browser(), unused).context["form"] is None
    for route in ("account_reset_password", "account_request_login_code"):
        browser = Browser()
        browser.post(reverse(route), {"email": unopened.email})
        assert "link in your invitation" in mail.outbox[-1].body
        assert SESSION_KEY not in browser.session
    staff.post(staff_url("portal-account-deactivate", lab_client, unopened))
    assert PortalInvitation.objects.get(account=unopened).cancelled_at
    assert open_link(Browser(), unused).context["form"] is None


def test_resend_limit_and_new_window(admin_browser, lab_client, monkeypatch):
    staff, _ = admin_browser
    account, _ = invite(staff, lab_client)
    now = timezone.now()
    monkeypatch.setattr(invitations.timezone, "now", lambda: now)
    url = staff_url("portal-invite-resend", lab_client, account)
    for _ in range(5):
        staff.post(url)
    refusal = staff.post(url, follow=True)
    assert b"Send another link after" in refusal.content
    assert len(mail.outbox) == 6
    assert PortalInvitation.objects.filter(account=account, cancelled_at__isnull=True).count() == 1
    monkeypatch.setattr(invitations.timezone, "now", lambda: now + timedelta(hours=24))
    staff.post(url)
    assert len(mail.outbox) == 7


@pytest.mark.parametrize("existing_kind", ["staff", "active-client", "inactive-client", "alias"])
def test_existing_address_is_refused_without_edit(
    admin_browser, lab_client, make_user, existing_kind
):
    staff, _ = admin_browser
    account = make_user(
        "duplicate",
        client=lab_client if "client" in existing_kind else None,
        is_active=existing_kind != "inactive-client",
    )
    email = account.email
    if existing_kind == "alias":
        email = "alias@example.invalid"
        EmailAddress.objects.create(user=account, email=email, verified=True)
    before = User.objects.values().get(pk=account.pk)
    response = staff.post(
        staff_url("portal-invite", lab_client), {**PERSON, "email": email.upper()}
    )
    assert response.context["form"].errors["email"] == [invitations.DUPLICATE_EMAIL]
    assert response.context["form"]["first_name"].value() == PERSON["first_name"]
    assert User.objects.values().get(pk=account.pk) == before
    assert not PortalInvitation.objects.exists()


def test_only_admin_manages_accounts_and_actions_check_client(
    admin_browser, lab_client, make_user, settings
):
    staff, _ = admin_browser
    account, _ = invite(staff, lab_client)
    for user in (
        make_user("manager", "project_manager"),
        make_user("analyst", "analyst"),
        make_user("portal_user", client=lab_client),
    ):
        browser = Browser()
        browser.force_login(user)
        detail = browser.get(staff_url("client-detail", lab_client))
        assert f'href="{staff_url("portal-invite", lab_client)}"'.encode() not in detail.content
        for no_action in ("portal-invite-resend", "portal-account-deactivate"):
            target = staff_url(no_action, lab_client, account)
            assert f'action="{target}"'.encode() not in detail.content
        for action in ("portal-invite", "portal-invite-resend", "portal-account-deactivate"):
            target = None if action == "portal-invite" else account
            assert browser.post(staff_url(action, lab_client, target), PERSON).status_code == 403

    other_client = Client.objects.create(name="Synthetic foreign client")
    for action in ("portal-invite-resend", "portal-account-deactivate"):
        assert staff.post(staff_url(action, other_client, account)).status_code == 404

    settings.EMAIL_BACKEND = "django.core.mail.backends.dummy.EmailBackend"
    detail = staff.get(staff_url("client-detail", lab_client))
    assert b"Email not configured" in detail.content
    resend_url = staff_url("portal-invite-resend", lab_client, account)
    assert f'action="{resend_url}"'.encode() not in detail.content
    staff.post(
        staff_url("portal-invite", lab_client), {**PERSON, "email": "blocked@example.invalid"}
    )
    assert not User.objects.filter(email="blocked@example.invalid").exists()
    assert len(mail.outbox) == 1


def test_password_form_cannot_activate_the_invitation_from_another_tab(admin_browser, lab_client):
    staff, _ = admin_browser
    first, token = invite(staff, lab_client)
    second, new_token = invite(staff, lab_client, {**PERSON, "email": "second@example.invalid"})
    browser = Browser()
    old_form = open_link(browser, token)
    open_link(browser, new_token)
    assert activate(browser, old_form).context["form"] is None
    assert not User.objects.filter(pk__in=(first.pk, second.pk), is_active=True).exists()


def test_refused_link_does_not_start_an_anonymous_session():
    browser = Browser()
    assert open_link(browser, "x" * 43).context["form"] is None
    assert "sessionid" not in browser.cookies


def test_failed_mail_leaves_the_account_invited_and_retryable(
    admin_browser, lab_client, monkeypatch
):
    staff, _ = admin_browser

    def refuse_connection(*args, **kwargs):
        raise ConnectionRefusedError

    monkeypatch.setattr("smtplib.SMTP.connect", refuse_connection)
    with override_settings(
        EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend",
        EMAIL_HOST="mail.example.invalid",
    ):
        response = staff.post(staff_url("portal-invite", lab_client), PERSON, follow=True)
    assert b"Email delivery failed" in response.content
    account = User.objects.get(email=PERSON["email"])
    assert not account.is_active
    assert not PortalInvitation.objects.get(account=account).cancelled_at
    staff.post(staff_url("portal-invite-resend", lab_client, account))
    assert open_link(Browser(), mailed_token()).context["form"] is not None


def test_older_invitation_events_can_be_read_on_client_history_pages(admin_browser, lab_client):
    staff, _ = admin_browser
    account, _ = invite(staff, lab_client)
    for index in range(8):
        invite(staff, lab_client, {**PERSON, "email": f"new-{index}@example.invalid"})
    url = staff_url("client-detail", lab_client)
    assert b"Older changes" in staff.get(url).content
    older = staff.get(url, {"history_page": 2})
    assert b"Newer changes" in older.content
    assert [e.after["email"] for e in older.context["history_page"]] == [account.email]


@pytest.mark.django_db(transaction=True)
def test_concurrent_requests_create_one_account(make_user, lab_client):
    admin = make_user("racing_admin", "admin")
    ready = Barrier(2)

    def create(email):
        close_old_connections()
        try:
            ready.wait(timeout=10)
            invitations.invite(actor=admin, client=lab_client, **{**PERSON, "email": email})
        except ValidationError as exc:
            return exc.message_dict["email"][0]
        finally:
            connections.close_all()
        return "created"

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(create, [PERSON["email"], PERSON["email"].upper()]))
    assert sorted(results) == sorted(["created", invitations.DUPLICATE_EMAIL])
    assert User.objects.filter(email=PERSON["email"]).count() == 1
    assert PortalInvitation.objects.count() == 1
