"""Online attachment and authenticated downloads for field collection photos."""

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import content_disposition_header
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from core.models import AuditEvent

from . import collection_photos
from .field_device_forms import CollectionPhotoForm
from .field_device_views import _current_device, _registration_required
from .forms import apply_errors
from .models import CollectionPhoto, Submission
from .permissions import INTAKE_ROLES, client_required, staff_role_required

_ORIGINAL_BROWSER = (
    "Use the active field device registration that recorded this collection "
    "to add a collection photo."
)


def _recorded_collection(submission, collection_id):
    try:
        return collection_photos.get_collection(submission=submission, collection_id=collection_id)
    except AuditEvent.DoesNotExist as exc:
        raise Http404 from exc


@never_cache
@client_required
@require_http_methods(["GET", "HEAD", "POST"])
def add_photo(request, submission_id, collection_id):
    shipment = get_object_or_404(Submission, pk=submission_id, client_id=request.user.client_id)
    collection = _recorded_collection(shipment, collection_id)
    if collection.actor_id != request.user.pk:
        raise PermissionDenied
    device = _current_device(request)
    if (
        device is None
        or device.revoked_at is not None
        or device.pk != collection.after.get("field_device_id")
    ):
        return _registration_required(request, _ORIGINAL_BROWSER)

    bound = request.method == "POST"
    form = CollectionPhotoForm(request.POST if bound else None, request.FILES if bound else None)
    valid = form.is_valid()
    if bound and sum(len(files) for _, files in request.FILES.lists()) > 1:
        form.add_error("uploaded", "Choose one photo file at a time.")
        valid = False
    if valid:
        try:
            _, created = collection_photos.add_collection_photo(
                actor=request.user,
                browser_id=device.browser_id,
                submission_id=shipment.pk,
                collection_id=collection.pk,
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
            messages.success(
                request,
                "Collection photo recorded."
                if created
                else "This collection photo was already recorded.",
            )
            return redirect("client_commercial:submission-detail", pk=shipment.pk)

    collection_photos.load_photo_metadata([collection])
    collection.collected = collection_photos._collected(collection.after)
    return render(
        request,
        "commercial/portal/collection_photo_form.html",
        {
            "page_title": "Add collection photo",
            "shipment": shipment,
            "collection": collection,
            "device": device,
            "form": form,
            "photo_count": len(collection.sampler_photos),
            "photo_limit": collection_photos.MAX_PHOTOS_PER_COLLECTION,
        },
    )


def _download(request, shipments, pk, collection_id, photo_id):
    submission = get_object_or_404(shipments.only("pk"), pk=pk)
    collection = _recorded_collection(submission, collection_id)
    head = request.method == "HEAD"
    photos = CollectionPhoto.objects.all() if head else CollectionPhoto.objects.with_content()
    photo = get_object_or_404(photos, pk=photo_id, collection=collection)
    extension = "jpg" if photo.content_type == "image/jpeg" else "png"
    filename = f"collection-{photo.pk}.{extension}"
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
def staff_download(request, pk, collection_id, photo_id):
    # Staff see a shipment once the client sends it, as on the submission page.
    shipments = Submission.objects.exclude(status=Submission.Status.DRAFT)
    return _download(request, shipments, pk, collection_id, photo_id)


@client_required
@require_safe
def client_download(request, pk, collection_id, photo_id):
    shipments = Submission.objects.filter(client_id=request.user.client_id)
    return _download(request, shipments, pk, collection_id, photo_id)
