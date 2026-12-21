"""Staff-managed portal account invitations and single-use activation."""

import hashlib
import re
import secrets
from datetime import timedelta
from uuid import uuid4

from allauth.account.models import EmailAddress
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import get_connection, send_mail
from django.db import IntegrityError, transaction
from django.db.models import F
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone

from core.audit import record_event
from core.notices import delivery_problem
from core.workspaces import _database_lab

from .models import PortalInvitation, User
from .roles import require_role

EXPIRY = timedelta(days=7)
RESEND_WINDOW = timedelta(days=1)
RESEND_LIMIT = 5
MAIL_TIMEOUT_SECONDS = 10
REFUSAL = "This invitation link can’t be used. Ask the laboratory for a new link."
DUPLICATE_EMAIL = "This email address is already in use."


def _email_in_use(email, *, except_account_id=None):
    return (
        User.objects.filter(email__iexact=email).exclude(pk=except_account_id).exists()
        or EmailAddress.objects.filter(email__iexact=email).exists()
    )


def _require_delivery():
    if problem := delivery_problem():
        raise ValidationError(problem)


def _open_invitations():
    return PortalInvitation.objects.filter(used_at__isnull=True, cancelled_at__isnull=True)


def _audit(*, actor, invitation, action):
    record_event(
        actor=actor,
        action=f"portal_account.{action}",
        obj=invitation.client,
        after={"account_id": invitation.account_id, "email": invitation.email},
        reason=invitation.email,
    )


def _new_link(account, actor, now, action):
    token = secrets.token_urlsafe(32)
    invitation = PortalInvitation.objects.create(
        account=account,
        client_id=account.client_id,
        email=account.email,
        invited_by=actor,
        token_digest=hashlib.sha256(token.encode()).hexdigest(),
        created_at=now,
        expires_at=now + EXPIRY,
    )
    _audit(actor=actor, invitation=invitation, action=action)
    return token


def deliver(email, token):
    # Fragments stay in the browser, out of HTTP access logs and referrer headers.
    url = (
        settings.PUBLIC_BASE_URL.rstrip("/")
        + reverse("portal_invitation_accept")
        + "#invite="
        + token
    )
    return send_mail(
        "Your client portal invitation",
        "The laboratory invited you to its client portal. Use this link within seven days "
        "to set your password:\n\n"
        f"{url}\n\n"
        "If you weren’t expecting this email, contact the laboratory.",
        settings.DEFAULT_FROM_EMAIL,
        [email],
        connection=get_connection(timeout=MAIL_TIMEOUT_SECONDS, fail_silently=True),
    )


@transaction.atomic
def invite(*, actor, client, first_name, last_name, email):
    require_role(actor, "admin")
    _require_delivery()
    email = email.lower()
    if _email_in_use(email):
        raise ValidationError({"email": DUPLICATE_EMAIL})
    try:
        with transaction.atomic():
            account = User.objects.create_user(
                username=f"portal-{uuid4().hex}",
                email=email,
                first_name=first_name,
                last_name=last_name,
                client=client,
                is_active=False,
            )
    except IntegrityError:
        # Concurrent invitations normalize the address before using User's unique email.
        if _email_in_use(email):
            raise ValidationError({"email": DUPLICATE_EMAIL}) from None
        raise
    return account.email, _new_link(account, actor, timezone.now(), "invited")


def _client_account(client, account_id):
    return get_object_or_404(User.objects.select_for_update(), client=client, pk=account_id)


def _pending(account):
    return _open_invitations().filter(
        account=account, client_id=account.client_id, email=account.email
    )


@transaction.atomic
def resend(*, actor, client, account_id):
    require_role(actor, "admin")
    _require_delivery()
    account = _client_account(client, account_id)
    if account.is_active or account.has_usable_password() or not _pending(account).exists():
        raise ValidationError("This portal account has no pending invitation.")
    now = timezone.now()
    first = account.portal_invitations.order_by("pk").values("pk")[:1]
    recent = list(
        account.portal_invitations.filter(created_at__gt=now - RESEND_WINDOW)
        .exclude(pk__in=first)
        .order_by("-created_at", "-pk")
        .values_list("created_at", flat=True)[:RESEND_LIMIT]
    )
    if len(recent) >= RESEND_LIMIT:
        available = timezone.localtime(recent[-1] + RESEND_WINDOW)
        raise ValidationError(f"Send another link after {available:%Y-%m-%d %H:%M:%S %Z}.")
    _pending(account).update(cancelled_at=now)
    return account.email, _new_link(account, actor, now, "link_renewed")


@transaction.atomic
def deactivate(*, actor, client, account_id):
    require_role(actor, "admin")
    account = _client_account(client, account_id)
    pending = _open_invitations().filter(account=account)
    if not account.is_active and not pending.exists():
        raise ValidationError("This portal account is already inactive.")
    pending.update(cancelled_at=timezone.now())
    account.is_active = False
    account.save(update_fields=["is_active"])
    record_event(
        actor=actor,
        action="portal_account.deactivated",
        obj=client,
        after={"account_id": account.pk, "email": account.email},
        reason=account.email,
    )


def digest_from_token(token):
    if re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        return hashlib.sha256(token.encode()).hexdigest()
    return None


def valid_invitation(digest):
    if not digest:
        return None
    invitation = (
        _open_invitations()
        .filter(
            token_digest=digest,
            expires_at__gt=timezone.now(),
            account__is_active=False,
            account__client_id=F("client_id"),
            account__email=F("email"),
        )
        .select_related("account")
        .first()
    )
    if invitation and not invitation.account.has_usable_password():
        return invitation
    return None


@transaction.atomic
def activate(invitation, form):
    # Serialize with resend, deactivate and any simultaneous activation before rechecking.
    account = User.objects.select_for_update().get(pk=invitation.account_id)
    invitation = valid_invitation(invitation.token_digest)
    if invitation is None or _email_in_use(account.email, except_account_id=account.pk):
        raise ValidationError(REFUSAL)
    try:
        with transaction.atomic():
            EmailAddress.objects.create(
                user=account, email=account.email, primary=True, verified=True
            )
    except IntegrityError:
        raise ValidationError(REFUSAL) from None
    account.set_password(form.cleaned_data["new_password1"])
    account.is_active = True
    account.save(update_fields=["password", "is_active"])
    invitation.used_at = timezone.now()
    invitation.save(update_fields=["used_at"])
    with _database_lab(invitation.origin_lab_id):
        _audit(actor=account, invitation=invitation, action="activated")
