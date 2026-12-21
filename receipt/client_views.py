"""Client record page: the one place a project manager sees a client's people, projects and work."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Prefetch
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods, require_POST

from accounts import invitations
from accounts.invitation_forms import PortalInviteForm
from accounts.models import PortalInvitation, User
from accounts.roles import has_role, require_role, require_staff
from core.models import AuditEvent
from core.notices import delivery_problem

from .contacts import add_contact, update_contact
from .forms import ContactEditForm, ContactForm
from .models import Client, ClientContact, Order

RECENT = 8


@login_required
def client_detail(request, pk):
    require_staff(request.user)
    client = get_object_or_404(Client, pk=pk)
    orders = Order.objects.filter(project__client=client).select_related("project")
    portal_users = User.objects.filter(client=client).order_by("-is_active", "email")
    portal_users = portal_users.prefetch_related(
        Prefetch(
            "portal_invitations",
            PortalInvitation.objects.filter(client=client)
            .select_related("invited_by")
            .order_by("pk")[:1],
            to_attr="first_invitation",
        ),
        Prefetch(
            "portal_invitations",
            PortalInvitation.objects.filter(
                client=client, cancelled_at__isnull=True, used_at__isnull=True
            ),
            to_attr="open_invitation",
        ),
    )
    history = AuditEvent.objects.filter(object_type="receipt.client", object_id=str(client.pk))
    history = history.select_related("actor").order_by("-occurred_at", "-pk")
    history_page = Paginator(history, RECENT).get_page(request.GET.get("history_page"))
    can_manage_portal = has_role(request.user, "admin")
    for account in portal_users:
        open_link = next(iter(account.open_invitation), None)
        account.is_invited = (
            not account.is_active
            and not account.has_usable_password()
            and open_link is not None
            and open_link.email == account.email
        )
    return render(
        request,
        "receipt/client_detail.html",
        {
            "page_title": client.name,
            "client": client,
            "contacts": client.contacts.all(),
            "projects": client.projects.select_related("project_manager")
            .annotate(order_count=Count("orders"))
            .order_by("-is_active", "name"),
            "orders": orders.annotate(sample_count=Count("samples")).order_by("-created_at")[
                :RECENT
            ],
            "order_total": orders.count(),
            # Reverse accessors from the commercial app.
            "quotes": client.quotes.all()[:RECENT],
            "submissions": client.submissions.all()[:RECENT],
            "portal_users": portal_users,
            "can_manage_portal": can_manage_portal,
            "invite_problem": delivery_problem() if can_manage_portal else None,
            "history_page": history_page,
        },
    )


def _problem(form, exc):
    if hasattr(exc, "message_dict"):
        for name, errors in exc.message_dict.items():
            form.add_error(name if name in form.fields else None, errors)
    else:
        form.add_error(None, exc)


@login_required
def contact_edit(request, pk, contact_pk=None):
    require_role(request.user, "project_manager")
    client = get_object_or_404(Client, pk=pk)
    contact = get_object_or_404(ClientContact, pk=contact_pk, client=client) if contact_pk else None
    if contact:
        form = ContactEditForm(
            request.POST or None, instance=contact, initial={"expected_revision": contact.revision}
        )
    else:
        form = ContactForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            if contact:
                update_contact(actor=request.user, contact_id=contact.pk, **form.cleaned_data)
            else:
                add_contact(actor=request.user, client_id=client.pk, **form.cleaned_data)
        except ValidationError as exc:
            _problem(form, exc)
        else:
            messages.success(request, "Contact saved.")
            return redirect("receipt:client-detail", pk=client.pk)
    return render(
        request,
        "receipt/contact_form.html",
        {
            "page_title": f"Edit {contact.name}" if contact else "Add contact",
            "client": client,
            "form": form,
            "contact": contact,
            "history": AuditEvent.objects.filter(
                object_type="receipt.clientcontact", object_id=str(contact.pk)
            )
            .select_related("actor")
            .order_by("-occurred_at")
            if contact
            else [],
        },
    )


def _deliver_invitation(request, email, token):
    if request.multi_lab:
        transaction.on_commit(lambda: _send_invitation(request, email, token))
    else:
        _send_invitation(request, email, token)


def _send_invitation(request, email, token):
    if invitations.deliver(email, token):
        messages.success(request, "Invitation link emailed.")
    else:
        messages.error(
            request,
            "The invitation was saved. Email delivery failed. Use Send new link to retry.",
        )


@login_required
@require_http_methods(["GET", "POST"])
def portal_invite(request, pk):
    require_role(request.user, "admin")
    client = get_object_or_404(Client, pk=pk)
    form = PortalInviteForm(request.POST if request.method == "POST" else None)
    problem = delivery_problem()
    if not problem and request.method == "POST" and form.is_valid():
        try:
            email, token = invitations.invite(
                actor=request.user, client=client, **form.cleaned_data
            )
        except ValidationError as exc:
            _problem(form, exc)
        else:
            _deliver_invitation(request, email, token)
            return redirect("receipt:client-detail", pk=pk)
    return render(
        request,
        "receipt/portal_invite.html",
        {
            "page_title": "Invite to portal",
            "form": form,
            "client": client,
            "invite_problem": problem,
        },
    )


@login_required
@require_POST
def portal_invite_resend(request, pk, account_pk):
    require_role(request.user, "admin")
    client = get_object_or_404(Client, pk=pk)
    try:
        email, token = invitations.resend(actor=request.user, client=client, account_id=account_pk)
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
    else:
        _deliver_invitation(request, email, token)
    return redirect("receipt:client-detail", pk=pk)


@login_required
@require_POST
def portal_account_deactivate(request, pk, account_pk):
    require_role(request.user, "admin")
    client = get_object_or_404(Client, pk=pk)
    try:
        invitations.deactivate(actor=request.user, client=client, account_id=account_pk)
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
    else:
        messages.success(request, "Portal account deactivated.")
    return redirect("receipt:client-detail", pk=pk)
