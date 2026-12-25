"""Prepare, start and send an unplanned field collection on a registered browser.

Both pages only read: the sampler's entries stay in the browser. Sending one saved entry is a
separate request from the review list on Field device and New collections.
"""

import json

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils.timezone import now
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_safe

from receipt.models import Project

from . import field_new_collections
from .field_collection_access import (
    OFFLINE_WINDOW_EXPIRED,
    RECORDED_HEADER,
    SCOPE_HEADER,
    STATE_HEADER,
    collection_context,
    collection_login_marker,
    scope_error,
)
from .field_device_forms import FieldNewCollectionForm, SavedCollectionPhotoForm
from .field_device_views import _current_device, _delivery_clock, _registration_required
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
        extra={
            **context,
            "field_search_login": collection_login_marker(request, device),
            "start_unavailable": _start_unavailable(context),
        },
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
            "photo_form": SavedCollectionPhotoForm(),
            "prepared_at": now(),
            "sources_json": json.dumps(sources_by_matrix()),
            **context,
        },
    )


_SEND_REGISTRATION_ERRORS = {
    "registration-required": "Register this browser on Field device to send collections.",
    "registration-revoked": "The laboratory revoked this browser registration.",
    "scope-mismatch": "Send this collection from the browser registration that saved it.",
}


def _send_refused(state, status, error, **extra):
    return JsonResponse({"state": state, "error": error, **extra}, status=status)


def _registration_refused(state):
    state = state if state in _SEND_REGISTRATION_ERRORS else "registration-required"
    return JsonResponse(
        {"state": state, "error": _SEND_REGISTRATION_ERRORS[state]},
        status=403,
        headers={STATE_HEADER: state},
    )


def _problems(exc, form):
    """Each refusal as label and messages, in the order the sampler sees the form."""
    labels = {"project": "Project", "field_labels": "Field labels"} | {
        name: field.label or name.replace("_", " ").capitalize()
        for name, field in form.fields.items()
    }
    if hasattr(exc, "error_dict"):
        return [
            {"field": name, "label": labels.get(name, ""), "messages": messages}
            for name, messages in exc.message_dict.items()
        ]
    return [{"field": "", "label": "", "messages": exc.messages}]


@never_cache
@require_POST
def send_new_collection(request):
    """Send one saved unplanned collection. JSON in the reply; the body is the saved form."""
    received_at = now()
    if not request.user.is_authenticated:
        return JsonResponse(
            {"state": "sign-in-required", "error": "Sign in to send this collection."},
            status=401,
            headers={STATE_HEADER: "sign-in-required"},
        )
    try:
        require_client_user(request.user)
    except PermissionDenied:
        return _registration_refused("registration-required")
    scope = request.headers.get(SCOPE_HEADER, "")
    device = _current_device(request)
    if error := scope_error(device, scope):
        return _registration_refused(error)
    try:
        project_id = int(request.POST.get("project", ""))
    except ValueError:
        return _send_refused("invalid-request", 400, "Send a saved collection with its project.")

    form = FieldNewCollectionForm(request.POST)

    def read_entry(retry):
        nonlocal form
        form = FieldNewCollectionForm(request.POST, retry=retry)
        if not form.is_valid():
            raise ValidationError(form.errors.as_data())
        entry = {**form.entry(), "photo": photo}
        if "field_labels" in request.POST or "use_field_labels" in request.POST:
            entry["field_labels"] = request.POST.getlist("field_labels")
        return entry

    try:
        photo = SavedCollectionPhotoForm.read(request.POST, request.FILES)
        outcome, submission = field_new_collections.send_new_collection(
            actor=request.user,
            browser_id=device.browser_id,
            project_id=project_id,
            delivery_id=request.POST.get("delivery_id", ""),
            read_entry=read_entry,
            delivery_clock=_delivery_clock(request.POST, received_at),
        )
    except PermissionDenied:
        return _registration_refused(scope_error(_current_device(request), scope))
    except Project.DoesNotExist:
        return _send_refused(
            "project-unavailable", 404, "This project is not available to your account."
        )
    except ValidationError as exc:
        problems = _problems(exc, form)
        return _send_refused(
            "collection-invalid",
            422,
            "The laboratory could not accept this collection.",
            problems=problems,
        )
    confirmation = {
        "submission": submission.number,
        "url": reverse("client_commercial:submission-detail", args=[submission.pk]),
    }
    if outcome == "identifier-used":
        # The identifier belongs to a planned collection, whose shipment may still be a draft.
        return _send_refused(
            "delivery-identifier-used",
            409,
            "This saved entry's identifier was already used on this browser for another "
            "collection, so the laboratory did not record it as a new collection. It noted the "
            "attempt for staff. Contact the laboratory about this entry.",
        )
    if outcome == "conflict":
        return _send_refused(
            "delivery-conflict",
            409,
            f"The laboratory already has a different collection sent as {submission.number} "
            "under this saved entry. It kept that original and recorded this attempt for staff "
            "to compare.",
            **confirmation,
        )
    return JsonResponse(
        {"state": outcome, **confirmation},
        headers={RECORDED_HEADER: request.POST.get("delivery_id", "")},
    )
