"""Client email notices: the receipt triggers, delivery after commit, retries, recipients, the
staff and portal pages and the command. The report triggers are in
reporting/tests/test_client_notices.py."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from smtplib import SMTPException

import pytest
from django.core import mail
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.mail.backends import locmem
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client as Browser
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from core import notices
from core.concurrency import record_token
from core.models import AuditEvent, ClientNotice, Lab, UserPreference
from receipt.models import Client, Order
from receipt.services import change_disposition, receive_order_sample, receive_sample

Kind = ClientNotice.Kind
Status = ClientNotice.Status
DIALOG = {"X-VR-Form": "1"}


@pytest.fixture
def mailer(settings):
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.PUBLIC_BASE_URL = "https://lims.example.invalid"
    mail.outbox.clear()
    return mail.outbox


@pytest.fixture
def lab(db):
    return Lab.objects.create(
        name="Example Environmental Lab",
        phone="555-0100",
        notify_samples_received=True,
        notify_receipt_decision=True,
        notify_report_issued=True,
        notify_report_amended=True,
    )


def client_user(name, client, **extra):
    return User.objects.create_user(
        name,
        extra.pop("email", f"{name}@example.invalid"),
        "test-password-729!",
        client=client,
        **extra,
    )


@pytest.fixture
def people(receipt_data, staff):
    """Two clients, each with portal users; the receipt data belongs to the first."""
    owner = receipt_data["project"].client
    other = Client.objects.create(name="Other Client")
    return {
        "client": owner,
        "other": other,
        "ann": client_user("ann", owner),
        "bob": client_user("bob", owner),
        "carol": client_user("carol", other),
        "custodian": staff("custodian1", "custodian"),
        "pm": staff("pm1", "project_manager"),
        "admin": staff("admin1", "admin"),
        "analyst": staff("analyst1", "analyst"),
    }


def receive(people, receipt_data, **overrides):
    return receive_sample(actor=people["custodian"], **(receipt_data | overrides))


def test_nothing_is_recorded_while_the_laboratory_has_not_turned_notices_on(
    db, mailer, people, receipt_data, django_capture_on_commit_callbacks
):
    Lab.objects.create(name="Example Environmental Lab")
    with django_capture_on_commit_callbacks(execute=True):
        receive(people, receipt_data, disposition="hold", disposition_note="Wrong bottle")
    assert not ClientNotice.objects.exists()
    assert mailer == []


def test_nothing_is_recorded_when_email_is_not_configured(
    lab, settings, people, receipt_data, django_capture_on_commit_callbacks
):
    settings.EMAIL_BACKEND = "django.core.mail.backends.dummy.EmailBackend"
    settings.PUBLIC_BASE_URL = "https://lims.example.invalid"
    with django_capture_on_commit_callbacks(execute=True):
        receive(people, receipt_data)
    assert not ClientNotice.objects.exists()
    assert "no email backend" in notices.delivery_problem()
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.PUBLIC_BASE_URL = ""
    assert "public web address" in notices.delivery_problem()


def test_samples_received_is_one_notice_per_recipient_and_sends_only_after_commit(
    lab, mailer, people, receipt_data, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        receive(people, receipt_data)
    assert mailer == []  # nothing is sent before the transaction commits
    pending = ClientNotice.objects.filter(kind=Kind.SAMPLES_RECEIVED)
    assert sorted(pending.values_list("recipient__username", flat=True)) == ["ann", "bob"]
    for callback in callbacks:
        callback()
    assert sorted(m.to[0] for m in mailer) == ["ann@example.invalid", "bob@example.invalid"]
    assert set(pending.values_list("status", flat=True)) == {Status.SENT}
    message = mailer[0]
    assert "COC-001" in message.body and "CLIENT-001" in message.body
    assert "https://lims.example.invalid/portal/samples/" in message.body
    assert "Example Environmental Lab" in message.subject
    assert message.attachments == []


def test_more_samples_of_one_order_on_one_day_send_no_second_notice(
    lab, mailer, people, receipt_data, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        first = receive(people, receipt_data)
    order = first.order
    with django_capture_on_commit_callbacks(execute=True):
        receive_order_sample(
            actor=people["custodian"],
            order_id=order.pk,
            expected_revision=Order.objects.get(pk=order.pk).revision,
            containers=[{"description": "Bottle", "condition": "Intact"}],
            **{
                key: value
                for key, value in receipt_data.items()
                if key
                not in {
                    "project",
                    "coc_reference",
                    "container_description",
                    "container_condition",
                }
            }
            | {"client_sample_id": "CLIENT-002"},
        )
    assert ClientNotice.objects.filter(kind=Kind.SAMPLES_RECEIVED).count() == 2  # ann, bob
    assert len(mailer) == 2


def test_a_hold_at_receipt_and_a_later_hold_each_raise_a_decision_notice(
    lab, mailer, people, receipt_data, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        held = receive(
            people,
            receipt_data,
            disposition="hold",
            disposition_note="SECRET-NOTE broken seal",
            discrepancy="SECRET-DISCREPANCY",
        )
    decisions = ClientNotice.objects.filter(kind=Kind.RECEIPT_DECISION)
    assert decisions.count() == 2
    body = next(m for m in mailer if "decision" in m.subject).body
    assert "CLIENT-001" in body and "status=on_hold" in body
    assert "555-0100" in body
    for hidden in ("SECRET-NOTE", "SECRET-DISCREPANCY", "4.125"):
        assert all(hidden not in m.body and hidden not in m.subject for m in mailer)

    with django_capture_on_commit_callbacks(execute=True):
        change_disposition(
            actor=people["custodian"],
            sample_id=held.pk,
            expected_revision=held.revision,
            disposition="proceed",
            reason="Client agreed",
        )
    assert decisions.count() == 2  # proceeding raises nothing
    held.refresh_from_db()
    with django_capture_on_commit_callbacks(execute=True):
        change_disposition(
            actor=people["custodian"],
            sample_id=held.pk,
            expected_revision=held.revision,
            disposition="hold",
            reason="Second problem",
        )
    assert decisions.count() == 4


def test_qualify_and_reject_raise_no_decision_notice(
    lab, mailer, people, receipt_data, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        receive(
            people, receipt_data, disposition="qualify", disposition_note="Warm", discrepancy="x"
        )
    assert not ClientNotice.objects.filter(kind=Kind.RECEIPT_DECISION).exists()


def test_a_rolled_back_event_leaves_no_notice_and_sends_nothing(
    lab, mailer, people, receipt_data, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        with pytest.raises(RuntimeError):
            with transaction.atomic():
                receive(people, receipt_data)
                raise RuntimeError("the event failed after the notice was written")
    assert callbacks == []
    assert not ClientNotice.objects.exists()
    assert mailer == []


@pytest.mark.django_db(transaction=True)
def test_the_notice_cannot_be_written_outside_the_events_transaction(lab, people, receipt_data):
    order = receive(people, receipt_data).order
    with pytest.raises(RuntimeError, match="transaction of their event"):
        notices.raise_samples_received(order=order, received_at=timezone.now())


def test_a_failing_mail_server_leaves_the_event_committed_and_resend_succeeds_once(
    lab, mailer, people, receipt_data, monkeypatch, django_capture_on_commit_callbacks
):
    def refuse(self, messages):
        raise SMTPException("Connection refused by mail.example.invalid")

    monkeypatch.setattr("django.core.mail.backends.locmem.EmailBackend.send_messages", refuse)
    with django_capture_on_commit_callbacks(execute=True):
        sample = receive(people, receipt_data)
    assert type(sample).objects.filter(pk=sample.pk).exists()  # receipt is unaffected
    failed = ClientNotice.objects.filter(kind=Kind.SAMPLES_RECEIVED, recipient=people["ann"]).get()
    assert failed.status == Status.FAILED and failed.attempts == 1
    assert "Connection refused" in failed.last_error
    # The first failure stops the attempts after commit: the other recipient is still pending.
    other = ClientNotice.objects.get(kind=Kind.SAMPLES_RECEIVED, recipient=people["bob"])
    assert other.status == Status.PENDING and other.attempts == 0

    monkeypatch.undo()
    token = record_token(failed)
    result = notices.resend(actor=people["pm"], notice_id=failed.pk, expected_state=token)
    assert result.status == Status.SENT and result.attempts == 2 and result.last_error == ""
    assert [m.to for m in mailer] == [["ann@example.invalid"]]
    event = AuditEvent.objects.get(action="client_notice.resent")
    assert event.actor == people["pm"] and event.after["status"] == "sent"
    with pytest.raises(ValidationError):  # a second send of the same, stale notice is refused
        notices.resend(actor=people["pm"], notice_id=failed.pk, expected_state=token)
    assert len(mailer) == 1


def test_resend_needs_the_role_and_a_state_token(lab, mailer, people, receipt_data):
    receive(people, receipt_data)
    notice = ClientNotice.objects.filter(recipient=people["ann"]).get()
    ClientNotice.objects.filter(pk=notice.pk).update(status=Status.FAILED, attempts=1)
    notice.refresh_from_db()
    for who in ("analyst", "custodian"):
        user = people.get(who) or people["analyst"]
        with pytest.raises(PermissionDenied):
            notices.resend(actor=user, notice_id=notice.pk, expected_state=record_token(notice))
    with pytest.raises(PermissionDenied):
        notices.resend(
            actor=people["ann"], notice_id=notice.pk, expected_state=record_token(notice)
        )
    with pytest.raises(ValidationError):
        notices.resend(actor=people["pm"], notice_id=notice.pk, expected_state=None)
    with pytest.raises(ValidationError):
        notices.resend(actor=people["pm"], notice_id=notice.pk, expected_state="stale")
    assert mailer == []


def test_a_repeated_event_adds_no_second_notice(
    lab, mailer, people, receipt_data, django_capture_on_commit_callbacks
):
    sample = receive(people, receipt_data, disposition="hold", disposition_note="Wrong bottle")
    event = AuditEvent.objects.filter(action="sample.received").get()
    before = ClientNotice.objects.count()
    with transaction.atomic():
        notices.raise_receipt_decision(sample=sample, audit_event=event)
        notices.raise_samples_received(order=sample.order, received_at=sample.received_at)
    assert ClientNotice.objects.count() == before


@pytest.mark.django_db(transaction=True)
def test_two_concurrent_requests_record_one_notice_per_recipient(lab, mailer, people, receipt_data):
    sample = receive(people, receipt_data)
    ClientNotice.objects.all().delete()
    mailer.clear()
    barrier = threading.Barrier(2)

    def raise_it():
        try:
            barrier.wait(timeout=10)  # both insert at once; the loser waits for the winner
            with transaction.atomic():
                notices.raise_samples_received(order=sample.order, received_at=sample.received_at)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        for future in [pool.submit(raise_it) for _ in range(2)]:
            future.result()
    assert ClientNotice.objects.count() == 2  # ann and bob, once each
    assert len(mailer) == 2  # each was sent once: the row lock lets one attempt win


def test_recipients_are_the_active_users_of_that_client_who_have_not_opted_out(
    lab, mailer, people, receipt_data, django_capture_on_commit_callbacks
):
    client_user("dormant", people["client"]).__class__.objects.filter(username="dormant").update(
        is_active=False
    )
    client_user("noaddress", people["client"], email="")
    User.objects.filter(username="noaddress").update(email="")
    UserPreference.objects.create(
        user=people["bob"], key=notices.OPT_OUT_KEY, value=["samples_received"]
    )
    with django_capture_on_commit_callbacks(execute=True):
        receive(people, receipt_data, disposition="hold", disposition_note="Wrong bottle")
    arrived = ClientNotice.objects.filter(kind=Kind.SAMPLES_RECEIVED)
    decision = ClientNotice.objects.filter(kind=Kind.RECEIPT_DECISION)
    assert [n.recipient.username for n in arrived] == ["ann"]
    assert sorted(n.recipient.username for n in decision) == ["ann", "bob"]
    assert not ClientNotice.objects.filter(recipient__username="carol").exists()
    assert not ClientNotice.objects.filter(recipient=people["pm"]).exists()  # staff: no email


@pytest.mark.parametrize(
    "change",
    ["deactivate", "other_client", "opt_out", "switch_off", "no_address"],
)
def test_recipients_are_checked_again_when_the_message_is_sent(
    lab, mailer, people, receipt_data, change, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=False):
        receive(people, receipt_data)
    ann = people["ann"]
    if change == "deactivate":
        User.objects.filter(pk=ann.pk).update(is_active=False)
    elif change == "other_client":
        User.objects.filter(pk=ann.pk).update(client=people["other"])
    elif change == "opt_out":
        UserPreference.objects.create(user=ann, key=notices.OPT_OUT_KEY, value=["samples_received"])
    elif change == "switch_off":
        Lab.objects.filter(pk=1).update(notify_samples_received=False)
    else:
        User.objects.filter(pk=ann.pk).update(email="")
    notices.send_waiting()
    notice = ClientNotice.objects.get(recipient=ann)
    assert notice.status == Status.SKIPPED and notice.last_error
    assert "ann@example.invalid" not in [address for m in mailer for address in m.to]
    assert "bob@example.invalid" in [address for m in mailer for address in m.to] or (
        change == "switch_off"
    )


def test_the_send_command_sends_pending_and_failed_notices(
    lab, mailer, people, receipt_data, monkeypatch, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=False):
        receive(people, receipt_data)
    ClientNotice.objects.filter(recipient=people["bob"]).update(status=Status.FAILED, attempts=1)
    call_command("send_client_notices")
    assert set(ClientNotice.objects.values_list("status", flat=True)) == {Status.SENT}
    assert len(mailer) == 2
    call_command("send_client_notices")  # nothing left: a second run sends nothing
    assert len(mailer) == 2


def test_the_send_command_reports_failures_and_missing_configuration(
    lab, mailer, people, receipt_data, settings, monkeypatch, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=False):
        receive(people, receipt_data)

    def refuse(self, messages):
        raise SMTPException("down")

    monkeypatch.setattr("django.core.mail.backends.locmem.EmailBackend.send_messages", refuse)
    with pytest.raises(CommandError, match="failed to send"):
        call_command("send_client_notices")
    assert set(ClientNotice.objects.values_list("status", flat=True)) == {Status.FAILED}
    settings.EMAIL_BACKEND = "django.core.mail.backends.dummy.EmailBackend"
    with pytest.raises(CommandError, match="not configured"):
        call_command("send_client_notices")


# --- pages ---------------------------------------------------------------------------------


@pytest.fixture
def some_notices(lab, mailer, people, receipt_data):
    receive(people, receipt_data, disposition="hold", disposition_note="Wrong bottle")
    return ClientNotice.objects.all()


def test_the_staff_list_by_role(client, people, some_notices):
    url = reverse("client-notice-list")
    assert client.get(url).status_code == 302
    for who in ("custodian", "analyst", "ann"):
        client.force_login(people[who])
        assert client.get(url).status_code == 403
    for who in ("pm", "admin"):
        client.force_login(people[who])
        response = client.get(url)
        assert response.status_code == 200
        assert "ann@example.invalid" in response.content.decode()
        assert response.context["page_obj"].paginator.count == 4


def test_the_staff_list_filters_and_refuses_bad_values(client, people, some_notices):
    client.force_login(people["pm"])
    url = reverse("client-notice-list")
    ClientNotice.objects.filter(recipient=people["bob"]).update(
        status=Status.FAILED, last_error="Connection refused"
    )
    count = lambda **query: client.get(url, query).context["page_obj"].paginator.count  # noqa: E731
    assert count(status="failed") == 2
    assert count(kind="receipt_decision") == 2
    assert count(q="bob@") == 2
    assert count(client=people["client"].pk) == 4
    assert count(client=people["other"].pk) == 0
    for bad in (
        {"client": "not-a-number"},
        {"status": "bogus"},
        {"client": "99999999999999999999"},
    ):
        response = client.get(url, bad)
        assert response.status_code == 200
        assert response.context["page_obj"].paginator.count == 0  # never widened
        assert response.context["filter_form"].errors
    assert client.get(url, {"per_page": "x"}).status_code == 200


def test_the_staff_list_makes_the_same_queries_for_any_number_of_rows(
    client, people, lab, mailer, receipt_data
):
    def receive_many(first, last):
        for number in range(first, last):
            receive(
                people,
                receipt_data,
                client_sample_id=f"CS-{number}",
                coc_reference=f"COC-{number}",
                disposition="hold",
                disposition_note="Wrong bottle",
            )

    client.force_login(people["pm"])
    url = reverse("client-notice-list")

    def measure():
        client.get(url, {"per_page": 100})  # settle one-time writes (saved page size, What's new)
        with CaptureQueriesContext(connection) as queries:
            response = client.get(url, {"per_page": 100})
        return len(queries), len(response.context["page_obj"])

    receive_many(0, 2)
    few_queries, few_rows = measure()
    receive_many(2, 30)
    many_queries, many_rows = measure()
    assert (few_rows, many_rows) == (8, 100)
    assert many_queries == few_queries


def test_resend_from_the_staff_list(client, people, some_notices, monkeypatch):
    failed = some_notices.filter(recipient=people["ann"], kind=Kind.RECEIPT_DECISION).get()
    ClientNotice.objects.filter(pk=failed.pk).update(status=Status.FAILED, last_error="down")
    failed.refresh_from_db()
    url = reverse("client-notice-resend", args=[failed.pk])
    token = record_token(failed)
    assert client.post(url, {"original_state": token}).status_code == 302  # to sign-in
    client.force_login(people["custodian"])
    assert client.post(url, {"original_state": token}).status_code == 403
    client.force_login(people["ann"])
    assert client.post(url, {"original_state": token}).status_code == 403
    client.force_login(people["pm"])
    assert client.get(url).status_code == 405
    client.post(url, {})  # no token
    failed.refresh_from_db()
    assert failed.status == Status.FAILED
    response = client.post(url, {"original_state": token}, follow=True)
    failed.refresh_from_db()
    assert failed.status == Status.SENT
    assert "Sent the notice to ann@example.invalid" in response.content.decode()
    assert AuditEvent.objects.filter(action="client_notice.resent", actor=people["pm"]).count() == 1
    # The row offers the button only while the notice is failed.
    assert ">Send again</button>" not in client.get(reverse("client-notice-list")).content.decode()


def test_settings_page_is_for_the_admin_role_and_is_audited(client, people, lab, mailer):
    url = reverse("client-notice-settings")
    Lab.objects.filter(pk=1).update(notify_report_amended=False)
    for who in ("pm", "custodian", "ann"):
        client.force_login(people[who])
        assert client.get(url).status_code == 403
    client.force_login(people["admin"])
    page = client.get(url)
    assert page.status_code == 200
    token = page.context["form"]["original_state"].value()
    data = {
        "samples_received": "on",
        "report_issued": "on",
        "original_state": token,
    }
    response = client.post(url, data)
    assert response.status_code == 302
    lab.refresh_from_db()
    assert (
        lab.notify_samples_received,
        lab.notify_receipt_decision,
        lab.notify_report_issued,
        lab.notify_report_amended,
    ) == (True, False, True, False)
    event = AuditEvent.objects.get(action="lab.notices_changed")
    # The change is listed on the notice list, not on the form (the dialog shows no history).
    assert "admin1" in client.get(reverse("client-notice-list")).content.decode()
    assert "admin1" not in client.get(url, headers=DIALOG).content.decode()
    assert event.actor == people["admin"]
    assert event.before["notify_receipt_decision"] is True
    assert event.after["notify_receipt_decision"] is False
    # The page held an old state: a second save with the same token is refused, input kept.
    stale = client.post(url, {**data, "receipt_decision": "on"})
    assert stale.status_code == 200
    assert "changed after you opened it" in " ".join(stale.context["form"].non_field_errors())
    assert stale.context["form"]["receipt_decision"].value() is True
    # A post without the token is refused by the form, and the service refuses it too.
    missing = client.post(url, {"samples_received": "on"})
    assert missing.status_code == 200 and missing.context["form"].errors
    with pytest.raises(ValidationError):
        notices.save_settings(actor=people["admin"], values={}, expected_state=None)


def test_settings_page_says_when_email_is_not_configured(client, people, lab, settings):
    settings.EMAIL_BACKEND = "django.core.mail.backends.dummy.EmailBackend"
    client.force_login(people["admin"])
    page = client.get(reverse("client-notice-settings")).content.decode()
    assert "Email is not configured" in page
    listing = client.get(reverse("client-notice-list")).content.decode()
    assert "Email not configured" in listing


def test_client_users_choose_their_own_notices(client, people, lab, mailer, receipt_data):
    state, url = reverse("account_notices"), reverse("account_notices_edit")
    client.force_login(people["pm"])
    assert client.get(state).status_code == 403
    assert client.get(url).status_code == 403
    assert client.post(url, {"send": ["report_issued"]}).status_code == 403
    client.force_login(people["ann"])
    page = client.get(state)
    assert page.status_code == 200 and len(page.context["notices"]) == 4
    assert all(row["on"] for row in page.context["notices"])
    assert f'href="{url}"' in page.content.decode()  # Change choices opens the dialog
    opened = client.get(url, headers=DIALOG)
    assert opened.status_code == 200 and b"<!doctype html>" not in opened.content
    assert f'href="{state}">Cancel'.encode() in opened.content
    assert len(opened.context["form"].fields["send"].choices) == 4
    response = client.post(url, {"send": ["report_issued", "report_amended"]})
    assert response.status_code == 302 and response.url == state
    assert notices.opted_out_kinds(people["ann"]) == {"samples_received", "receipt_decision"}
    shown = {row["label"]: row["on"] for row in client.get(state).context["notices"]}
    assert shown == {
        "Samples received": False,
        "Receipt problem needs a decision": False,
        "Report issued": True,
        "Report amended": True,
    }
    assert not UserPreference.objects.filter(user=people["bob"]).exists()
    # The laboratory switching a notice off for now keeps the user's own choice for it.
    Lab.objects.filter(pk=1).update(notify_samples_received=False)
    client.post(url, {"send": ["report_issued", "report_amended", "receipt_decision"]})
    assert notices.opted_out_kinds(people["ann"]) == {"samples_received"}
    client.post(url, {"send": ["report_issued", "report_amended", "receipt_decision"]})
    Lab.objects.filter(pk=1).update(notify_samples_received=True)
    client.post(
        url, {"send": ["samples_received", "report_issued", "report_amended", "receipt_decision"]}
    )
    assert not UserPreference.objects.filter(user=people["ann"], key=notices.OPT_OUT_KEY).exists()
    invalid = client.post(url, {"send": ["bogus"]}, headers=DIALOG)  # invalid choice, kept
    assert invalid.status_code == 200 and invalid.context["form"].errors
    assert not UserPreference.objects.filter(user=people["ann"], key=notices.OPT_OUT_KEY).exists()


def test_the_preference_cannot_be_set_through_the_presentation_endpoint(client, people):
    client.force_login(people["ann"])
    response = client.post(
        reverse("preference"),
        data='{"key": "notices.off", "value": ["report_issued"]}',
        content_type="application/json",
    )
    assert response.status_code == 400
    assert not UserPreference.objects.exists()


def test_portal_menu_offers_the_notice_page_to_clients_only(client, people, lab):
    client.force_login(people["ann"])
    assert "Email notices" in client.get(reverse("portal:home")).content.decode()
    client.force_login(people["pm"])
    assert "Email notices" not in client.get(reverse("client-notice-list")).content.decode()


def test_every_notice_is_off_in_a_new_laboratory_and_the_check_needs_no_query(
    db, django_assert_num_queries
):
    lab = Lab.objects.create(name="Fresh laboratory")
    assert not any(notices.lab_switches(lab).values())
    with django_assert_num_queries(0):
        notices.delivery_problem()


# --- further cases ------------------------------------------------------------------------

LOCMEM = "django.core.mail.backends.locmem.EmailBackend.send_messages"


@pytest.fixture
def no_inline(settings):
    """Prompt sending off, so every notice waits for the command like a slow server would."""
    settings.CLIENT_NOTICE_INLINE_SECONDS = 0


def slow_transport(monkeypatch, seconds, sent=None):
    real = locmem.EmailBackend.send_messages

    def slow(self, messages):
        time.sleep(seconds)
        if sent is not None:
            sent.extend(m.to[0] for m in messages)
        return real(self, messages)

    monkeypatch.setattr(LOCMEM, slow)


# --- N1: the claim --------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_a_membership_change_that_holds_the_recipient_row_is_seen_by_the_claim(
    lab, mailer, people, receipt_data, no_inline
):
    receive(people, receipt_data)
    ann = people["ann"]
    locked, proceed = threading.Event(), threading.Event()

    def edit_account():
        try:
            from django.db import transaction

            with transaction.atomic():
                User.objects.select_for_update().get(pk=ann.pk)
                locked.set()
                proceed.wait(10)
                User.objects.filter(pk=ann.pk).update(client=people["other"])
        finally:
            connections.close_all()

    def send():
        try:
            return notices.send_waiting()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        editor = pool.submit(edit_account)
        assert locked.wait(10)
        sender = pool.submit(send)  # waits on the recipient row the account edit holds
        time.sleep(0.6)
        proceed.set()
        editor.result()
        sender.result()
    notice = ClientNotice.objects.get(recipient=ann)
    assert notice.status == Status.SKIPPED
    assert "no longer belongs" in notice.last_error
    assert "ann@example.invalid" not in [a for m in mail.outbox for a in m.to]
    assert "bob@example.invalid" in [a for m in mail.outbox for a in m.to]


def test_the_claim_copies_the_address_and_later_account_changes_count_as_after_the_send(
    lab, mailer, people, receipt_data, no_inline, monkeypatch
):
    receive(people, receipt_data)
    real = locmem.EmailBackend.send_messages

    def change_account_during_transport(self, messages):
        # Commits after the claim: it counts as after the send.
        User.objects.filter(pk=people["ann"].pk).update(
            email="moved@example.invalid", is_active=False
        )
        return real(self, messages)

    monkeypatch.setattr(LOCMEM, change_account_during_transport)
    notices.send_waiting()
    notice = ClientNotice.objects.get(recipient=people["ann"])
    assert notice.status == Status.SENT
    assert notice.sent_to == "ann@example.invalid"
    assert "ann@example.invalid" in [a for m in mail.outbox for a in m.to]
    assert "moved@example.invalid" not in [a for m in mail.outbox for a in m.to]


def test_a_claimed_notice_is_exclusive_until_the_claim_ages_out(
    lab, mailer, people, receipt_data, no_inline
):
    receive(people, receipt_data)
    notice = ClientNotice.objects.get(recipient=people["ann"])
    claimed, message = notices._claim(
        notice.pk, [Status.PENDING], stale=False, actor=None, expected_state=None
    )
    assert claimed.status == Status.SENDING and claimed.claimed_at
    assert claimed.sent_to == "ann@example.invalid" and claimed.attempts == 1
    # Neither the command, nor another claim, nor Send again can take it now.
    assert (
        notices._claim(notice.pk, [Status.PENDING], stale=True, actor=None, expected_state=None)
        is None
    )
    ClientNotice.objects.filter(pk=notice.pk).update(status=Status.SENDING)
    notices.send_waiting()
    assert [m.to[0] for m in mail.outbox] == ["bob@example.invalid"]
    # A sender that died mid-send leaves its claim; past the limit the command takes it again.
    ClientNotice.objects.filter(pk=notice.pk).update(
        claimed_at=timezone.now() - notices.CLAIM_LIMIT - timedelta(seconds=5)
    )
    notices.send_waiting()
    notice.refresh_from_db()
    assert notice.status == Status.SENT and notice.attempts == 2
    assert [m.to[0] for m in mail.outbox] == ["bob@example.invalid", "ann@example.invalid"]
    # The first sender, finishing late, cannot overwrite what the second recorded.
    assert notices._finish(claimed, "late failure", None) is None
    notice.refresh_from_db()
    assert notice.status == Status.SENT and notice.last_error == ""


@pytest.mark.django_db(transaction=True)
def test_the_command_and_send_again_cannot_both_send_one_notice(
    lab, mailer, people, receipt_data, no_inline, monkeypatch
):
    receive(people, receipt_data)
    ClientNotice.objects.filter(recipient=people["bob"]).delete()
    notice = ClientNotice.objects.get()
    ClientNotice.objects.filter(pk=notice.pk).update(status=Status.FAILED, attempts=1)
    notice.refresh_from_db()
    token = notices.record_token(notice)
    sent = []
    slow_transport(monkeypatch, 0.6, sent)
    barrier = threading.Barrier(2)

    def run(job):
        try:
            barrier.wait(10)
            return job()
        except Exception as error:  # the loser may be refused
            return error
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(run, notices.send_waiting),
            pool.submit(
                run,
                lambda: notices.resend(
                    actor=people["pm"], notice_id=notice.pk, expected_state=token
                ),
            ),
        ]
        [future.result() for future in futures]
    assert sent == ["ann@example.invalid"]  # one transport call
    notice.refresh_from_db()
    assert notice.status == Status.SENT and notice.attempts == 2
    assert AuditEvent.objects.filter(action="client_notice.resent").count() <= 1


# --- N2: the migration refuses to reverse over data -----------------------------------------


@pytest.mark.django_db(transaction=True)
def test_the_migration_refuses_to_reverse_once_notices_or_switches_exist(
    lab, mailer, people, receipt_data, no_inline
):
    previous = [("core", "0006_user_preference")]
    latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
    receive(people, receipt_data)
    try:
        with pytest.raises(RuntimeError, match="Roll back the application code"):
            MigrationExecutor(connection).migrate(previous)  # a notice exists
        ClientNotice.objects.all().delete()
        with pytest.raises(RuntimeError, match="Roll back the application code"):
            MigrationExecutor(connection).migrate(previous)  # a kind is switched on
        Lab.objects.filter(pk=1).update(
            notify_samples_received=False,
            notify_receipt_decision=False,
            notify_report_issued=False,
            notify_report_amended=False,
        )
        MigrationExecutor(connection).migrate(previous)  # nothing to lose: reverses
    finally:
        MigrationExecutor(connection).migrate(latest)
    assert Lab.objects.filter(pk=1).exists() and not ClientNotice.objects.exists()


def stage_writer(job):
    """Run `job` on its own connection inside a transaction that stays open until released.
    Returns (future, released): `released` lets the writer commit."""
    staged, released = threading.Event(), threading.Event()

    def write():
        try:
            with transaction.atomic():
                job()
                staged.set()
                released.wait(20)
        finally:
            staged.set()
            connections.close_all()

    pool = ThreadPoolExecutor(max_workers=1)
    future = pool.submit(write)
    assert staged.wait(20)
    return future, released


def stage_core_0007():
    # Finish reversing newer migrations before timing the locks taken by 0007.
    # Otherwise their DDL can consume the entire wait before the guard even starts.
    MigrationExecutor(connection).migrate([("core", "0007_client_notices")])


def reverse_core_0007():
    return MigrationExecutor(connection).migrate([("core", "0006_user_preference")])


def report_notice_enabled_at_0007():
    # A refused reversal leaves Lab at 0007. Later columns are absent until restore_schema.
    return Lab.objects.values_list("notify_report_issued", flat=True).get(pk=1)


@pytest.fixture
def restore_schema():
    yield
    MigrationExecutor(connection).migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())


@pytest.mark.django_db(transaction=True)
def test_a_settings_save_in_flight_is_waited_for_and_then_refuses_the_reversal(
    lab, mailer, people, restore_schema
):
    Lab.objects.filter(pk=1).update(
        notify_samples_received=False,
        notify_receipt_decision=False,
        notify_report_issued=False,
        notify_report_amended=False,
    )
    lab.refresh_from_db()
    token = record_token(lab)
    future, released = stage_writer(
        lambda: notices.save_settings(
            actor=people["admin"], values={Kind.REPORT_ISSUED: True}, expected_state=token
        )
    )
    timer = threading.Timer(1.0, released.set)
    timer.start()
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="Roll back the application code"):
        reverse_core_0007()  # waits for the open settings save, then sees its switch
    assert time.monotonic() - started >= 0.8
    future.result()
    assert report_notice_enabled_at_0007() is True  # the committed switch survived
    assert AuditEvent.objects.filter(action="lab.notices_changed").count() == 1


@pytest.mark.django_db(transaction=True)
def test_a_receipt_in_flight_is_waited_for_and_its_notices_survive_the_reversal(
    lab, mailer, people, receipt_data, no_inline, restore_schema
):
    future, released = stage_writer(lambda: receive(people, receipt_data))
    # The administrator switches everything off while the receipt is still open.
    Lab.objects.filter(pk=1).update(
        notify_samples_received=False,
        notify_receipt_decision=False,
        notify_report_issued=False,
        notify_report_amended=False,
    )
    timer = threading.Timer(1.0, released.set)
    timer.start()
    with pytest.raises(RuntimeError, match="Roll back the application code"):
        reverse_core_0007()
    future.result()
    assert ClientNotice.objects.count() == 2  # ann and bob: neither was dropped
    assert AuditEvent.objects.filter(action="sample.received").count() == 1


@pytest.mark.django_db(transaction=True)
def test_the_reversal_stops_with_an_operator_message_when_a_writer_will_not_finish(
    lab, mailer, people, monkeypatch, restore_schema
):
    import importlib

    stage_core_0007()
    module = importlib.import_module("core.migrations.0007_client_notices")
    monkeypatch.setattr(module, "LOCK_TIMEOUT", "300ms")
    Lab.objects.filter(pk=1).update(notify_report_issued=True)
    future, released = stage_writer(
        lambda: Lab.objects.filter(pk=1).update(name="Renamed in flight")  # holds the settings row
    )
    try:
        with pytest.raises(RuntimeError, match="Stop the application, then reverse again"):
            reverse_core_0007()
    finally:
        released.set()
        future.result()
    assert report_notice_enabled_at_0007() is True  # nothing was dropped or changed


# --- N3: one time budget per request --------------------------------------------------------


def test_one_budget_covers_all_of_a_requests_messages_and_the_rest_stays_pending(
    lab, mailer, people, receipt_data, settings, monkeypatch, django_capture_on_commit_callbacks
):
    for number in range(5):
        client_user(f"extra{number}", people["client"])  # 7 recipients in all
    settings.CLIENT_NOTICE_INLINE_SECONDS = 1.0
    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        receive(people, receipt_data, disposition="hold", disposition_note="Wrong bottle")
    assert len(callbacks) == 1  # samples received and the hold share one callback and budget
    assert ClientNotice.objects.count() == 14
    slow_transport(monkeypatch, 0.4)
    started = time.monotonic()
    callbacks[0]()
    elapsed = time.monotonic() - started
    assert elapsed < 1.0 + 0.5
    sent = ClientNotice.objects.filter(status=Status.SENT).count()
    assert 0 < sent < 14
    assert ClientNotice.objects.filter(status=Status.PENDING).count() == 14 - sent
    # The command delivers the remainder.
    monkeypatch.undo()
    notices.send_waiting()
    assert not ClientNotice.objects.exclude(status=Status.SENT).exists()


def test_inline_delivery_can_be_turned_off(
    lab, mailer, people, receipt_data, settings, django_capture_on_commit_callbacks
):
    settings.CLIENT_NOTICE_INLINE_SECONDS = 0
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        receive(people, receipt_data)
    assert callbacks == [] and mail.outbox == []
    assert ClientNotice.objects.filter(status=Status.PENDING).count() == 2
    notices.send_waiting()
    assert len(mail.outbox) == 2


# --- more cases ----------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_a_claim_and_a_real_re_hold_do_not_deadlock(lab, mailer, people, receipt_data, no_inline):
    """The re-hold locks the sample and inserts notices (their deferred foreign keys need a
    key-share lock on each recipient); the claim of the older decision notice locks the recipient
    and then waits for that sample. The recipient lock must not block the foreign-key check."""
    sample = receive(people, receipt_data, disposition="hold", disposition_note="Wrong bottle")
    disposition(people, sample, "proceed", "Client agreed")
    old = ClientNotice.objects.filter(kind=Kind.RECEIPT_DECISION, recipient=people["ann"]).get()
    sample.refresh_from_db()

    def hold_again():
        change_disposition(
            actor=people["custodian"],
            sample_id=sample.pk,
            expected_revision=sample.revision,
            disposition="hold",
            reason="A second problem",
        )

    future, released = stage_writer(hold_again)  # sample locked, new notices inserted, uncommitted

    def claim_old():
        try:
            return notices._deliver([old.pk], statuses=[Status.PENDING])
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        claimant = pool.submit(claim_old)  # locks notice and recipient, waits for the sample
        time.sleep(0.8)
        released.set()  # the re-hold commits: its foreign-key checks need the recipient row
        future.result()  # would raise DeadlockDetected with a FOR UPDATE on the recipient
        claimant.result()
    old.refresh_from_db()
    assert old.status == Status.SKIPPED and "no longer on hold" in old.last_error
    assert ClientNotice.objects.filter(kind=Kind.RECEIPT_DECISION).count() == 4


@pytest.mark.django_db(transaction=True)
def test_a_contended_notice_stays_pending_without_delay_for_the_inline_sender(
    lab, mailer, people, receipt_data, settings
):
    settings.CLIENT_NOTICE_INLINE_SECONDS = 0
    receive(people, receipt_data)
    settings.CLIENT_NOTICE_INLINE_SECONDS = 5
    ids = list(ClientNotice.objects.order_by("pk").values_list("pk", flat=True))
    held = ClientNotice.objects.get(recipient=people["ann"])
    # An ordinary account update holds the recipient row open.
    future, released = stage_writer(
        lambda: User.objects.filter(pk=people["ann"].pk).update(first_name="Edited")
    )
    try:
        started = time.monotonic()
        notices.send_after_commit(ids)
        elapsed = time.monotonic() - started
    finally:
        released.set()
        future.result()
    assert elapsed < 1.0  # it did not wait for the lock
    held.refresh_from_db()
    assert held.status == Status.PENDING and held.attempts == 0
    assert [m.to[0] for m in mail.outbox] == ["bob@example.invalid"]  # the free notice went
    notices.send_waiting()  # the command delivers the contended one
    held.refresh_from_db()
    assert held.status == Status.SENT


def test_a_slow_first_send_prevents_the_second_from_starting(
    lab, mailer, people, receipt_data, settings, monkeypatch, django_capture_on_commit_callbacks
):
    client_user("carol2", people["client"])
    settings.CLIENT_NOTICE_INLINE_SECONDS = 1.0
    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        receive(people, receipt_data)
    slow_transport(monkeypatch, 1.3)
    started = time.monotonic()
    callbacks[0]()
    elapsed = time.monotonic() - started
    assert elapsed < 1.3 + 1.0  # the message in progress, and no more
    assert ClientNotice.objects.filter(status=Status.SENT).count() == 1
    assert ClientNotice.objects.filter(status=Status.PENDING).count() == 2
    monkeypatch.undo()
    notices.send_waiting()
    assert not ClientNotice.objects.exclude(status=Status.SENT).exists()


def test_a_claim_that_outlives_the_budget_marks_nothing_and_sends_nothing(
    lab, mailer, people, receipt_data, settings, monkeypatch, django_capture_on_commit_callbacks
):
    settings.CLIENT_NOTICE_INLINE_SECONDS = 0.2
    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        receive(people, receipt_data)
    real = notices.build_message

    def slow_build(*args, **kwargs):
        time.sleep(0.4)
        return real(*args, **kwargs)

    monkeypatch.setattr(notices, "build_message", slow_build)
    callbacks[0]()
    assert mail.outbox == []
    assert set(ClientNotice.objects.values_list("status", "attempts")) == {(Status.PENDING, 0)}


@pytest.mark.django_db(transaction=True)
def test_a_settings_save_that_starts_after_the_guard_waits_and_never_deadlocks(
    lab, mailer, people, monkeypatch, restore_schema
):
    from django.db.backends.postgresql.schema import DatabaseSchemaEditor

    Lab.objects.filter(pk=1).update(
        notify_samples_received=False,
        notify_receipt_decision=False,
        notify_report_issued=False,
        notify_report_amended=False,
    )
    lab.refresh_from_db()
    token = record_token(lab)
    stage_core_0007()
    guard_holds, proceed = threading.Event(), threading.Event()
    real = DatabaseSchemaEditor.delete_model

    def paused(self, model):
        if model._meta.model_name == "clientnotice":
            guard_holds.set()  # the guard has passed and holds its locks: the DDL is next
            proceed.wait(20)
        return real(self, model)

    monkeypatch.setattr(DatabaseSchemaEditor, "delete_model", paused)

    def reverse():
        try:
            return reverse_core_0007()
        finally:
            connections.close_all()

    def save():
        try:
            notices.save_settings(
                actor=people["admin"], values={Kind.REPORT_ISSUED: True}, expected_state=token
            )
        except Exception as error:  # the table changed under it: that is allowed
            return error
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        reversal = pool.submit(reverse)
        assert guard_holds.wait(20)
        saver = pool.submit(save)
        time.sleep(0.8)
        assert not saver.done()  # it waits for the guard's lock
        proceed.set()
        reversal.result()  # raises DeadlockDetected if the save had started its locking read
        outcome = saver.result()
    assert "deadlock" not in str(outcome).lower()


def test_a_slow_handshake_that_outlasts_the_budget_sends_nothing(
    lab, mailer, people, receipt_data, settings, monkeypatch, django_capture_on_commit_callbacks
):
    settings.CLIENT_NOTICE_INLINE_SECONDS = 1.5
    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        receive(people, receipt_data)
    real = locmem.EmailBackend.open

    def slow_open(self):
        time.sleep(2.0)
        return real(self)

    monkeypatch.setattr(locmem.EmailBackend, "open", slow_open)
    callbacks[0]()
    assert mail.outbox == []
    rows = ClientNotice.objects.all()
    assert {(n.status, n.attempts, n.sent_to, n.claimed_at) for n in rows} == {
        (Status.PENDING, 0, "", None)
    }
    monkeypatch.undo()
    notices.send_waiting()
    assert {n.status for n in ClientNotice.objects.all()} == {Status.SENT}


@pytest.mark.django_db(transaction=True)
def test_a_held_table_lock_leaves_the_notice_pending_within_the_budget(
    lab, mailer, people, receipt_data, settings
):
    settings.CLIENT_NOTICE_INLINE_SECONDS = 0
    receive(people, receipt_data)
    ids = list(ClientNotice.objects.order_by("pk").values_list("pk", flat=True))
    settings.CLIENT_NOTICE_INLINE_SECONDS = 0.5

    def hold_table():
        with connection.cursor() as cursor:
            cursor.execute("LOCK TABLE core_clientnotice IN ACCESS EXCLUSIVE MODE")

    future, released = stage_writer(hold_table)
    try:
        started = time.monotonic()
        notices.send_after_commit(ids)
        elapsed = time.monotonic() - started
    finally:
        released.set()
        future.result()
    assert elapsed < 0.5 + 0.5  # the claim's lock wait is capped by the budget
    assert mail.outbox == []
    assert set(ClientNotice.objects.values_list("status", "attempts")) == {(Status.PENDING, 0)}
    notices.send_waiting()
    assert {n.status for n in ClientNotice.objects.all()} == {Status.SENT}


def lock_table(name):
    def hold():
        with connection.cursor() as cursor:
            cursor.execute(f"LOCK TABLE {name} IN ACCESS EXCLUSIVE MODE")

    return hold


@pytest.mark.django_db(transaction=True)
def test_two_sequential_lock_waits_stay_within_the_budget(
    lab, mailer, people, receipt_data, settings
):
    settings.CLIENT_NOTICE_INLINE_SECONDS = 0
    receive(people, receipt_data)
    ids = list(ClientNotice.objects.order_by("pk").values_list("pk", flat=True))
    settings.CLIENT_NOTICE_INLINE_SECONDS = 0.6
    # The notice table is held for 0.4 s, then the laboratory table stays held: a single timeout
    # set once for the claim would allow a second full wait after the first.
    first, release_first = stage_writer(lock_table("core_clientnotice"))
    second, release_second = stage_writer(lock_table("core_lab"))
    timer = threading.Timer(0.4, release_first.set)
    timer.start()
    try:
        started = time.monotonic()
        notices.send_after_commit(ids)
        elapsed = time.monotonic() - started
    finally:
        release_first.set()
        release_second.set()
        first.result()
        second.result()
    assert 0.3 < elapsed < 0.6 + 0.3  # the two waits together stay within the budget
    assert mail.outbox == []
    assert set(ClientNotice.objects.values_list("status", "attempts")) == {(Status.PENDING, 0)}


@pytest.mark.django_db(transaction=True)
def test_one_claim_query_waiting_on_two_tables_in_turn_stays_within_the_budget(
    lab, mailer, people, receipt_data, settings
):
    settings.CLIENT_NOTICE_INLINE_SECONDS = 0
    receive(people, receipt_data)
    ClientNotice.objects.filter(recipient=people["bob"]).delete()
    notice = ClientNotice.objects.get()
    settings.CLIENT_NOTICE_INLINE_SECONDS = 0.6
    # The claim's joined query reads the notice and its order. The notice table is freed after
    # 0.4 s, the order table stays held: a lock timeout alone would let the second wait run a
    # full budget again (about 1.0 s); the statement timeout cuts the whole query at 0.6 s.
    first, release_first = stage_writer(lock_table("core_clientnotice"))
    second, release_second = stage_writer(lock_table("receipt_order"))
    timer = threading.Timer(0.4, release_first.set)
    timer.start()
    try:
        started = time.monotonic()
        notices.send_after_commit([notice.pk])
        elapsed = time.monotonic() - started
    finally:
        release_first.set()
        release_second.set()
        first.result()
        second.result()
    assert elapsed < 0.6 + 0.3
    assert mail.outbox == []
    notice.refresh_from_db()
    assert (notice.status, notice.attempts) == (Status.PENDING, 0)
    # The settings were local to the claim's transaction: nothing leaked into this connection.
    with connection.cursor() as cursor:
        cursor.execute("SHOW statement_timeout")
        assert cursor.fetchone()[0] == "0"
        cursor.execute("SHOW lock_timeout")
        assert cursor.fetchone()[0] == "0"
    notices.send_waiting()
    notice.refresh_from_db()
    assert notice.status == Status.SENT


@pytest.mark.django_db(transaction=True)
def test_the_outcome_of_a_message_already_attempted_is_recorded_after_the_budget_is_spent(
    lab, mailer, people, receipt_data, settings, monkeypatch
):
    settings.CLIENT_NOTICE_INLINE_SECONDS = 0
    receive(people, receipt_data)
    ClientNotice.objects.filter(recipient=people["bob"]).delete()
    notice = ClientNotice.objects.get()
    settings.CLIENT_NOTICE_INLINE_SECONDS = 0.3
    real = locmem.EmailBackend.send_messages
    holders = []

    def slow_send(self, messages):
        sent = real(self, messages)
        # The message is out; the budget runs out while the notice table is busy for 0.5 s.
        holders.append(stage_writer(lock_table("core_clientnotice")))
        threading.Timer(0.5, holders[0][1].set).start()
        time.sleep(0.4)
        return sent

    monkeypatch.setattr(locmem.EmailBackend, "send_messages", slow_send)
    notices.send_after_commit([notice.pk])
    holders[0][1].set()
    holders[0][0].result()
    monkeypatch.undo()
    notice.refresh_from_db()
    assert notice.status == Status.SENT and notice.claimed_at is None
    assert len(mail.outbox) == 1
    ClientNotice.objects.filter(pk=notice.pk).update(claimed_at=None)
    notices.send_waiting()
    assert len(mail.outbox) == 1  # no second delivery by the command


@pytest.mark.django_db(transaction=True)
def test_a_claim_that_cannot_be_handed_back_is_left_and_ages_out_without_delay(
    lab, mailer, people, receipt_data, settings, monkeypatch
):
    settings.CLIENT_NOTICE_INLINE_SECONDS = 0
    receive(people, receipt_data)
    ClientNotice.objects.filter(recipient=people["bob"]).delete()
    notice = ClientNotice.objects.get()
    settings.CLIENT_NOTICE_INLINE_SECONDS = 0.4
    holders = []
    real = locmem.EmailBackend.open

    def slow_open(self):
        # The claim has committed; now the notice table is held, and the handshake runs past the
        # budget, so the claim has to be handed back while the table is locked.
        holders.append(stage_writer(lock_table("core_clientnotice")))
        time.sleep(0.6)
        return real(self)

    monkeypatch.setattr(locmem.EmailBackend, "open", slow_open)
    started = time.monotonic()
    notices.send_after_commit([notice.pk])
    elapsed = time.monotonic() - started
    future, released = holders[0]
    released.set()
    future.result()
    assert elapsed < 0.6 + 0.4  # the hand-back did not wait for the lock
    assert mail.outbox == []
    monkeypatch.undo()
    notice.refresh_from_db()
    assert notice.status == Status.SENDING and notice.claimed_at  # left claimed
    notices.send_waiting()
    assert mail.outbox == []  # not retryable before the stale limit
    ClientNotice.objects.filter(pk=notice.pk).update(
        claimed_at=timezone.now() - notices.CLAIM_LIMIT - timedelta(seconds=5)
    )
    notices.send_waiting()
    notice.refresh_from_db()
    assert notice.status == Status.SENT and len(mail.outbox) == 1


@pytest.mark.django_db(transaction=True)
def test_a_receipt_that_starts_after_the_reversal_guard_loses_nothing_whichever_side_stops(
    lab, mailer, people, receipt_data, no_inline, monkeypatch, restore_schema
):
    """Contract: reversing a migration needs a stopped application. This asserts only what the
    guard promises on a live one: nothing recorded is lost and the data is consistent."""
    from django.db.backends.postgresql.schema import DatabaseSchemaEditor

    Lab.objects.filter(pk=1).update(
        notify_samples_received=False,
        notify_receipt_decision=False,
        notify_report_issued=False,
        notify_report_amended=False,
    )
    before = receive(people, receipt_data, coc_reference="BEFORE", client_sample_id="BEFORE")
    stage_core_0007()
    guard_holds, proceed = threading.Event(), threading.Event()
    real = DatabaseSchemaEditor.delete_model

    def paused(self, model):
        if model._meta.model_name == "clientnotice":
            guard_holds.set()
            proceed.wait(20)
        return real(self, model)

    monkeypatch.setattr(DatabaseSchemaEditor, "delete_model", paused)

    def attempt(job):
        try:
            return job()
        except Exception as error:  # a deadlock, a missing column, a lock timeout: all allowed
            return error
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        reversal = pool.submit(attempt, reverse_core_0007)
        assert guard_holds.wait(20)
        receipt = pool.submit(
            attempt,
            lambda: receive(
                people, receipt_data, coc_reference="DURING", client_sample_id="DURING"
            ),
        )
        time.sleep(0.8)
        proceed.set()
        reversal.result()
        receipt.result()
    MigrationExecutor(connection).migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())
    from receipt.models import Sample

    samples = set(Sample.objects.values_list("client_sample_id", flat=True))
    received_events = AuditEvent.objects.filter(action="sample.received").count()
    assert "BEFORE" in samples  # nothing recorded earlier was lost
    assert before.pk in set(Sample.objects.values_list("pk", flat=True))
    assert len(samples) == received_events  # each sample has its audit event, and no more
    assert Lab.objects.filter(pk=1).exists() and not ClientNotice.objects.exists()


# --- N4: sent only when the backend accepted the message -------------------------------------


def test_a_backend_that_accepts_nothing_leaves_the_notice_failed_and_retryable(
    lab, mailer, people, receipt_data, no_inline, monkeypatch
):
    receive(people, receipt_data)
    monkeypatch.setattr(LOCMEM, lambda self, messages: 0)
    notices.send_waiting()
    rows = ClientNotice.objects.all()
    assert {n.status for n in rows} == {Status.FAILED}
    assert all("accepted 0 of 1" in n.last_error and not n.sent_at for n in rows)
    monkeypatch.undo()
    notices.send_waiting()
    assert {n.status for n in ClientNotice.objects.all()} == {Status.SENT}


# --- N5: a cleared hold ----------------------------------------------------------------------


def disposition(people, sample, value, reason):
    sample.refresh_from_db()
    change_disposition(
        actor=people["custodian"],
        sample_id=sample.pk,
        expected_revision=sample.revision,
        disposition=value,
        reason=reason,
    )


def test_a_notice_for_a_cleared_hold_is_not_sent(lab, mailer, people, receipt_data, no_inline):
    sample = receive(people, receipt_data, disposition="hold", disposition_note="Wrong bottle")
    disposition(people, sample, "proceed", "Client agreed")
    notices.send_waiting()
    decisions = ClientNotice.objects.filter(kind=Kind.RECEIPT_DECISION)
    assert {n.status for n in decisions} == {Status.SKIPPED}
    assert all("no longer on hold" in n.last_error for n in decisions)
    assert not any("on hold" in m.body for m in mail.outbox)
    assert {m.subject.split(":")[1].strip()[:8] for m in mail.outbox} == {"samples "}


def test_an_older_notice_before_a_cleared_hold_and_a_new_hold_is_skipped(
    lab, mailer, people, receipt_data, no_inline
):
    sample = receive(people, receipt_data, disposition="hold", disposition_note="Wrong bottle")
    first = set(
        ClientNotice.objects.filter(kind=Kind.RECEIPT_DECISION).values_list("pk", flat=True)
    )
    disposition(people, sample, "proceed", "Client agreed")
    disposition(people, sample, "hold", "A second problem")
    notices.send_waiting()
    old = ClientNotice.objects.filter(pk__in=first)
    new = ClientNotice.objects.filter(kind=Kind.RECEIPT_DECISION).exclude(pk__in=first)
    assert {n.status for n in old} == {Status.SKIPPED}
    assert {n.status for n in new} == {Status.SENT}
    assert [m for m in mail.outbox if "decision" in m.subject].__len__() == 2


# --- N6: the disabled path adds no query -----------------------------------------------------


def queries(job):
    with CaptureQueriesContext(connection) as captured:
        job()
    return len(captured)


@pytest.fixture(params=["every kind off", "email not configured"])
def disabled(request, lab, settings, mailer):
    if request.param == "every kind off":
        Lab.objects.filter(pk=1).update(
            notify_samples_received=False,
            notify_receipt_decision=False,
            notify_report_issued=False,
            notify_report_amended=False,
        )
    else:
        settings.EMAIL_BACKEND = "django.core.mail.backends.dummy.EmailBackend"
        settings.PUBLIC_BASE_URL = "https://lims.example.invalid"
    return request.param


def without_hooks(monkeypatch):
    for name in ("raise_samples_received", "raise_receipt_decision", "raise_report_version"):
        monkeypatch.setattr(notices, name, lambda **kwargs: None)


def test_receipt_and_hold_hooks_add_no_query_when_disabled(
    disabled, people, receipt_data, monkeypatch
):
    def received(name, **overrides):
        return queries(
            lambda: receive(
                people, receipt_data, coc_reference=name, client_sample_id=name, **overrides
            )
        )

    receive(people, receipt_data, coc_reference="WARM-UP", client_sample_id="WARM-UP")
    for overrides in (
        {"disposition": "proceed", "disposition_note": ""},
        {"disposition": "hold", "disposition_note": "Wrong bottle"},
    ):
        with monkeypatch.context() as patch:
            without_hooks(patch)
            baseline = received(f"A{overrides['disposition']}", **overrides)
        assert received(f"B{overrides['disposition']}", **overrides) == baseline, overrides
    sample = receive(people, receipt_data, coc_reference="C", client_sample_id="C")
    other = receive(people, receipt_data, coc_reference="D", client_sample_id="D")
    with monkeypatch.context() as patch:
        without_hooks(patch)
        baseline = queries(lambda: disposition(people, sample, "hold", "Wrong bottle"))
    assert queries(lambda: disposition(people, other, "hold", "Wrong bottle")) == baseline
    assert not ClientNotice.objects.exists()


# --- N7: the opt-out across two sessions -----------------------------------------------------


def test_an_opt_out_saved_from_a_stale_session_still_reaches_storage_and_delivery(
    lab, mailer, people, receipt_data, no_inline
):
    receive(people, receipt_data)  # ann and bob each have a samples-received notice waiting
    url = reverse("account_notices_edit")
    everything = ["samples_received", "receipt_decision", "report_issued", "report_amended"]
    without_samples = [k for k in everything if k != "samples_received"]
    session_a, session_b = Browser(), Browser()
    for session in (session_a, session_b):
        session.force_login(people["ann"])
        assert session.get(url).status_code == 200
    assert session_a.post(url, {"send": without_samples}).status_code == 302  # opts out
    assert notices.opted_out_kinds(people["ann"]) == {"samples_received"}
    assert session_b.post(url, {"send": everything}).status_code == 302  # opts back in
    assert notices.opted_out_kinds(people["ann"]) == set()
    # Session A still believes the opt-out is stored, and saves it again.
    assert session_a.post(url, {"send": without_samples}).status_code == 302
    assert UserPreference.objects.filter(user=people["ann"], key=notices.OPT_OUT_KEY).exists()
    assert notices.opted_out_kinds(people["ann"]) == {"samples_received"}
    assert not UserPreference.objects.filter(user=people["bob"]).exists()
    notices.send_waiting()
    ann = ClientNotice.objects.get(recipient=people["ann"])
    assert ann.status == Status.SKIPPED and "turned this notice off" in ann.last_error
    assert ClientNotice.objects.get(recipient=people["bob"]).status == Status.SENT
