"""Client email notices raised by report release: issued, amended, the release transaction and
what the message may contain. Receipt triggers and the pages are in tests/test_client_notices.py."""

from smtplib import SMTPException

import pytest
from django.core import mail
from django.db import transaction

from analytical import services as analytical
from core.models import AuditEvent, ClientNotice, Lab
from reporting.models import ReportVersion

from .conftest import make_user
from .test_release import correct, release

Kind = ClientNotice.Kind
Status = ClientNotice.Status


@pytest.fixture
def mailer(settings, world):
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.PUBLIC_BASE_URL = "https://lims.example.invalid"
    Lab.objects.filter(pk=1).update(
        notify_report_issued=True,
        notify_report_amended=True,
        notify_samples_received=True,
        notify_receipt_decision=True,
    )
    mail.outbox.clear()
    return mail.outbox


def amend(world, people):
    revision = correct(world["sample_a"], people, "0.048")
    analytical.submit_result(actor=people["analyst"], revision_id=revision.pk)
    analytical.approve_result(actor=people["reviewer"], revision_id=revision.pk)
    return release(world["report_a"], people["approver2"], reason="Corrected lead result")


def test_issuing_a_report_notices_only_that_clients_users_after_commit(
    world, people, mailer, django_capture_on_commit_callbacks
):
    colleague = make_user("colleague_a", client=world["client_a"])
    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        version = release(world["report_a"], people["approver"])
    assert mailer == []  # nothing is sent inside the release transaction
    rows = ClientNotice.objects.all()
    assert {(n.kind, n.recipient.username, n.report_version_id) for n in rows} == {
        (Kind.REPORT_ISSUED, "client_a", version.pk),
        (Kind.REPORT_ISSUED, colleague.username, version.pk),
    }
    for callback in callbacks:
        callback()
    assert sorted(address for m in mailer for address in m.to) == sorted(
        [world["user_a"].email, colleague.email]
    )
    message = mailer[0]
    assert f"RPT-{world['report_a'].pk:06d}" in message.subject
    assert f"/portal/reports/{world['report_a'].pk}/" in message.body
    assert "version 1" in message.body
    assert not ClientNotice.objects.filter(recipient=world["user_b"]).exists()


def test_amending_a_report_sends_the_amended_notice_and_no_results(
    world, people, mailer, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        release(world["report_a"], people["approver"])
    mailer.clear()
    with django_capture_on_commit_callbacks(execute=True):
        version = amend(world, people)
    amended = ClientNotice.objects.get(kind=Kind.REPORT_AMENDED)
    assert amended.report_version_id == version.pk and amended.status == Status.SENT
    (message,) = mailer
    assert "amended" in message.subject and "version 2" in message.body
    assert "replaces version 1" in message.body
    # No result value, limit, unit, analyte, amendment reason or attachment is in any message.
    sent = [*mailer]
    for text in ("0.048", "0.050", "0.010", "mg/L", "Lead", "Corrected lead result"):
        assert all(text not in m.subject and text not in m.body for m in sent), text
    assert all(m.attachments == [] for m in sent)


def test_a_failed_release_leaves_no_notice(
    world, people, mailer, monkeypatch, django_capture_on_commit_callbacks
):
    from reporting import services

    def broken(snapshot, *, preview=False):
        raise RuntimeError("renderer failed")

    monkeypatch.setattr(services, "render_pdf", broken)
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        with pytest.raises(RuntimeError):
            release(world["report_a"], people["approver"])
    assert callbacks == [] and not ClientNotice.objects.exists() and mailer == []

    monkeypatch.undo()
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        with pytest.raises(RuntimeError):
            with transaction.atomic():
                release(world["report_a"], people["approver"])
                raise RuntimeError("something later in the same transaction failed")
    assert callbacks == [] and not ClientNotice.objects.exists() and mailer == []
    assert not ReportVersion.objects.exists()


def test_a_broken_mail_server_does_not_fail_or_undo_the_release(
    world, people, mailer, monkeypatch, django_capture_on_commit_callbacks
):
    def refuse(self, messages):
        raise SMTPException("Connection timed out")

    monkeypatch.setattr("django.core.mail.backends.locmem.EmailBackend.send_messages", refuse)
    with django_capture_on_commit_callbacks(execute=True):
        version = release(world["report_a"], people["approver"])
    assert ReportVersion.objects.filter(pk=version.pk).exists()
    assert AuditEvent.objects.filter(action="report.released").count() == 1
    notice = ClientNotice.objects.get()
    assert notice.status == Status.FAILED and "timed out" in notice.last_error


def test_report_notices_are_off_until_turned_on(
    world, people, settings, django_capture_on_commit_callbacks
):
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.PUBLIC_BASE_URL = "https://lims.example.invalid"
    mail.outbox.clear()
    with django_capture_on_commit_callbacks(execute=True):
        release(world["report_a"], people["approver"])
    assert not ClientNotice.objects.exists() and mail.outbox == []
    Lab.objects.filter(pk=1).update(notify_report_issued=True)  # amended stays off
    with django_capture_on_commit_callbacks(execute=True):
        amend(world, people)
    assert not ClientNotice.objects.exists()


def test_a_report_notice_is_checked_again_against_the_clients_ownership(
    world, people, mailer, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=False):
        release(world["report_a"], people["approver"])
    # The recipient moves to the other client before the message goes out.
    type(world["user_a"]).objects.filter(pk=world["user_a"].pk).update(client=world["client_b"])
    from core import notices

    notices.send_waiting()
    notice = ClientNotice.objects.get()
    assert notice.status == Status.SKIPPED and mailer == []


@pytest.mark.parametrize("disabled", ["every kind off", "email not configured"])
def test_the_release_hook_adds_no_query_when_disabled(
    world, people, settings, monkeypatch, disabled
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from core import notices

    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.PUBLIC_BASE_URL = "https://lims.example.invalid"
    if disabled == "every kind off":
        Lab.objects.filter(pk=1).update(
            notify_report_issued=False,
            notify_report_amended=False,
            notify_samples_received=False,
            notify_receipt_decision=False,
        )
    else:
        Lab.objects.filter(pk=1).update(notify_report_issued=True)
        settings.EMAIL_BACKEND = "django.core.mail.backends.dummy.EmailBackend"

    def counted(report):
        with CaptureQueriesContext(connection) as captured:
            release(report, people["approver"])
        return len(captured)

    with monkeypatch.context() as patch:
        patch.setattr(notices, "raise_report_version", lambda **kwargs: None)
        baseline = counted(world["report_a"])
    assert counted(world["report_b"]) == baseline
    assert not ClientNotice.objects.exists()
