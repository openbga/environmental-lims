"""Client notice pages: the staff list with its retry action, the admin role's switches, and a
client user's own choice of which notices to receive.

Who may do what, and every rule on sending, live in core.notices; these views collect input
and show the service's errors. The list follows the shared grid contract (core.grids).
"""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.shortcuts import redirect, render
from django.utils.text import Truncator
from django.views.decorators.http import require_POST

from accounts.roles import require_role
from reporting.portal_views import confirm_portal_lab

from . import notices as service
from . import preferences
from .concurrency import protect_form, record_token
from .grids import GridRequest, active_filters
from .models import AuditEvent, ClientNotice, Lab
from .notice_forms import NoticeFilterForm, NoticePreferenceForm, NoticeSettingsForm
from .workspaces import current_lab_id

COLUMNS = {
    "created": "created_at",
    "kind": "kind",
    "client": "client__name",
    "recipient": "recipient__email",
    "status": "status",
    "attempts": "attempts",
    "attempted": "last_attempt_at",
}
DEFAULT_SORT = "-created"
ERROR_PREVIEW = 40  # characters of an error shown in the Status cell


def _lab():
    return Lab.objects.filter(pk=current_lab_id()).first()


def _service_errors(form, exc):
    if hasattr(exc, "error_dict"):
        for name, errors in exc.error_dict.items():
            for error in errors:
                form.add_error(name if name in form.fields else None, error)
    else:
        for message in exc.messages:
            form.add_error(None, message)


def _decorate(page_obj, can_resend):
    for row in page_obj:
        row.status_tone = service.STATUS_TONES[row.status]
        row.kind_label = service.SHORT_KIND_LABELS[row.kind]
        row.error_short = Truncator(row.last_error).chars(ERROR_PREVIEW)
        row.can_resend = can_resend and row.status == ClientNotice.Status.FAILED
        row.token = record_token(row) if row.can_resend else ""
        if row.order_id:
            row.subject_label = row.order.coc_reference
            row.subject_url = ("receipt:order-detail", row.order_id)
        elif row.sample_id:
            row.subject_label = f"{row.sample.client_sample_id} ({row.sample.lab_id})"
            row.subject_url = ("receipt:sample-detail", row.sample_id)
        else:
            version = row.report_version
            row.subject_label = f"{version.report.number} version {version.number}"
            row.subject_url = ("reporting:report-detail", version.report_id)
    return page_obj


def _settings_history(user):
    """The newest changes to the switches, for the role that may change them."""
    if not service.can_change_settings(user):
        return []
    return (
        AuditEvent.objects.filter(action="lab.notices_changed")
        .select_related("actor")
        .order_by("-occurred_at")[:20]
    )


@login_required
def client_notice_list(request):
    require_role(request.user, *service.NOTICE_ROLES)
    try:
        grid = GridRequest.parse(request.GET, COLUMNS, DEFAULT_SORT)
    except ValueError:  # bad per_page: the bound form reports it and the table stays empty
        grid = GridRequest.parse({}, COLUMNS, DEFAULT_SORT)
    data = request.GET.copy()
    data["sort"] = grid.sort
    form = NoticeFilterForm(data)
    queryset = ClientNotice.objects.select_related(
        "client",
        "recipient",
        "order",
        "sample",
        "report_version__report",
    )
    if form.is_valid():
        filters = form.cleaned_data
        if filters["q"]:
            term = filters["q"]
            queryset = queryset.filter(
                Q(recipient__email__icontains=term)
                | Q(recipient__username__icontains=term)
                | Q(client__name__icontains=term)
                | Q(order__coc_reference__icontains=term)
                | Q(sample__client_sample_id__icontains=term)
                | Q(sample__lab_id__icontains=term)
                | Q(sample__order__coc_reference__icontains=term)
            )
        if filters["status"]:
            queryset = queryset.filter(status=filters["status"])
        if filters["kind"]:
            queryset = queryset.filter(kind=filters["kind"])
        if filters["client"]:
            queryset = queryset.filter(client=filters["client"])
        chips = active_filters(request, form)
    else:
        queryset = queryset.none()  # never silently widen an invalid filter
        chips = []
    lab = _lab()
    problem = service.delivery_problem()
    can_resend = problem is None
    switches = service.lab_switches(lab)
    return render(
        request,
        "core/client_notice_list.html",
        {
            "page_title": "Client notices",
            "page_obj": _decorate(grid.page(queryset, COLUMNS), can_resend),
            "filter_form": form,
            "active_filters": chips,
            "sort": grid.sort,
            "filtered": bool(chips),
            "inline": [form["status"], form["kind"], form["client"]],
            "delivery_problem": problem,
            "kinds": [{"label": kind.label, "on": switches[kind]} for kind in ClientNotice.Kind],
            "any_on": any(switches.values()),
            "can_change_settings": service.can_change_settings(request.user),
            "history": _settings_history(request.user),
        },
    )


