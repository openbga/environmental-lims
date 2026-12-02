"""Registered client browsers, planned sample collection and the intake device register."""

from uuid import UUID, uuid4

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from . import field_devices
from .field_device_forms import (
    FieldDeviceFilter,
    FieldDeviceRegistrationForm,
    FieldDeviceRevocationForm,
    FieldSampleCollectionForm,
)
from .forms import FilterForm, apply_errors
from .lists import grid_response
from .models import FieldCollectionDelivery, FieldDevice, Submission, SubmissionSample
from .permissions import INTAKE_ROLES, client_required, staff_role_required
from .pricing import test_label

BROWSER_COOKIE = "field_browser"
BROWSER_COOKIE_MAX_AGE = 365 * 24 * 60 * 60

_DEVICE_SORTS = {
    "name": "name",
    "status": "is_revoked",
    "client": "client__name",
    "owner": "owner__username",
    "registered": "registered_at",
    "revoked": "revoked_at",
}
_PLANNED_SAMPLE_SORTS = {
    "sample": "client_sample_id",
    "project": "submission__project__name",
    "submission": "submission__number",
    "coc": "submission__coc_reference",
    "planned": "planned_collection_on",
}


def _browser_id(request):
    value = request.get_signed_cookie(BROWSER_COOKIE, default="", max_age=BROWSER_COOKIE_MAX_AGE)
    try:
        return UUID(value)
    except ValueError:
        return None


def _active_device(request):
    device = field_devices.current_device(request.user, _browser_id(request))
    return device if device and device.revoked_at is None else None


def _registration_required(request):
    messages.error(request, "An active browser registration is required to record collections.")
    return redirect("field:device")


@never_cache
@client_required
@require_http_methods(["GET", "HEAD", "POST"])
def client_device(request):
    browser_id = _browser_id(request)
    form = FieldDeviceRegistrationForm(request.POST if request.method == "POST" else None)
    if request.method == "POST":
        if browser_id is None:
            form.add_error(None, "Enable cookies for this site, reload this page and try again.")
        elif form.is_valid():
            try:
                field_devices.register_device(
                    actor=request.user, browser_id=browser_id, **form.cleaned_data
                )
            except ValidationError as exc:
                apply_errors(form, exc)
            else:
                messages.success(request, "This browser is registered.")
                return redirect("field:device")

    device = field_devices.current_device(request.user, browser_id) if browser_id else None
    response = render(
        request,
        "commercial/portal/field_device.html",
        {"page_title": "Field device", "device": device, "form": form},
    )
    # The signed UUID identifies a browser profile. The session still authenticates its user.
    if request.method == "GET" and browser_id is None:
        response.set_signed_cookie(
            BROWSER_COOKIE,
            str(uuid4()),
            max_age=BROWSER_COOKIE_MAX_AGE,
            path=reverse("field:device"),
            secure=settings.SESSION_COOKIE_SECURE,
            httponly=True,
            samesite="Lax",
        )
    return response


@never_cache
@client_required
@require_safe
def planned_samples(request):
    if _active_device(request) is None:
        return _registration_required(request)
    return grid_response(
        request,
        queryset=field_devices.collection_candidates(request.user).select_related(
            "submission__project"
        ),
        columns=_PLANNED_SAMPLE_SORTS,
        default_sort="planned",
        form_class=FilterForm,
        search_fields=(
            "client_sample_id",
            "submission__project__name",
            "submission__number",
            "submission__coc_reference",
        ),
        template="commercial/portal/field_planned_samples.html",
        title="Planned samples",
    )


def _previous_collection(request, device):
    try:
        delivery_id = UUID(request.POST.get("delivery_id", ""))
    except ValueError:
        return None
    receipt = (
        FieldCollectionDelivery.objects.select_related("event")
        .filter(device=device, delivery_id=delivery_id)
        .first()
    )
    return receipt.event if receipt else None


