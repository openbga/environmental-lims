"""Email notices to client users: samples received, a receipt problem that needs the client's
decision, a report issued and a report amended.

How it works, and what it deliberately does not do:

* A notice is a `ClientNotice` row written in the transaction of the event that causes it
  (`raise_*`, called from receipt and report release), so an event never commits without its
  notice or the reverse. Nothing is sent inside that transaction: `transaction.on_commit` starts
  one bounded attempt afterwards, and a failure there is recorded on the notice, never raised.
  There is no queue or scheduler. Staff send a failed notice again from the Client notices page,
  and `manage.py send_client_notices` sends what is pending or failed.
* A notice is unique per kind, event and recipient, so a repeated or concurrent request cannot
  create a second one.
* Everything is off until the admin role turns each kind on (`Lab.notify_*`), and nothing is
  written while email is not configured (the dummy backend or no public address).
* Recipients are the active client portal users of the client who have an address and have not
  switched the kind off for themselves (`UserPreference` key `notices.off`). They are chosen
  when the event commits and checked again when the message is sent, so an account deactivated,
  moved or opted out in between receives nothing. No address typed on a client or contact record
  is mailed, and staff are not emailed.
* The message is built when it is sent, from current records, and carries no result, limit,
  amendment reason, discrepancy text or attachment: the laboratory's name, the client's own
  identifiers, what happened and when, and a link to a portal page that requires sign-in and
  applies the client ownership rules.
"""

import logging
from contextlib import contextmanager, nullcontext
from datetime import datetime, time, timedelta
from time import monotonic
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.mail import EmailMessage, get_connection
from django.db import OperationalError, connection, transaction
from django.db.models import Exists, Q
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from accounts.roles import has_role, require_role

from .audit import record_event
from .concurrency import check_original_state, record_token
from .models import AuditEvent, ClientNotice, Lab, UserPreference
from .workspaces import _database_lab, current_lab_id, selected_lab_id

logger = logging.getLogger(__name__)

# Who sees the Client notices page and sends a failed notice again; only admin changes the switches.
NOTICE_ROLES = ("admin", "project_manager")
SETTINGS_ROLES = ("admin",)
OPT_OUT_KEY = "notices.off"  # UserPreference value: the list of kinds this user switched off
SEND_TIMEOUT = 10  # seconds the mail server may take to answer one operation (no budget)
OUTCOME_TIMEOUT_MS = 2000  # lock and statement allowance for recording an outcome in a request
MIN_LOCK_WAIT_MS = 50  # floor of the table-lock wait of a request's claim
MIN_TRANSPORT_TIMEOUT = 1.0  # floor of the operation timeout given to a budgeted connection
CLAIM_LIMIT = timedelta(minutes=10)  # a Sending claim older than this is retried
ERROR_LIMIT = 500
SAMPLE_LIST_LIMIT = 20
DUMMY_BACKEND = "django.core.mail.backends.dummy.EmailBackend"

Kind = ClientNotice.Kind
Status = ClientNotice.Status
# kind: Lab field that switches it on
SWITCHES = {
    Kind.SAMPLES_RECEIVED: "notify_samples_received",
    Kind.RECEIPT_DECISION: "notify_receipt_decision",
    Kind.REPORT_ISSUED: "notify_report_issued",
    Kind.REPORT_AMENDED: "notify_report_amended",
}
# What each kind tells the client, for the portal preference page and the staff list.
KIND_DESCRIPTIONS = {
    Kind.SAMPLES_RECEIVED: "The laboratory received samples for one of your orders.",
    Kind.RECEIPT_DECISION: "A problem found at receipt holds a sample until you decide.",
    Kind.REPORT_ISSUED: "A report was issued for one of your projects.",
    Kind.REPORT_AMENDED: "A new version replaced an issued report.",
}
# The list's Notice column; the filter and the settings use the full labels.
SHORT_KIND_LABELS = {
    Kind.SAMPLES_RECEIVED: "Samples received",
    Kind.RECEIPT_DECISION: "Needs a decision",
    Kind.REPORT_ISSUED: "Report issued",
    Kind.REPORT_AMENDED: "Report amended",
}
# status: tone of its badge
STATUS_TONES = {
    Status.PENDING: "info",
    Status.SENDING: "progress",
    Status.SENT: "success",
    Status.FAILED: "danger",
    Status.SKIPPED: "neutral",
}