@login_required
@require_POST
def client_notice_resend(request, pk):
    require_role(request.user, *service.NOTICE_ROLES)
    try:
        notice = service.resend(
            actor=request.user, notice_id=pk, expected_state=request.POST.get("original_state")
        )
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    else:
        if notice.status == ClientNotice.Status.SENDING:
            messages.info(request, "A new attempt has started. Check the status in the list.")
        elif notice.status == ClientNotice.Status.SENT:
            messages.success(request, f"Sent the notice to {notice.recipient.email}.")
        elif notice.status == ClientNotice.Status.SKIPPED:
            messages.warning(request, f"The notice was not sent. {notice.last_error}")
        else:
            messages.error(
                request,
                f"The notice could not be sent. It stays failed and can be sent again. "
                f"{notice.last_error}",
            )
    return redirect("client-notice-list")


@login_required
def client_notice_settings(request):
    require_role(request.user, *service.SETTINGS_ROLES)
    lab = _lab()
    form = NoticeSettingsForm(request.POST or None, lab=lab)
    if lab is not None:
        protect_form(form, lab)
    if request.method == "POST" and lab is not None and form.is_valid():
        try:
            _, changed = service.save_settings(
                actor=request.user,
                values=form.switches(),
                expected_state=form.cleaned_data.get("original_state"),
            )
        except ValidationError as exc:
            _service_errors(form, exc)
        else:
            if changed:
                messages.success(request, "Client notice settings saved.")
            else:
                messages.info(request, "No changes to save.")
            return redirect("client-notice-list")
    return render(
        request,
        "core/client_notice_settings.html",
        {
            "page_title": "Client notice settings",
            "form": form,
            "lab": lab,
            "delivery_problem": service.delivery_problem(),
        },
    )


def _own_notice_state(request):
    """The signed-in client user, the notices the laboratory sends, and which they have off."""
    user = request.user
    if user.client_id is None or not user.is_active:
        raise PermissionDenied("Email notices are for client portal accounts.")
    lab = _lab()
    switches = service.lab_switches(lab)
    kinds = [kind for kind in ClientNotice.Kind if switches[kind]]
    return lab, kinds, service.opted_out_kinds(user)


@login_required
def account_notices(request):
    """A client user's own notices as they stand. Staff are never emailed, so the page is for
    client accounts. The change opens in the dialog (account_notices_edit)."""
    lab, kinds, off = _own_notice_state(request)
    if confirmation := confirm_portal_lab(request):
        return confirmation
    return render(
        request,
        "core/account_notices.html",
        {
            "page_title": "Email notices",
            "lab": lab,
            "has_email": bool(request.user.email),
            "notices": [
                {
                    "label": kind.label,
                    "description": service.KIND_DESCRIPTIONS[kind],
                    "on": kind.value not in off,
                }
                for kind in kinds
            ],
        },
    )


@login_required
def account_notices_edit(request):
    """Change which of the laboratory's notices the client user receives."""
    lab, kinds, off = _own_notice_state(request)
    form = NoticePreferenceForm(
        request.POST or None,
        kinds=kinds,
        initial={"send": [kind.value for kind in kinds if kind.value not in off]},
    )
    if request.method == "POST" and form.is_valid():
        chosen = set(form.cleaned_data["send"])
        # Keep the choice made for a notice the laboratory has switched off for now.
        unseen = off - {kind.value for kind in kinds}
        new_off = unseen | {kind.value for kind in kinds if kind.value not in chosen}
        preferences.save(request, service.OPT_OUT_KEY, sorted(new_off) or None)
        messages.success(request, "Your email notice choices are saved.")
        return redirect("account_notices")
    return render(
        request,
        "core/account_notices_form.html",
        {
            "page_title": "Change email notices",
            "form": form,
            "kinds": kinds,
            "lab": lab,
            "has_email": bool(request.user.email),
        },
    )