@never_cache
@client_required
@require_http_methods(["GET", "HEAD", "POST"])
def collect_sample(request, submission_id, sample_id):
    device = _active_device(request)
    if device is None:
        return _registration_required(request)
    sample = (
        field_devices.client_collection_samples(request.user)
        .select_related("submission__project")
        .filter(submission_id=submission_id, pk=sample_id)
        .first()
    )
    previous_event = _previous_collection(request, device) if request.method == "POST" else None
    same_target = (
        previous_event is not None
        and previous_event.object_id == str(submission_id)
        and previous_event.after["sample_id"] == sample_id
    )
    if sample is None:
        if not same_target:
            raise Http404
        # The sampler can confirm an earlier save after another user removed the sample.
        # The shipment must still belong to the active account's current client.
        submission = get_object_or_404(
            Submission,
            pk=submission_id,
            client__users=request.user,
            client_id=device.client_id,
            client__users__is_active=True,
        )
    else:
        submission = sample.submission
    if previous_event is None and not field_devices.collection_is_eligible(sample):
        messages.error(
            request, "This sample is no longer awaiting collection on a draft submission."
        )
        return redirect("field:planned-samples")

    form = FieldSampleCollectionForm(
        request.POST if request.method == "POST" else None,
        sample=sample,
        submission=submission,
        original=previous_event.after if same_target else None,
    )
    if request.method == "POST" and form.is_valid():
        try:
            outcome = field_devices.deliver_collection(
                actor=request.user,
                browser_id=device.browser_id,
                submission_id=submission_id,
                sample_id=sample_id,
                **form.cleaned_data,
            )
        except PermissionDenied:
            return _registration_required(request)
        except (Submission.DoesNotExist, SubmissionSample.DoesNotExist) as exc:
            raise Http404 from exc
        except ValidationError as exc:
            apply_errors(form, exc)
        else:
            if outcome == "conflict":
                messages.error(
                    request,
                    "This delivery was already used with different collection details. "
                    "The laboratory has kept both entries for review.",
                )
            else:
                messages.success(
                    request,
                    "Collection already recorded."
                    if outcome == "replayed"
                    else "Collection recorded.",
                )
            return redirect("field:planned-samples")
    if sample is None:
        messages.error(
            request, "This sample was removed from the shipment. Check the original submission."
        )
        return redirect("field:planned-samples")
    with timezone.override(form.time_zone):
        return render(
            request,
            "commercial/portal/field_collect_sample.html",
            {
                "page_title": "Record collection",
                "sample": sample,
                "form": form,
                "requested_tests": sorted(
                    test_label(test) for test in sample.tests.select_related("method", "analyte")
                ),
                "containers": sample.containers.order_by("pk"),
            },
        )


def _intake_devices():
    return FieldDevice.objects.select_related("client", "owner", "revoked_by")


@staff_role_required(*INTAKE_ROLES)
@require_safe
def field_device_list(request):
    def status_filter(queryset, cleaned):
        if cleaned["status"]:
            return queryset.filter(is_revoked=cleaned["status"] == "revoked")
        return queryset

    return grid_response(
        request,
        queryset=_intake_devices().annotate(is_revoked=Q(revoked_at__isnull=False)),
        columns=_DEVICE_SORTS,
        default_sort="-registered",
        form_class=FieldDeviceFilter,
        search_fields=("name", "client__name", "owner__username"),
        refine=status_filter,
        template="commercial/field_device_list.html",
        title="Field devices",
    )


@staff_role_required(*INTAKE_ROLES)
@require_safe
def field_device_detail(request, pk):
    device = get_object_or_404(_intake_devices(), pk=pk)
    return render(
        request,
        "commercial/field_device_detail.html",
        {"page_title": device.name, "device": device},
    )


@staff_role_required(*INTAKE_ROLES)
@require_http_methods(["GET", "HEAD", "POST"])
def field_device_revoke(request, pk):
    device = get_object_or_404(_intake_devices(), pk=pk)
    if device.revoked_at:
        messages.error(request, "This device has already been revoked.")
        return redirect("commercial:field-device-detail", pk=pk)

    form = FieldDeviceRevocationForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            field_devices.revoke_device(actor=request.user, pk=device.pk, **form.cleaned_data)
        except ValidationError as exc:
            apply_errors(form, exc)
        else:
            messages.success(request, "This registration is revoked.")
            return redirect("commercial:field-device-detail", pk=pk)
    return render(
        request,
        "commercial/field_device_revoke.html",
        {"page_title": "Revoke device", "device": device, "form": form},
    )
