"""A signed-in client records one side of a bottle transfer."""

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from core.models import AuditEvent

from . import sampler_transfers as transfers
from .field_device_forms import BottleConditionForm, SamplerTransferForm, WithdrawTransferForm
from .field_device_views import _current_device, _registration_required
from .forms import apply_errors
from .models import Submission, SubmissionSnapshot
from .permissions import client_required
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