def can_view(user):
    return has_role(user, *NOTICE_ROLES)


def can_change_settings(user):
    return has_role(user, *SETTINGS_ROLES)


def delivery_problem():
    """Why no notice can be sent from this deployment, or None when email is configured."""
    if settings.EMAIL_BACKEND == DUMMY_BACKEND:
        return "Email is not configured for this deployment: no email backend is set."
    if not settings.PUBLIC_BASE_URL:
        return "Email is not configured for this deployment: its public web address is not set."
    return None


def switched_on(lab, kind):
    return bool(lab is not None and getattr(lab, SWITCHES[kind]))


def lab_switches(lab):
    return {kind: switched_on(lab, kind) for kind in SWITCHES}


# --- settings -------------------------------------------------------------------------------


@transaction.atomic
def save_settings(*, actor, values, expected_state):
    """Turn each notice kind on or off. `values` maps kind to a bool; the token is required."""
    require_role(actor, *SETTINGS_ROLES)
    if not expected_state:
        raise ValidationError("Reload the page before saving: it carries no record of its state.")
    lab = Lab.objects.select_for_update().filter(pk=current_lab_id()).first()
    if lab is None:
        raise ValidationError("The laboratory is not set up yet. Run setup_lab first.")
    check_original_state(lab, expected_state)
    fields = list(SWITCHES.values())
    before = {name: getattr(lab, name) for name in fields}
    for kind, name in SWITCHES.items():
        if kind in values:
            setattr(lab, name, bool(values[kind]))
    after = {name: getattr(lab, name) for name in fields}
    if after == before:
        return lab, False
    lab.save(update_fields=fields)
    record_event(actor=actor, action="lab.notices_changed", obj=lab, before=before, after=after)
    return lab, True


# --- raising --------------------------------------------------------------------------------


def recipients(client_id, kind):
    """Active portal users of the client who have an address and keep this kind switched on."""
    opted_out = UserPreference.objects.filter(key=OPT_OUT_KEY, value__contains=[kind]).values(
        "user_id"
    )
    return (
        User.objects.filter(client_id=client_id, is_active=True)
        .exclude(email="")
        .exclude(pk__in=opted_out)
        .order_by("pk")
    )


class _InlineSender:
    """The one after-commit callback of a transaction: it holds every new notice of the request,
    so the whole request shares a single delivery time budget."""

    def __init__(self):
        self.lab_id = selected_lab_id()
        self.ids = []
        self.fired = False

    def __call__(self):
        self.fired = True
        send_after_commit(self.ids, lab_id=self.lab_id)


def _register_inline(ids):
    if settings.CLIENT_NOTICE_INLINE_SECONDS <= 0:
        return  # prompt delivery is off: the command and Send again deliver
    for _savepoints, callback, *_ in connection.run_on_commit:
        if (
            isinstance(callback, _InlineSender)
            and not callback.fired
            and callback.lab_id == selected_lab_id()
        ):
            callback.ids.extend(i for i in ids if i not in callback.ids)
            return
    sender = _InlineSender()
    sender.ids.extend(ids)
    transaction.on_commit(sender)


def any_kind_on():
    """An expression for the query that already reads an order or sample: whether any notice is
    switched on. The hooks then cost no query of their own while every kind is off."""
    return Exists(
        Lab.objects.filter(pk=current_lab_id()).filter(
            Q(notify_samples_received=True)
            | Q(notify_receipt_decision=True)
            | Q(notify_report_issued=True)
            | Q(notify_report_amended=True)
        )
    )


