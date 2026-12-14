"""Prepare and start an unplanned field collection on a registered browser.

Both pages only read. The sampler's entries stay in the browser until a later delivery step.
"""

import json

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, render
from django.utils.timezone import now
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from .field_collection_access import (
    OFFLINE_WINDOW_EXPIRED,
    SCOPE_HEADER,
    STATE_HEADER,
    collection_context,
    scope_error,
)
from .field_device_forms import FieldNewCollectionForm
from .field_device_views import _current_device, _registration_required
from .field_new_collections import eligible_projects, sources_by_matrix
from .forms import FilterForm
from .lists import grid_response
from .permissions import client_required, require_client_user

_PROJECT_SORTS = {
    "project": "name",
    "number": "number",
    "site": "site_address",
}
_DISABLED = "The laboratory has disabled starting field collections offline."
_SIGN_IN_AGAIN = "Sign in again on this registered browser to start a new collection."
_EXPIRED = "Offline access has expired. Sign in again to start a new collection."


def _start_unavailable(context):
    """Why this sign-in cannot start new work on the device, if it cannot."""
    if not settings.FIELD_OFFLINE_CAPTURE_DAYS:
        return _DISABLED
    if not context["field_verified_at"]:
        return _SIGN_IN_AGAIN
    if context["field_offline_until"] <= context["field_server_now"]:
        return _EXPIRED
    return ""


@never_cache
@client_required
@require_safe
def new_collections(request):
    device = _current_device(request)
    if device is None or device.revoked_at is not None:
        return _registration_required(
            request, "An active browser registration is required to start a new collection."
        )
    context = collection_context(request, device)
    return grid_response(
        request,
        queryset=eligible_projects(request.user),
        columns=_PROJECT_SORTS,
        default_sort="project",
        form_class=FilterForm,
        search_fields=("name", "number", "site_address", "program"),
        template="commercial/portal/field_new_collections.html",
        title="New collections",
        extra={**context, "start_unavailable": _start_unavailable(context)},
    )


@never_cache
@require_safe
def new_collection(request, project_id):
    scope_header = request.headers.get(SCOPE_HEADER)
    if not request.user.is_authenticated:
        if scope_header is not None:
            return HttpResponse(status=401, headers={STATE_HEADER: "sign-in-required"})
        return redirect_to_login(request.get_full_path())
    require_client_user(request.user)
    device = _current_device(request)
    if scope_header is not None:
        if error := scope_error(device, scope_header):
            return HttpResponseForbidden(headers={STATE_HEADER: error})
    elif device is None or device.revoked_at is not None:
        return _registration_required(
            request, "An active browser registration is required to start a new collection."
        )
    project = get_object_or_404(eligible_projects(request.user), pk=project_id)
    context = collection_context(request, device)
    unavailable = _start_unavailable(context)
    if scope_header is not None and unavailable:
        return HttpResponse(status=409, headers={STATE_HEADER: OFFLINE_WINDOW_EXPIRED})
    form = FieldNewCollectionForm()
    return render(
        request,
        "commercial/portal/field_new_collection.html",
        {
            "page_title": "Start new collection",
            "project": project,
            "form": None if unavailable else form,
            "start_unavailable": unavailable,
            "prepared_at": now(),
            "sources_json": json.dumps(sources_by_matrix()),
            **context,
        },
    )
