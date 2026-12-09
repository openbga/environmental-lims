"""Online attribution of a sampler's handover directly to the laboratory."""

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from receipt import services as receipt_services
from receipt.forms import StyledForm

from . import direct_handover, field_devices
from .field_device_views import _browser_id
from .forms import apply_errors
from .models import Submission, SubmissionSnapshot
from .permissions import client_required


class DirectHandoverForm(StyledForm, forms.Form):
    condition = forms.CharField(label="Bottle condition", max_length=160)
    seal_numbers = forms.CharField(
        label="Observed seal numbers",
        max_length=500,
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
    )


@never_cache
@client_required
@require_http_methods(["GET", "HEAD", "POST"])
def hand_over(request, submission_id, snapshot_number, sample_id):
    shipment = get_object_or_404(Submission, pk=submission_id, client_id=request.user.client_id)
    snapshot = get_object_or_404(
        shipment.snapshots, number=snapshot_number, outcome=SubmissionSnapshot.Outcome.ACCEPTED
    )
    if not any(row.get("id") == sample_id for row in snapshot.data.get("samples", ())):
        raise Http404

    browser_id = _browser_id(request)
    device = field_devices.current_device(request.user, browser_id)
    sample = None
    form = None
    registration_required = device is None or device.revoked_at is not None
    if not registration_required:
        sample = direct_handover.available_samples(shipment, snapshot).get(sample_id)
        if sample is not None:
            form = DirectHandoverForm(request.POST if request.method == "POST" else None)
            if form.is_valid():
                try:
                    direct_handover.record_handover(
                        actor=request.user,
                        browser_id=browser_id,
                        submission_id=shipment.pk,
                        snapshot_number=snapshot.number,
                        sample_id=sample_id,
                        **form.cleaned_data,
                    )
                except Submission.DoesNotExist as exc:
                    raise Http404 from exc
                except PermissionDenied:
                    # Registration or client access may have changed since the form was opened.
                    registration_required = True
                    sample = None
                    form = None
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
            "device": device,
            "sampler_name": receipt_services.custody_name(request.user) if sample else "",
            "registration_required": registration_required,
            "form": form,
        },
    )
