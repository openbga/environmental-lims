"""Attribute a sampler's handover directly to the laboratory."""

import json
from uuid import UUID

from django import forms
from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from receipt import services as receipt_services
from receipt.forms import StyledForm

from . import direct_handover
from .field_collection_access import (
    OFFLINE_WINDOW_EXPIRED,
    SCOPE_HEADER,
    STATE_HEADER,
    collection_context,
    collection_login_marker,
    scope_error,
)
from .field_device_views import _current_device, _handover_registration_error, _json_object
from .forms import apply_errors
from .models import Submission, SubmissionSnapshot
from .permissions import require_client_user

_MAX_DELIVERY_BYTES = 16 * 1024
_DELIVERY_FIELDS = {
    "delivery_id",
    "handed_over_at",
    "offset_minutes",
    "bottle_codes",
    "condition",
    "seal_numbers",
}


class DirectHandoverForm(StyledForm, forms.Form):
    condition = forms.CharField(label="Bottle condition", max_length=160)
    seal_numbers = forms.CharField(
        label="Observed seal numbers",
        max_length=500,
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
    )


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def hand_over(request, submission_id, snapshot_number, sample_id):
    scope = request.headers.get(SCOPE_HEADER)
    if not request.user.is_authenticated:
        if scope is not None:
            return HttpResponse(status=401, headers={STATE_HEADER: "sign-in-required"})
        return redirect_to_login(request.get_full_path())
    require_client_user(request.user)
    device = _current_device(request)
    if scope is not None and (error := scope_error(device, scope)):
        return HttpResponse(status=403, headers={STATE_HEADER: error})
    shipment = get_object_or_404(Submission, pk=submission_id, client_id=request.user.client_id)
    snapshot = get_object_or_404(
        shipment.snapshots, number=snapshot_number, outcome=SubmissionSnapshot.Outcome.ACCEPTED
    )
    if not any(row.get("id") == sample_id for row in snapshot.data.get("samples", ())):
        raise Http404

    if scope is not None and request.method == "HEAD" and "delivery_id" in request.GET:
        # A saved observation may still need reconciliation after the sample becomes unavailable.
        try:
            delivery_id = UUID(request.GET["delivery_id"])
        except ValueError:
            return HttpResponseBadRequest()
        recorded = direct_handover.delivery_recorded(
            actor=request.user,
            device=device,
            shipment=shipment,
            snapshot=snapshot,
            sample_id=sample_id,
            delivery_id=delivery_id,
        )
        return HttpResponse(
            status=204, headers={STATE_HEADER: "recorded" if recorded else "unconfirmed"}
        )

    access = collection_context(request, device)
    checking = scope is not None and request.method != "POST"
    if checking and access["field_offline_until"] <= access["field_server_now"]:
        return HttpResponse(status=409, headers={STATE_HEADER: OFFLINE_WINDOW_EXPIRED})

    sample = None
    sampler_name = ""
    form = None
    capture = {}
    registration_required = device is None or device.revoked_at is not None
    if not registration_required:
        if not shipment.snapshots.filter(
            outcome=SubmissionSnapshot.Outcome.ACCEPTED, number__gt=snapshot_number
        ).exists():
            sample = direct_handover.available_samples(shipment, snapshot).get(sample_id)
        if checking and (request.method == "HEAD" or sample is None):
            return HttpResponse(status=204 if sample else 409)
        if sample is not None:
            sampler_name = receipt_services.custody_name(request.user)
            login = collection_login_marker(request, device)
            if login:
                capture["field_direct_handover_login"] = login
            if login and access["field_offline_until"] > access["field_server_now"]:
                capture["field_direct_handover_window"] = direct_handover.issue_capture_window(
                    scope=access["field_scope"],
                    snapshot=snapshot,
                    sample_id=sample_id,
                    verified_at=access["field_verified_at"],
                    offline_until=access["field_offline_until"],
                    sampler_name=sampler_name,
                    device_name=device.name,
                )
            form = DirectHandoverForm(request.POST if request.method == "POST" else None)
            if form.is_valid():
                try:
                    direct_handover.record_handover(
                        actor=request.user,
                        browser_id=device.browser_id,
                        submission_id=shipment.pk,
                        snapshot_number=snapshot.number,
                        sample_id=sample_id,
                        **form.cleaned_data,
                    )
                except Submission.DoesNotExist as exc:
                    raise Http404 from exc
                except PermissionDenied:
                    # Registration or client access may have changed since the form was opened.
                    device = _current_device(request)
                    if device is None or device.revoked_at is None:
                        raise
                    access = collection_context(request, device)
                    registration_required = True
                    sample = None
                    sampler_name = ""
                    form = None
                    capture = {}
                except ValidationError as exc:
                    apply_errors(form, exc)
                else:
                    messages.success(
                        request, "Handover recorded. Laboratory confirmation is pending."
                    )
                    return redirect("client_commercial:submission-detail", pk=shipment.pk)

    return render(
        request,
        "commercial/portal/direct_handover.html",
        {
            "page_title": "Hand over to laboratory",
            "shipment": shipment,
            "snapshot": snapshot,
            "sample": sample,
            "sample_id": sample_id,
            "device": device,
            "sampler_name": sampler_name,
            "registration_required": registration_required,
            "form": form,
            **access,
            **capture,
        },
    )


@never_cache
@require_POST
def deliver(request, submission_id, snapshot_number, sample_id):
    """Deliver a saved direct handover from its active registration."""
    if not request.user.is_authenticated:
        return JsonResponse(
            {"error": "Sign in to send this direct handover."},
            status=401,
            headers={STATE_HEADER: "sign-in-required"},
        )
    try:
        require_client_user(request.user)
    except PermissionDenied:
        return _handover_registration_error("registration-required")
    scope = request.headers.get(SCOPE_HEADER, "")
    device = _current_device(request)
    if error := scope_error(device, scope):
        return _handover_registration_error(error)

    try:
        if request.content_type != "application/json":
            raise ValueError
        body = request.read(_MAX_DELIVERY_BYTES + 1)
        if len(body) > _MAX_DELIVERY_BYTES:
            return JsonResponse({"error": "This direct handover is too large."}, status=400)
        payload = json.loads(body.decode(), object_pairs_hook=_json_object)
        if not isinstance(payload, dict) or payload.keys() != _DELIVERY_FIELDS:
            raise ValueError
    except ValueError, OSError, RecursionError:
        return JsonResponse({"error": "Send valid direct handover details."}, status=400)

    try:
        event = direct_handover.deliver_handover(
            actor=request.user,
            browser_id=device.browser_id,
            scope=scope,
            capture_window=request.headers.get(direct_handover.CAPTURE_WINDOW_HEADER, ""),
            submission_id=submission_id,
            snapshot_number=snapshot_number,
            sample_id=sample_id,
            **payload,
        )
    except PermissionDenied:
        return _handover_registration_error(
            scope_error(_current_device(request), scope) or "registration-required"
        )
    except Submission.DoesNotExist:
        return JsonResponse({"error": "This shipment is unavailable."}, status=404)
    except ValidationError as exc:
        status = 409 if isinstance(exc, direct_handover.DeliveryConflict) else 400
        return JsonResponse({"error": " ".join(exc.messages)}, status=status)
    return JsonResponse({"delivery_id": event.after["delivery_id"]})
