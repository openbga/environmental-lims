from django.contrib.auth.models import AnonymousUser

from accounts.roles import assigned_groups, expand_roles

from .form_surfaces import form_route_patterns, is_dialog_request, surface_for_request
from .models import Lab
from .page_docs import documentation_for_request


def form_presentation(request):
    surface = surface_for_request(request)
    form_dialog = bool(surface and is_dialog_request(request))
    return {
        "form_surface": surface,
        "form_route_patterns": form_route_patterns(),
        # True when this response fills the shared form dialog (layouts/form_fragment.html).
        "form_dialog": form_dialog,
        "form_surface_layout": (
            "layouts/form_fragment.html" if form_dialog else "layouts/document.html"
        ),
    }


def workspace(request):
    groups = getattr(request, "dashboard_groups", None)
    if groups is None:
        groups = assigned_groups(getattr(request, "user", AnonymousUser()))
    roles = expand_roles(groups)
    return {
        "user_group_names": groups,
        "lab": request.lab if hasattr(request, "lab") else Lab.objects.filter(pk=1).first(),
        "user_roles": roles,
        "can_receive": bool(roles & {"custodian", "project_manager"}),
        "can_manage_clients": "project_manager" in roles,
        "page_documentation": documentation_for_request(request),
    }
