"""Lab selection and provisioning. Account and client directories belong to the organization."""

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.http import Http404
from django.middleware.csrf import rotate_token
from django.shortcuts import redirect, render
from django.utils.cache import add_never_cache_headers
from django.utils.crypto import constant_time_compare
from django.views.decorators.http import require_POST

from accounts.models import User
from accounts.roles import require_role

from .audit import record_event
from .models import Lab
from .workspaces import _database_lab, current_lab_id, isolation_ready, lab_scope, single_lab

SESSION_KEY = "active_lab"
LAB_CSRF_KEY = "active_lab_csrf"
ROLE_ERROR = (
    "Multi-lab access needs a separate web database login with row security active. "
    "Ask the deployment owner to check the database configuration."
)


@transaction.atomic
def add_lab(*, actor, lab):
    if not actor.is_superuser or not actor.is_staff:
        raise PermissionDenied
    require_role(actor, "admin")
    if not isolation_ready():
        raise ValidationError(ROLE_ERROR)
    primary = Lab.objects.select_for_update().get(pk=1)
    last = Lab.objects.order_by("-pk").first()
    lab.pk = last.pk + 1
    lab.name = lab.name.strip()
    lab.timezone = settings.TIME_ZONE
    lab.full_clean()
    # Once the second lab exists, PostgreSQL also requires a scope for the
    # initial audit event. Keep that event with the lab that performed the change.
    with _database_lab(current_lab_id()):
        initial_members = []
        lab.save(force_insert=True)
        if last.pk == primary.pk:
            # Preserve existing staff access on transition from one lab to several.
            initial_members = list(
                User.objects.filter(client=None).order_by("pk").values_list("pk", flat=True)
            )
            primary.members.add(*initial_members)
        lab.members.add(actor)
        record_event(
            actor=actor,
            action="lab.created",
            obj=lab,
            after={"name": lab.name, "member": actor.pk, "primary_members": initial_members},
        )
    return lab


def select_lab(request, pk):
    if request.lab and request.lab.pk != pk:
        request.switched_to_lab = pk
    request.session[SESSION_KEY] = pk
    # Forms still open in other tabs must not silently post into a different laboratory.
    rotate_token(request)
    # Django also renews the CSRF cookie on GET. Keep the rotated secret with
    # the lab in the session in case an earlier page response arrives late.
    request.session[LAB_CSRF_KEY] = request.META["CSRF_COOKIE"]


@login_required
@require_POST
def switch_lab(request, pk):
    if not any(lab.pk == pk for lab in request.lab_choices):
        raise PermissionDenied
    select_lab(request, pk)
    return redirect("dashboard")


def confirm_link_lab(request):
    """After role checks, offer a switch only to a laboratory available to this user."""
    target = request.GET.get("laboratory")
    if target is None or (request.lab and str(request.lab.pk) == target):
        return None
    destination = next((lab for lab in request.lab_choices if str(lab.pk) == target), None)
    if destination is None:
        raise Http404
    if request.method == "POST":
        if request.POST.get("switch_to") != target:
            raise PermissionDenied
        select_lab(request, destination.pk)
        return redirect(request.get_full_path())
    portal = request.user.client_id is not None
    return render(
        request,
        "core/lab_switch.html",
        {
            "page_title": "Switch laboratory",
            "destination": destination,
            "layout": "layouts/portal.html" if portal else "base.html",
            "home": "portal:home" if portal else "dashboard",
        },
    )


class LabMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.lab_choices = []
        request.multi_lab = False
        if request.path_info in {"/health/", "/ready/"}:
            return self.get_response(request)
        if not request.user.is_authenticated:
            return self.get_response(request)
        user = request.user
        # Fetch only permitted labs. The single-lab installation has no grants
        # until expansion, and the unconfigured installation has no lab at all.
        labs = Lab.objects.annotate(multiple=Exists(Lab.objects.exclude(pk=1)))
        fields = ["id", "name"]
        if user.client_id is None:
            fields.append("menu_defaults")
            grant = user.labs.filter(pk=OuterRef("pk"))
            labs = labs.filter(Q(multiple=False) | Exists(grant))
        choices = list(labs.only(*fields).order_by("name"))
        # Clients see every lab, so an empty result means none are configured.
        # Staff may instead be missing assignments to the existing labs.
        if choices:
            multiple = choices[0].multiple
        else:
            multiple = user.client_id is None and Lab.objects.exclude(pk=1).exists()
        if not multiple:
            request.lab = choices[0] if choices else None
            with single_lab():
                return self.get_response(request)

        request.multi_lab = True
        request.lab_choices = choices
        by_id = {lab.pk: lab for lab in request.lab_choices}
        selected = request.session.get(SESSION_KEY)
        request.lab = by_id.get(selected)
        if not request.lab:
            if not by_id:
                # Permit sign-out and the owner's account administration even if the
                # last assignment was removed. No operational view runs here.
                if request.path_info.startswith("/accounts/"):
                    return self.get_response(request)
                if user.is_superuser and request.path_info.startswith("/admin/"):
                    # Owners can repair account assignments. Administrative account
                    # events need a home, but lab roles still require membership.
                    if not isolation_ready():
                        raise PermissionDenied
                    with transaction.atomic(), _database_lab(1):
                        return self.get_response(request)
                return render(request, "403.html", {"no_assignment": True}, status=403)
            if request.method not in {"GET", "HEAD"}:
                return render(request, "403.html", {"lab_changed": True}, status=403)
            request.lab = by_id.get(1) or request.lab_choices[0]
            select_lab(request, request.lab.pk)
        elif not request.session.get(LAB_CSRF_KEY) or not constant_time_compare(
            request.session[LAB_CSRF_KEY], request.META.get("CSRF_COOKIE", "")
        ):
            if request.method not in {"GET", "HEAD"}:
                return render(request, "403.html", {"lab_changed": True}, status=403)
            select_lab(request, request.lab.pk)
        # A form dialog requested by an older tab must not open against a new
        # lab under the old page heading. This header never selects a laboratory.
        if request.headers.get("X-VR-Lab", str(request.lab.pk)) != str(request.lab.pk):
            response = render(request, "403.html", {"lab_changed": True}, status=403)
            if request.method == "GET":
                response["HX-Refresh"] = "true"
            return response
        with lab_scope(user, request.lab.pk):
            response = self.get_response(request)
            if response.status_code >= 500:
                transaction.set_rollback(True)
            add_never_cache_headers(response)
            return response