def _raise(kind, *, known, client_id, subject_ref, occurred_at, **subject):
    """Record this event's notice for each recipient, then send after the transaction commits.

    `known` is what the caller already knows of the settings: False (nothing is on), the Lab row
    it holds, or True / None (read it). `client_id` is a function and `subject_ref` a function of
    the laboratory row, so a disabled hook reads and traverses nothing.
    """
    if not connection.in_atomic_block:
        raise RuntimeError("Notices must be recorded in the transaction of their event.")
    if known is False or delivery_problem():
        return
    lab = known if isinstance(known, Lab) else Lab.objects.filter(pk=current_lab_id()).first()
    if not switched_on(lab, kind):
        return
    client_id = client_id()
    subject_ref = subject_ref(lab) if callable(subject_ref) else subject_ref
    users = list(recipients(client_id, kind))
    if not users:
        return
    ClientNotice.objects.bulk_create(
        [
            ClientNotice(
                kind=kind,
                subject_ref=subject_ref,
                client_id=client_id,
                recipient=user,
                occurred_at=occurred_at,
                **subject,
            )
            for user in users
        ],
        ignore_conflicts=True,  # the unique constraint makes a repeat a no-op
    )
    ids = list(
        ClientNotice.objects.filter(
            kind=kind,
            subject_ref=subject_ref,
            recipient__in=users,
            status=Status.PENDING,
        )
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    if ids:
        _register_inline(ids)


def lab_day(occurred_at, lab):
    zone = ZoneInfo(lab.timezone)
    return timezone.localtime(occurred_at, zone).date()


def raise_samples_received(*, order, received_at, known=None):
    """One notice per order and receipt day, however many samples are received that day."""
    _raise(
        Kind.SAMPLES_RECEIVED,
        known=known,
        client_id=lambda: order.project.client_id,
        subject_ref=lambda lab: f"order:{order.pk}:{lab_day(received_at, lab).isoformat()}",
        occurred_at=received_at,
        order=order,
    )


def raise_receipt_decision(*, sample, audit_event, known=None):
    """A sample held at receipt, or put on hold later; one notice per disposition event."""
    _raise(
        Kind.RECEIPT_DECISION,
        known=known,
        client_id=lambda: sample.order.project.client_id,
        subject_ref=f"audit:{audit_event.pk}",
        occurred_at=audit_event.occurred_at,
        sample=sample,
    )


def raise_report_version(*, version, amended, known=None):
    _raise(
        Kind.REPORT_AMENDED if amended else Kind.REPORT_ISSUED,
        known=known,
        client_id=lambda: version.report.project.client_id,
        subject_ref=f"version:{version.pk}",
        occurred_at=version.released_at,
        report_version=version,
    )


# --- sending --------------------------------------------------------------------------------


def _subject_client_id(notice):
    if notice.order_id:
        return notice.order.project.client_id
    if notice.sample_id:
        return notice.sample.order.project.client_id
    return notice.report_version.report.project.client_id


def ineligible_reason(notice, user, lab, sample):
    """Why this notice must not go out now, or None. Called by the claim, which holds the notice,
    the recipient and (for a receipt decision) the sample locked.

    A receipt decision is also obsolete when the hold it announced is over: the sample is no
    longer on hold, or a later disposition change followed it (so a newer hold has its own notice).
    """
    if not user.is_active:
        return "The recipient's account is no longer active."
    if user.client_id != notice.client_id or _subject_client_id(notice) != notice.client_id:
        return "The recipient no longer belongs to the client this notice is about."
    if not user.email:
        return "The recipient has no email address."
    if not switched_on(lab, notice.kind):
        return "The laboratory has turned this notice off."
    if UserPreference.objects.filter(
        user=user, key=OPT_OUT_KEY, value__contains=[notice.kind]
    ).exists():
        return "The recipient turned this notice off."
    if notice.kind == Kind.RECEIPT_DECISION:
        later_change = AuditEvent.objects.filter(
            object_type="receipt.sample",
            object_id=str(sample.pk),
            action="sample.disposition_changed",
            occurred_at__gt=notice.occurred_at,
        ).exists()
        if sample.disposition != sample.Disposition.HOLD or later_change:
            return "The sample is no longer on hold for this decision."
    return None


def _portal_url(name, *args, query=None):
    return settings.PUBLIC_BASE_URL.rstrip("/") + reverse(name, args=args, query=query)


def _stamp(moment, zone):
    return timezone.localtime(moment, zone).strftime("%Y-%m-%d %H:%M %Z")


def _clean_line(text):
    return " ".join(str(text).split())


def build_message(notice, lab, address):
    """The email for a notice: its recipient, a one-line subject and a plain-text body."""
    from receipt.models import Sample

    zone = ZoneInfo(lab.timezone)
    when = _stamp(notice.occurred_at, zone)
    name = _clean_line(lab.name)
    selection = {"laboratory": lab.pk} if Lab.objects.exclude(pk=1).exists() else {}
    if notice.kind == Kind.SAMPLES_RECEIVED:
        order = notice.order
        day = lab_day(notice.occurred_at, lab)
        start = datetime.combine(day, time.min, tzinfo=zone)
        ids = list(
            Sample.objects.filter(
                order=order, received_at__gte=start, received_at__lt=start + timedelta(days=1)
            )
            .order_by("received_at", "pk")
            .values_list("client_sample_id", flat=True)
        )
        shown = [f"  - {_clean_line(item)}" for item in ids[:SAMPLE_LIST_LIMIT]]
        if len(ids) > SAMPLE_LIST_LIMIT:
            shown.append(f"  - and {len(ids) - SAMPLE_LIST_LIMIT} more")
        reference = _clean_line(order.coc_reference)
        subject = f"{name}: samples received for order {reference}"
        lines = [
            f"{name} received samples for your order {reference} on {day.isoformat()}.",
            "",
            f"Your sample IDs received that day, as of this message ({len(ids)}):",
            *shown,
            "",
            "See their status in the client portal (sign-in required):",
            _portal_url("portal:sample-list", query=selection),
        ]
    elif notice.kind == Kind.RECEIPT_DECISION:
        sample = notice.sample
        reference = _clean_line(sample.order.coc_reference)
        subject = f"{name}: a sample needs your decision (order {reference})"
        lines = [
            f"On {when}, {name} placed your sample {_clean_line(sample.client_sample_id)} "
            f"for order {reference} on hold because of a problem that needs your decision.",
            "The sample is on hold until the laboratory hears from you.",
            "",
            "See the sample's status in the client portal (sign-in required):",
            _portal_url("portal:sample-list", query={**selection, "status": "on_hold"}),
            "",
            *_contact_lines(lab, "Contact the laboratory to decide"),
        ]
    else:
        version = notice.report_version
        number = version.report.number
        amended = notice.kind == Kind.REPORT_AMENDED
        if amended:
            subject = f"{name}: report {number} amended (version {version.number})"
            lines = [
                f"{name} issued version {version.number} of report {number} on {when}.",
                f"It replaces version {version.number - 1}.",
            ]
        else:
            subject = f"{name}: report {number} issued"
            lines = [f"{name} issued version {version.number} of report {number} on {when}."]
        lines += [
            "",
            "Open the report in the client portal (sign-in required):",
            _portal_url("portal:report-detail", version.report_id, query=selection),
        ]
    if selection:
        lines += ["", f"If another laboratory is open, confirm the switch to {name}."]
    lines += [
        "",
        f"You receive this because you have an account for {_clean_line(notice.client.name)} "
        "in the laboratory's client portal. It holds no results. To stop these messages, "
        "turn this notice off under Email notices in the portal:",
        _portal_url("account_notices", query=selection),
    ]
    return EmailMessage(
        subject=_clean_line(subject)[:200],
        body="\n".join(lines) + "\n",
        to=[address],
    )


def _contact_lines(lab, lead):
    contact = [_clean_line(value) for value in (lab.phone, lab.email) if value]
    if contact:
        return [f"{lead} how to proceed: {', '.join(contact)}."]
    return [f"{lead} how to proceed."]


def _claim(
    notice_id, statuses, *, stale, actor, expected_state, wait=True, deadline=None, lab_id=None
):
    """Take one notice for sending, in one short transaction. Returns (notice, message), where
    the message is None when the notice was marked Not sent, or None when it cannot be taken.

    Locks, always in this order: the notice, its recipient, and for a receipt decision its sample.
    It then rechecks everything that decides delivery, copies the address that will be used onto
    the notice, builds the message and marks the notice Sending with the time. Transport happens
    after this commits, so an account change that commits after the claim counts as after the
    send. Only one claimant can hold a notice, so the after-commit sender, Send again and the
    command exclude each other.

    The recipient is locked FOR NO KEY UPDATE: that still serializes account edits but lets the
    deferred foreign-key check of a concurrent insert of new notices (a sample put on hold again)
    proceed instead of deadlocking with this claim. With `wait=False` (the sender that runs inside
    a request) no lock is waited for: a contended notice stays as it was for the command. With a
    `deadline` (a monotonic time) nothing is marked Sending once it has passed.
    """
    if wait:
        return _claim_locked(
            notice_id,
            statuses,
            stale,
            actor,
            expected_state,
            wait=True,
            deadline=deadline,
            lab_id=lab_id,
        )
    try:
        with _budgeted_statements(deadline, stop_when_spent=True):
            return _claim_locked(
                notice_id,
                statuses,
                stale,
                actor,
                expected_state,
                wait=False,
                deadline=deadline,
                lab_id=lab_id,
            )
    except OperationalError, _BudgetSpent:
        # A lock is held elsewhere, or the budget is spent: the notice stays as it was for the
        # command. Row locks are never waited for (NOWAIT, SKIP LOCKED) and every statement may
        # wait for a table lock only as long as the budget has left.
        return None


def _claim_locked(notice_id, statuses, stale, actor, expected_state, *, wait, deadline, lab_id):
    from receipt.models import Sample

    now = timezone.now()
    # Inline callbacks run after the original transaction has released its
    # selection. Reopen only the originating lab inside each short transaction.
    with transaction.atomic(), _database_lab(lab_id) if lab_id else nullcontext():
        taken = Q(status__in=statuses)
        if stale:  # a claim older than the limit is a sender that died mid-send
            taken |= Q(status=Status.SENDING, claimed_at__lt=now - CLAIM_LIMIT)
        notice = (
            ClientNotice.objects.select_for_update(skip_locked=True, of=("self",))
            .select_related(
                "client",
                "order__project",
                "sample__order__project",
                "report_version__report__project",
            )
            .filter(taken, pk=notice_id)
            .first()
        )
        if notice is None or (expected_state and record_token(notice) != expected_state):
            return None
        notice.prior_state = {
            "status": notice.status,
            "attempts": notice.attempts,
            "last_attempt_at": notice.last_attempt_at,
            "sent_to": notice.sent_to,
            "last_error": notice.last_error,
        }
        user = User.objects.select_for_update(nowait=not wait, no_key=True).get(
            pk=notice.recipient_id
        )
        sample = (
            Sample.objects.select_for_update(nowait=not wait).get(pk=notice.sample_id)
            if notice.sample_id
            else None
        )
        lab = Lab.objects.filter(pk=notice.workspace_id).first()
        before = {"status": notice.status, "attempts": notice.attempts}
        reason = (
            ineligible_reason(notice, user, lab, sample) if lab else "The laboratory is not set up."
        )
        notice.last_attempt_at = now
        if reason:
            notice.status, notice.last_error, notice.claimed_at = Status.SKIPPED, reason, None
            notice.save()
            if actor is not None:
                record_event(
                    actor=actor,
                    action="client_notice.resent",
                    obj=notice,
                    before=before,
                    after={"status": notice.status, "attempts": notice.attempts},
                    reason=reason,
                )
            return notice, None
        message = build_message(notice, lab, user.email)
        if deadline is not None and monotonic() >= deadline:
            return None  # the request's budget ran out during the claim: nothing is marked
        notice.status, notice.claimed_at = Status.SENDING, now
        notice.attempts += 1
        notice.sent_to, notice.last_error = user.email, ""
        notice.save()
        if actor is not None:
            record_event(
                actor=actor,
                action="client_notice.resend_started",
                obj=notice,
                before=before,
                after={"status": notice.status, "attempts": notice.attempts},
            )
        return notice, message


def _finish(notice, error, actor, deadline=None):
    """Record the outcome of a send in a second short transaction. Returns the notice, or None
    when the claim was lost (it grew older than the limit and another sender took the notice), or
    when, inside a request, a lock could not be had within OUTCOME_TIMEOUT_MS (the claim then
    ages out and the command sends the notice again)."""
    try:
        # Recording the outcome of a message already attempted must not be cut short by a spent
        # budget (a lost record would be sent again by the stale-claim rule): inside a request it
        # gets its own fixed allowance instead of the time left.
        with _fixed_statement_timeouts(OUTCOME_TIMEOUT_MS if deadline is not None else None):
            return _finish_locked(notice, error, actor)
    except OperationalError:
        logger.warning(
            "Client notice %s: outcome not recorded (lock wait); claim will age out", notice.pk
        )
        return None


def _finish_locked(notice, error, actor):
    with transaction.atomic(), _database_lab(notice.workspace_id):
        row = (
            ClientNotice.objects.select_for_update()
            .filter(pk=notice.pk, status=Status.SENDING, claimed_at=notice.claimed_at)
            .first()
        )
        if row is None:
            logger.warning("Client notice %s was taken over by another sender", notice.pk)
            return None
        now = timezone.now()
        if error:
            row.status, row.last_error = Status.FAILED, error[:ERROR_LIMIT]
        else:
            row.status, row.last_error, row.sent_at = Status.SENT, "", now
        row.claimed_at = None
        row.save()
        if actor is not None:
            record_event(
                actor=actor,
                action="client_notice.resent",
                obj=row,
                before={"status": Status.SENDING, "attempts": row.attempts},
                after={"status": row.status, "attempts": row.attempts},
                reason=row.last_error,
            )
        return row


class _BudgetSpent(Exception):
    """The request's time budget ran out before a message could start."""


@contextmanager
def _budgeted_statements(deadline, *, stop_when_spent, floor_ms=MIN_LOCK_WAIT_MS):
    """Before every database statement inside the block, set the transaction's lock timeout and
    statement timeout to the time the budget has left, so neither separate waits nor one statement
    waiting on several tables in turn can add up beyond it. A timeout of either kind raises
    OperationalError, which the callers treat as contention. Once the budget is spent
    the next statement is not run (`stop_when_spent`) or may wait only `floor_ms`."""
    if deadline is None:
        yield
        return

    def bound(execute, sql, params, many, context):
        left_ms = int((deadline - monotonic()) * 1000)
        if left_ms <= 0 and stop_when_spent:
            raise _BudgetSpent
        raw = context["cursor"].cursor  # the driver's cursor: bypasses this wrapper
        allowed = f"{max(left_ms, floor_ms)}ms"
        # lock_timeout alone applies to each lock acquisition, so one statement that waits on
        # several tables in turn could wait several times; statement_timeout caps the whole
        # statement. Both are transaction-local, so nothing leaks into other work.
        raw.execute(
            "SELECT set_config('lock_timeout', %s, true), "
            "set_config('statement_timeout', %s, true)",
            [allowed, allowed],
        )
        return execute(sql, params, many, context)

    with connection.execute_wrapper(bound):
        yield


@contextmanager
def _fixed_statement_timeouts(milliseconds):
    """Before every database statement inside the block, set the transaction-local lock and
    statement timeouts to a fixed value (None: leave them alone)."""
    if milliseconds is None:
        yield
        return

    def fixed(execute, sql, params, many, context):
        context["cursor"].cursor.execute(
            "SELECT set_config('lock_timeout', %s, true), "
            "set_config('statement_timeout', %s, true)",
            [f"{milliseconds}ms", f"{milliseconds}ms"],
        )
        return execute(sql, params, many, context)

    with connection.execute_wrapper(fixed):
        yield


def _unclaim(notice):
    """Give a claim back untouched: it was taken but its message was never started. It does not
    wait: if the row is contended the claim is left, and the stale-claim rule makes it retryable."""
    try:
        with transaction.atomic(), _database_lab(notice.workspace_id):
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT set_config('lock_timeout', '1ms', true), "
                    f"set_config('statement_timeout', '{MIN_LOCK_WAIT_MS}ms', true)"
                )
            ClientNotice.objects.filter(
                pk=notice.pk, status=Status.SENDING, claimed_at=notice.claimed_at
            ).update(claimed_at=None, **notice.prior_state)
    except OperationalError:
        logger.warning(
            "Client notice %s could not be handed back; its claim will age out", notice.pk
        )


