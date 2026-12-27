from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.urls import NoReverseMatch, reverse

from accounts.roles import ROLES, has_role, require_staff
from core.workspaces import current_lab_id, isolation_ready

from . import changelog, dashboards, preferences
from .models import AuditEvent, Lab
from .templatetags.navigation import ITEMS, ROUTE_ITEMS, visible_staff_items


def _dashboard_layout(page, sections):
    """Place each set of queues once. Only the in-house stages share a unit and scale."""
    layout = {"cards": [], "risks": [], "stages": [], "assigned": []}
    for section in sections:
        if page.key == "laboratory" and section["key"] == "stages":
            layout["stages"].append(section)
            layout["scale"] = max((q["count"] for q in section["queues"]), default=0) or 1
        elif section["tier"] == "work" or (
            page.key == "laboratory" and section["key"] == "holding"
        ):
            layout["cards"].append(section)
        elif section["tier"] == "risk":
            layout["risks"].append(section)
        elif section["tier"] == "assigned":
            layout["assigned"].append(section)
    return layout


def _render_dashboard(request, ctx, pages, page):
    """One role page for `ctx`: its sections, the links to the account's other pages and the
    time its figures were calculated."""
    if page.scoped:
        ctx.scope = dashboards.choose_scope(ctx, request.GET.get("scope"))
    request.dashboard_groups = ctx.groups  # Reuse the same roles for the navigation.
    sections = dashboards.calculate(page, ctx)
    tiers = dashboards.tiers(sections)
    return render(
        request,
        "core/dashboard.html",
        {
            "page_title": "Dashboard",
            "dashboard": page,
            "page_tabs": dashboards.tabs(pages, ctx, page.key),
            "scope_links": dashboards.scope_links(page, ctx),
            "tiers": tiers,
            "layout": _dashboard_layout(page, sections),
            "sections": sections,
            "figures": dashboards.flat_figures(sections),
            "calculated_at": ctx.now,
            "queue_total": sum(
                group["total"] for group in tiers if group["key"] not in dashboards.NOT_WAITING
            ),
            "queues_clear": dashboards.all_clear(sections),
        },
    )


def _staff_context(user):
    """The calculation context of a staff account; the same refusal as accounts.roles.require_staff
    (the roles are read once and shared with the page's sections)."""
    ctx = dashboards.Context(user)
    if not ctx.has(*ROLES):
        raise PermissionDenied("Your role does not permit this action.")
    return ctx


@login_required
def dashboard(request):
    """/ opens the page last chosen, else the first the account holds (core.dashboards)."""
    if request.user.client_id:
        return redirect("portal:home")
    ctx = _staff_context(request.user)
    pages = dashboards.pages_for(ctx)
    chosen = preferences.for_request(request).get(preferences.DASHBOARD_KEY)
    page = dashboards.default_page(pages, ctx, chosen)
    # Page help follows the page shown, as it does at the page's own URL.
    request.resolver_match.kwargs = {"page": page.key}
    return _render_dashboard(request, ctx, pages, page)


@login_required
def dashboard_page(request, page):
    """One role's page at its own URL. Opening it is choosing it: it opens next time."""
    ctx = _staff_context(request.user)  # a client account never reaches a staff page
    pages = dashboards.pages_for(ctx)
    chosen = dashboards.BY_KEY.get(page)
    if chosen is None:
        raise Http404("No such dashboard page.")
    if chosen not in pages:
        raise PermissionDenied("Your role does not have this page.")
    try:
        preferences.save(request, preferences.DASHBOARD_KEY, chosen.key)
    except ValueError:
        pass  # too many saved preferences: the page still opens
    return _render_dashboard(request, ctx, pages, chosen)


def health(request):
    return JsonResponse({"status": "ok"})


def ready(request):
    try:
        if Lab.objects.exclude(pk=1).exists() and not isolation_ready():
            return JsonResponse({"status": "unavailable"}, status=503)
    except Exception:
        return JsonResponse({"status": "unavailable"}, status=503)
    return JsonResponse({"status": "ready"})


@login_required
def record_retention(request):
    require_staff(request.user)
    lab = Lab.objects.filter(pk=current_lab_id()).first()
    return render(
        request,
        "core/record_retention.html",
        {
            "page_title": "Record retention",
            "lab": lab,
            "statement": lab.record_retention_statement if lab else "",
            "can_manage_policy": request.user.is_staff
            and request.user.is_superuser
            and has_role(request.user, "admin"),
            "policy_events": AuditEvent.objects.filter(
                object_type="core.lab",
                object_id=str(current_lab_id()),
                action="lab.record_retention_changed",
            )
            .select_related("actor")
            .order_by("-occurred_at")[:20],
        },
    )


def _entry_link(entry, visible):
    """The page an entry points to, when it is a staff menu destination this user has."""
    key = ROUTE_ITEMS.get(entry.link)
    if not entry.link or key not in visible:
        return None
    try:
        return {"url": reverse(entry.link), "label": ITEMS[key].label}
    except NoReverseMatch:
        return None


@login_required
def whats_new(request):
    """Every change in changelog.d/, grouped like CHANGELOG.md (core.changelog), for any staff
    account, with or without a lab role. Opening it marks every entry as seen for this user (the
    whats_new.seen preference), which clears the top bar's indicator. Entries that were unread
    when the user arrived are marked New on this visit; an account without a seen mark has
    nothing new (the top bar records one on its first page)."""
    if request.user.client_id is not None:
        raise PermissionDenied("What's new is part of the staff workspace.")
    entries = changelog.entries()
    marker = preferences.for_request(request).get(preferences.WHATS_NEW_KEY)
    new_ids = {entry.id for entry in changelog.unread(entries, marker)} if marker else set()
    seen = changelog.seen_marker(entries)
    if seen is not None and seen != marker:
        try:
            preferences.save(request, preferences.WHATS_NEW_KEY, seen)
        except ValueError:
            pass  # too many saved preferences: the indicator stays, the list still shows
    visible = visible_staff_items(request.user)
    groups = [
        {
            "key": group.start.strftime("%Y-%m"),
            "label": group.label,
            "start": group.start,
            "end": group.end,
            "count": group.count,
            "sections": [
                {
                    "impact": impact,
                    "label": label,
                    "entries": [
                        {
                            "entry": entry,
                            "new": entry.id in new_ids,
                            "link": _entry_link(entry, visible),
                        }
                        for entry in items
                    ],
                }
                for impact, label, items in group.sections
            ],
        }
        for group in changelog.group_entries(entries)
    ]
    return render(
        request,
        "core/whats_new.html",
        {
            "page_title": "What's new",
            "groups": groups,
            "total": len(entries),
            "new_count": len(new_ids),
        },
    )


def csrf_failure(request, reason=""):
    """Use the normal error shell without echoing CSRF diagnostics or request values."""
    return render(request, "403.html", {"csrf_failure": True}, status=403)
