"""A signed-in client records one side of a bottle transfer."""

from django.contrib import messages
from django.core.exceptions import PermissionDenied, RequestDataTooBig, ValidationError
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from core.models import AuditEvent

from . import sampler_transfers as transfers
from .field_collection_access import SCOPE_HEADER, STATE_HEADER, collection_context, scope_error
from .field_device_forms import (
    BottleConditionForm,
    OfflineTransferForm,
    SamplerTransferForm,
    WithdrawTransferForm,
)
from .field_device_views import (
    _current_device,
    _handover_confirmation,
    _handover_payload,
    _handover_registration_error,
    _registration_required,
)
from .field_dispatch import DispatchConflict
from .forms import apply_errors
from .models import Submission, SubmissionSnapshot
from .permissions import client_required, require_client_user
from .selectors import history

_REGISTRATION = "Use your active registered browser to record a transfer between samplers."


@never_cache
@client_required
@require_http_methods(["GET", "HEAD", "POST"])
def record(request, submission_id, snapshot_number, transfer_id=None, operation="offer"):
    shipment = get_object_or_404(
        Submission.objects.select_related("order"),
        pk=submission_id,
        client_id=request.user.client_id,
    )
    snapshot = get_object_or_404(
        shipment.snapshots, number=snapshot_number, outcome=SubmissionSnapshot.Outcome.ACCEPTED
    )
    device = _current_device(request)
    if device is None or device.revoked_at is not None:
        return _registration_required(request, _REGISTRATION)
    data = request.POST if request.method == "POST" else None
    target = {"submission_id": shipment.pk, "snapshot_number": snapshot.number}
    offer = None
    unavailable = ""
    if operation == "offer":
        form = SamplerTransferForm(data, shipment=shipment, snapshot=snapshot, actor=request.user)
        action = transfers.relinquish
        title = "Transfer bottles"
        success = "Handover recorded. The receiving sampler still needs to confirm."
        if not form.has_choices:
            unavailable = "No collected bottles on this version are available for transfer."
        elif not form.has_partners:
            unavailable = (
                "Another active portal account for this client is needed to receive bottles."
            )
    else:
        offer = get_object_or_404(
            history(shipment),
            pk=transfer_id,
            action=transfers.RELINQUISHED,
            after__snapshot_id=str(snapshot.pk),
        )
        target["transfer_id"] = transfer_id
        if operation == "confirm":
            if offer.after["receiver_id"] != request.user.pk:
                messages.error(
                    request, "Only the named receiving sampler can confirm this transfer."
                )
                return redirect("client_commercial:submission-detail", pk=shipment.pk)
            form = BottleConditionForm(data)
            action = transfers.confirm
            title = "Confirm receiving bottles"
            success = "Receipt by the field sampler confirmed."
        else:
            if offer.actor_id != request.user.pk:
                messages.error(request, "Only the sender can withdraw this transfer.")
                return redirect("client_commercial:submission-detail", pk=shipment.pk)
            form = WithdrawTransferForm(data)
            action = transfers.withdraw
            title = "Withdraw transfer"
            success = "Transfer withdrawn. The original observations remain on this shipment."
        if (
            history(shipment)
            .filter(
                action__in=(transfers.RECEIVED, transfers.WITHDRAWN),
                after__transfer_id=str(transfer_id),
            )
            .exists()
        ):
            unavailable = "This transfer was already confirmed or withdrawn."
    if not unavailable and form.is_valid():
        try:
            action(actor=request.user, browser_id=device.browser_id, **target, **form.cleaned_data)
        except (Submission.DoesNotExist, AuditEvent.DoesNotExist) as exc:
            raise Http404 from exc
        except PermissionDenied:
            return _registration_required(request, _REGISTRATION)
        except ValidationError as exc:
            apply_errors(form, exc)
        else:
            messages.success(request, success)
            return redirect("client_commercial:submission-detail", pk=shipment.pk)
    return render(
        request,
        "commercial/portal/sampler_transfer.html",
        {
            "page_title": title,
            "operation": operation,
            "form": form,
            "shipment": shipment,
            "snapshot": snapshot,
            "offer": offer,
            "sampler_name": transfers.name(request.user),
            "device": device,
            "unavailable": unavailable,
        },
    )


_DELIVERY_FIELDS = {
    "delivery_id",
    "side",
    "other_id",
    "bottle_codes",
    "condition",
    "seal_numbers",
    "handed_over_at",
    "offset_minutes",
}
_MAX_DELIVERY_BYTES = 1024 * 1024


@never_cache
@client_required
@require_safe
def prepare(request, submission_id, snapshot_number):
    """Prepare one blank transfer for either sampler, on their registered browser."""
    shipment = get_object_or_404(Submission, pk=submission_id, client_id=request.user.client_id)
    snapshot = get_object_or_404(
        shipment.snapshots, number=snapshot_number, outcome=SubmissionSnapshot.Outcome.ACCEPTED
    )
    device = _current_device(request)
    scope = request.headers.get(SCOPE_HEADER)
    if scope is not None and (error := scope_error(device, scope)):
        return _handover_registration_error(error)
    if device is None or device.revoked_at:
        return _registration_required(request, _REGISTRATION)
    access = collection_context(request, device)
    form = OfflineTransferForm(shipment=shipment, snapshot=snapshot, actor=request.user)
    unavailable = ""
    if shipment.status != Submission.Status.ACCEPTED or not form.has_choices:
        unavailable = "No collected bottles on this version are available for transfer."
    elif not form.has_partners:
        unavailable = "Another active portal account for this client is needed to transfer bottles."
    elif access["field_offline_until"] <= access["field_server_now"]:
        unavailable = "Offline access is unavailable. Sign in again or use a connected transfer."
    return render(
        request,
        "commercial/portal/prepare_transfer.html",
        {
            "page_title": "Prepare transfer",
            "form": form,
            "shipment": shipment,
            "snapshot": snapshot,
            "sampler_name": transfers.name(request.user),
            "device": device,
            "unavailable": unavailable,
            "delivery_max_bytes": _MAX_DELIVERY_BYTES,
            **access,
        },
    )


@never_cache
@require_POST
def deliver(request, submission_id, snapshot_number):
    """Acknowledge one saved observation. Acknowledgement does not imply a match."""
    if not request.user.is_authenticated:
        return JsonResponse(
            {"error": "Sign in to send this transfer."},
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
        payload, _ = _handover_payload(request, _DELIVERY_FIELDS, _MAX_DELIVERY_BYTES)
    except RequestDataTooBig:
        return JsonResponse(
            {"error": "This transfer is too large. Check the bottles with intake."}, status=400
        )
    except ValueError, OSError, RecursionError:
        return JsonResponse({"error": "Send valid sampler transfer details."}, status=400)

    try:
        event = transfers.deliver(
            actor=request.user,
            browser_id=device.browser_id,
            scope=scope,
            submission_id=submission_id,
            snapshot_number=snapshot_number,
            **payload,
        )
    except PermissionDenied:
        return _handover_registration_error(
            scope_error(_current_device(request), scope) or "registration-required"
        )
    except Submission.DoesNotExist:
        return JsonResponse({"error": "This shipment is unavailable."}, status=404)
    except ValidationError as exc:
        status = 409 if isinstance(exc, DispatchConflict) else 400
        return JsonResponse({"error": " ".join(exc.messages)}, status=status)
    return _handover_confirmation(event)