def _narrow_timeout(transport, seconds):
    """Shorten the socket timeout of a connected SMTP transport to the time that is left."""
    try:
        transport.connection.sock.settimeout(max(seconds, MIN_TRANSPORT_TIMEOUT))
    except AttributeError:
        pass  # a backend without a socket (the test and console backends)


def _deliver(
    notice_ids,
    *,
    statuses,
    stale=False,
    actor=None,
    expected_state=None,
    budget=None,
    stop_on_failure=False,
    lab_id=None,
    preclaimed=None,
):
    """Claim, send and record each notice in turn. Returns the notices that were finished.

    `budget` is the total seconds the whole call may take: no message is started once it is
    spent, or when the longest send so far would not fit in what is left, and the rest stay as
    they were. One connection carries every message of the call. Mail transport never runs inside
    a database transaction.
    """
    deadline = monotonic() + budget if budget is not None else None
    transport, longest, done = None, 0.0, []
    try:
        for notice_id in notice_ids:
            remaining = None
            if deadline is not None:
                remaining = deadline - monotonic()
                if remaining <= 0 or remaining < longest:
                    break
            claimed = preclaimed or _claim(
                notice_id,
                statuses,
                stale=stale,
                actor=actor,
                expected_state=expected_state,
                wait=deadline
                is None,  # inside a request a contended notice is left for the command
                deadline=deadline,
                lab_id=lab_id,
            )
            if claimed is None:
                continue
            notice, message = claimed
            if message is None:
                done.append(notice)
                continue
            error, started, gave_back = None, monotonic(), False
            try:
                remaining = None if deadline is None else deadline - monotonic()
                if remaining is not None and remaining <= 0:
                    raise _BudgetSpent
                if transport is None:
                    limit = SEND_TIMEOUT if remaining is None else min(SEND_TIMEOUT, remaining)
                    transport = get_connection(timeout=max(limit, MIN_TRANSPORT_TIMEOUT))
                    # Opened here so the backend keeps the connection for the next message.
                    transport.open()
                elif remaining is not None:
                    _narrow_timeout(transport, remaining)
                if deadline is not None and monotonic() >= deadline:
                    raise _BudgetSpent  # spent while connecting: start no message
                accepted = transport.send_messages([message])
            except _BudgetSpent:
                gave_back = True  # the claim goes back untouched
            except Exception as exc:  # any delivery failure is recorded, never raised
                logger.warning("Client notice %s was not sent: %s", notice.pk, type(exc).__name__)
                error = f"{type(exc).__name__}: {exc}"
                if transport is not None:
                    try:
                        transport.close()
                    except Exception:
                        pass
                transport = None  # do not reuse a connection that failed
            else:
                if not gave_back and accepted != 1:
                    error = (
                        f"The email backend accepted {accepted or 0} of 1 message. Check the "
                        "deployment's email settings, then send the notice again."
                    )
            if gave_back:
                if transport is not None:
                    try:
                        transport.close()  # before anything that could wait
                    except Exception:
                        pass
                    transport = None
                _unclaim(notice)  # untouched; if contended it is left and ages out
                break
            longest = max(longest, monotonic() - started)
            finished = _finish(notice, error, actor, deadline)
            if finished is not None:
                done.append(finished)
            if error and stop_on_failure:
                break
    finally:
        if transport is not None:
            try:
                transport.close()
            except Exception:  # the outcome is already recorded
                pass
    return done


