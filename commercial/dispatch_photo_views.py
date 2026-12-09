"""Online submission and authenticated downloads for carrier handover photos."""

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import content_disposition_header
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from core.models import AuditEvent

from . import dispatch_photos
from .field_device_forms import DispatchPhotoForm
from .field_device_views import _current_device, _registration_required
from .forms import apply_errors
from .models import DispatchPhoto, Submission
from .permissions import INTAKE_ROLES, client_required, staff_role_required

_ORIGINAL_BROWSER = (
    "Use the active field device registration that recorded this carrier dispatch "
    "to add a handover photo."
)


def _recorded_dispatch(submission, dispatch_id):
    try:
        return dispatch_photos.get_dispatch(submission=submission, dispatch_id=dispatch_id)
    except AuditEvent.DoesNotExist as exc:
        raise Http404 from exc


@never_cache
@client_required
@require_http_methods(["GET", "HEAD", "POST"])
def add_photo(request, submission_id, dispatch_id):
    shipment = get_object_or_404(Submission, pk=submission_id, client_id=request.user.client_id)
    dispatch = _recorded_dispatch(shipment, dispatch_id)
    if dispatch.actor_id != request.user.pk:
        raise PermissionDenied
    device = _current_device(request)
    if (
        device is None
        or device.revoked_at is not None
        or device.pk != dispatch.after.get("field_device_id")
    ):
        return _registration_required(request, _ORIGINAL_BROWSER)

    bound = request.method == "POST"
    form = DispatchPhotoForm(request.POST if bound else None, request.FILES if bound else None)
    valid = form.is_valid()
    if bound and sum(len(files) for _, files in request.FILES.lists()) > 1:
        form.add_error("uploaded", "Choose one photo file at a time.")
        valid = False
    if valid:
        try:
            _, created = dispatch_photos.add_dispatch_photo(
                actor=request.user,
                browser_id=device.browser_id,
                submission_id=shipment.pk,
                dispatch_id=dispatch.pk,
                kind=form.cleaned_data["kind"],
                uploaded=form.cleaned_data["uploaded"],
                sha256=form.cleaned_data["sha256"],
            )
        except (Submission.DoesNotExist, AuditEvent.DoesNotExist) as exc:
            raise Http404 from exc
        except PermissionDenied:
            return _registration_required(request, _ORIGINAL_BROWSER)
        except ValidationError as exc:
            apply_errors(form, exc)
        else:
            message = (
                "Handover photo recorded."
                if created
                else "This handover photo was already recorded."
            )
            messages.success(request, message)
            return redirect("client_commercial:submission-detail", pk=shipment.pk)

    return render(
        request,
        "commercial/portal/dispatch_photo_form.html",
        {
            "page_title": "Add handover photo",
            "shipment": shipment,
            "dispatch": dispatch,
            "device": device,
            "form": form,
            "photo_count": dispatch.photos.count(),
            "photo_limit": dispatch_photos.MAX_PHOTOS_PER_DISPATCH,
        },
    )


def _download(request, pk, dispatch_id, photo_id, **scope):
    submission = get_object_or_404(Submission.objects.only("pk"), pk=pk, **scope)
    dispatch = _recorded_dispatch(submission, dispatch_id)
    head = request.method == "HEAD"
    photos = DispatchPhoto.objects.all() if head else DispatchPhoto.objects.with_content()
    photo = get_object_or_404(photos, pk=photo_id, dispatch=dispatch)
    extension = "jpg" if photo.content_type == "image/jpeg" else "png"
    filename = f"handover-{photo.pk}.{extension}"
    return HttpResponse(
        b"" if head else photo.content,
        content_type=photo.content_type,
        headers={
            "Content-Disposition": content_disposition_header(True, filename),
            "Content-Length": str(photo.size),
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@staff_role_required(*INTAKE_ROLES)
@require_safe
def staff_download(request, pk, dispatch_id, photo_id):
    return _download(request, pk, dispatch_id, photo_id)


@client_required
@require_safe
def client_download(request, pk, dispatch_id, photo_id):
    return _download(request, pk, dispatch_id, photo_id, client_id=request.user.client_id)
