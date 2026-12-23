"""Connected pickup actions for intake and the registered sampler, on the same shipment."""

from functools import partial

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from core import lab_ops
from receipt.forms import StyledForm

from . import pickups
from .field_device_views import _current_device, _registration_required
from .forms import apply_errors
from .models import Submission
from .permissions import INTAKE_ROLES, client_required, staff_role_required


class PickupForm(StyledForm, forms.Form):
    reference = forms.CharField(
        required=False,
        max_length=80,
        label="Pickup reference",
        help_text="Check a ticket number or save a typed reference without contacting Lab Ops.",
    )
    state = forms.CharField(required=False, widget=forms.HiddenInput())


@never_cache
@client_required
@require_http_methods(["GET", "HEAD", "POST"])
def sampler(request, pk):
    shipment = get_object_or_404(Submission, pk=pk, client_id=request.user.client_id)
    device = _current_device(request)
    if not device or device.revoked_at:
        return _registration_required(
            request, "Use your registered field browser to match a pickup."
        )
    return _page(request, shipment, device)


@never_cache
@staff_role_required(*INTAKE_ROLES)
@require_http_methods(["GET", "HEAD", "POST"])
def intake(request, pk):
    shipment = get_object_or_404(Submission.objects.exclude(status=Submission.Status.DRAFT), pk=pk)
    return _page(request, shipment, None)


def _report_link(request, linked):
    if linked:
        messages.success(request, "Pickup matched and custody link confirmed.")
    else:
        messages.warning(
            request, "Pickup matched. Custody link pending. Intake staff can retry here."
        )


def _page(request, shipment, device):
    staff = device is None
    detail = "commercial:submission-detail" if staff else "client_commercial:submission-detail"
    back = reverse(detail, args=[shipment.pk])
    args = {
        "actor": request.user,
        "submission_id": shipment.pk,
        "browser_id": device.browser_id if device else None,
    }
    try:
        edit = pickups.edit_state(**args)
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return redirect(back)
    except Submission.DoesNotExist as exc:
        raise Http404 from exc
    shipment, pickup = edit.shipment, edit.pickup
    retry_only = edit.token is None
    matched = pickup and not pickup["manual"]
    post = request.POST if request.method == "POST" else None
    form = PickupForm(
        post, initial={"state": edit.token, "reference": pickup["number"] if pickup else ""}
    )
    if matched:
        form.fields.pop("reference")
    elif not pickups.enabled():
        form.fields[
            "reference"
        ].help_text = "Enter the number or reference from the pickup request."
    options, cursor = None, ""
    if form.is_valid():
        action = post.get("action")
        try:
            if retry_only and (action != "retry" or "confirm" in post):
                raise ValidationError("Only the pending custody link can be retried.")
            if action == "manual":
                pickups.record_manual(
                    **args,
                    number=form.cleaned_data.get("reference", ""),
                    token=form.cleaned_data["state"],
                )
                messages.success(request, "Pickup reference saved without contacting Lab Ops.")
                return redirect(back)
            if action == "refresh":
                pickups.check(**args)
                messages.success(request, "Pickup details checked.")
                return redirect(back)
            if (action == "retry" and staff and matched) or "confirm" in post:
                if "confirm" in post:
                    pickups.check(**args, option=post["confirm"])
                lab_ops.send_after_commit(
                    partial(pickups.send_link, **args),
                    partial(_report_link, request),
                )
                return redirect(back)
            if action not in ("browse", "check") and "cursor" not in post:
                raise ValidationError("Choose how to record the pickup.")
            number = ""
            if action == "check":
                number = form.cleaned_data.get("reference", "")
                if not number:
                    raise ValidationError({"reference": "Enter a pickup number to check."})
            options, cursor = pickups.choices(
                **args,
                token=form.cleaned_data["state"],
                number=number,
                cursor=post.get("cursor", ""),
            )
        except ValidationError as exc:
            apply_errors(form, exc)
    return render(
        request,
        "commercial/pickup.html",
        {
            "page_title": "Shipment pickup",
            "layout": "base.html" if staff else "layouts/portal.html",
            "listing": "commercial:submission-list"
            if staff
            else "client_commercial:submission-list",
            "cancel_url": back,
            "shipment": shipment,
            "device": device,
            "form": form,
            "pickup": pickup,
            "staff": staff,
            "matched": matched,
            "retry_only": retry_only,
            "connected": pickups.enabled(),
            "options": options,
            "cursor": cursor,
            "request_url": pickups.request_url() if options == [] and not cursor else "",
        },
    )