def send_after_commit(notice_ids, *, lab_id=None):
    """Attempt the request's new notices right after its event committed. Never raises.

    The whole call has one time budget (`CLIENT_NOTICE_INLINE_SECONDS`, 0 turns it off); what it
    does not reach, and everything after a first failure, stays pending for the command.
    """
    budget = settings.CLIENT_NOTICE_INLINE_SECONDS
    if budget <= 0 or delivery_problem():
        return
    try:
        _deliver(
            notice_ids,
            statuses=[Status.PENDING],
            budget=budget,
            stop_on_failure=True,
            lab_id=lab_id,
        )
    except Exception:  # the event is committed; whatever went wrong is left for a retry
        logger.exception("Client notices %s could not be attempted", notice_ids)


def send_waiting(*, limit=500):
    """Send every pending or failed notice, and any whose claim is older than CLAIM_LIMIT (the
    management command). Returns a count by status."""
    counts = {status: 0 for status in Status}
    if delivery_problem():
        raise ValidationError(delivery_problem())
    cutoff = timezone.now() - CLAIM_LIMIT
    ids = list(
        ClientNotice.objects.filter(
            Q(status__in=[Status.PENDING, Status.FAILED])
            | Q(status=Status.SENDING, claimed_at__lt=cutoff)
        )
        .order_by("created_at", "pk")
        .values_list("pk", flat=True)[:limit]
    )
    for notice in _deliver(ids, statuses=[Status.PENDING, Status.FAILED], stale=True):
        counts[notice.status] += 1
    return counts


def resend(*, actor, notice_id, expected_state):
    """Staff send one failed notice again. Attributed, and refused if the notice changed since
    the staff member opened the list (another send, a deactivated recipient, a different status)."""
    require_role(actor, *NOTICE_ROLES)
    if not expected_state:
        raise ValidationError("Reload the page before sending: it carries no record of its state.")
    problem = delivery_problem()
    if problem:
        raise ValidationError(problem)
    if selected_lab_id():
        # Claim under the caller's verified grant. The web request is atomic
        # across a lab selection, so leave transport until the claim commits.
        claim = _claim(
            notice_id, [Status.FAILED], stale=False, actor=actor, expected_state=expected_state
        )
        if claim and claim[1] is not None:
            transaction.on_commit(
                lambda: _deliver(
                    [notice_id], statuses=[Status.FAILED], actor=actor, preclaimed=claim
                )
            )
        done = [claim[0]] if claim else []
    else:
        done = _deliver(
            [notice_id], statuses=[Status.FAILED], actor=actor, expected_state=expected_state
        )
    if not done:
        raise ValidationError(
            "This notice changed or is being sent. Reload the list to see its current state."
        )
    return done[0]


def can_resend_now(user):
    try:
        require_role(user, *NOTICE_ROLES)
    except PermissionDenied:
        return False
    return delivery_problem() is None


# --- the client's own choices ---------------------------------------------------------------


def opted_out_kinds(user):
    row = UserPreference.objects.filter(user=user, key=OPT_OUT_KEY).first()
    return (
        {kind for kind in row.value if kind in Kind.values}
        if row and isinstance(row.value, list)
        else set()
    )
