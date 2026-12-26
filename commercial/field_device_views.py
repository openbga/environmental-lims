"""Registered client browsers, planned sample collection and the intake device register."""

import json
import re
from datetime import UTC, timedelta
from uuid import UUID, uuid4

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied, RequestDataTooBig, ValidationError
from django.db import transaction
from django.db.models import BigIntegerField, Exists, OuterRef, Q, Sum
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseForbidden,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.templatetags.static import static
from django.urls import reverse
from django.utils.timezone import now
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from core.security_headers import BOTTLE_CAMERA_POLICY

from . import (
    field_collection_clock,
    field_collection_recovery,
    field_devices,
    field_dispatch,
    field_readings,
    sampler_transfers,
    submissions,
)
from .field_collection_access import (
    OFFLINE_WINDOW_EXPIRED,
    RECORDED_HEADER,
    SCOPE_HEADER,
    STATE_HEADER,
    allow_field_capture,
    collection_access,
    collection_context,
    collection_login_marker,
    collection_scope,
    scope_error,
)
from .field_device_forms import (
    CarrierDispatchForm,
    FieldDeviceFilter,
    FieldDeviceRegistrationForm,
    FieldDeviceRevocationForm,
    FieldPlannedSampleFilter,
    FieldPreparedBottleLookupForm,
    FieldSampleCollectionForm,
    SavedCollectionPhotoForm,
)
from .forms import SubmissionActionForm, apply_errors
from .labels import container_display, planned_bottle_groups, sample_bottle_facts
from .lists import grid_response
from .models import (
    MAX_DISPATCH_PHOTO_BYTES,
    DispatchPhoto,
    FieldCollectionDelivery,
    FieldDevice,
    Submission,
    SubmissionSample,
    SubmissionSnapshot,
)
from .permissions import INTAKE_ROLES, client_required, require_client_user, staff_role_required
from .pricing import test_label

BROWSER_COOKIE = "field_browser"
BROWSER_COOKIE_MAX_AGE = 365 * 24 * 60 * 60
_DECLARATION_EXPIRED = (
    "Offline shipment access has expired. Sign in again and reopen this shipment."
)
_OFFSET_MINUTES = re.compile(r"-?(?:0|[1-9][0-9]{0,2})")
_MILLISECOND = timedelta(milliseconds=1)
_MAX_DISPATCH_BODY_BYTES = 1024 * 1024
_DISPATCH_DELIVERY_FIELDS = {
    "delivery_id",
    "handed_over_at",
    "offset_minutes",
    "bottle_codes",
    "carrier",
    "tracking",
    "condition",
    "seal_numbers",
}
_HANDOVER_REGISTRATION_ERRORS = {
    "registration-required": "An active browser registration is required to send a handover.",
    "registration-revoked": "The laboratory revoked this browser registration.",
    "scope-mismatch": "Send this handover from its original browser registration.",
}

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


@require_safe
def field_manifest(request):
    """Public launch metadata, identical for every account on this deployment."""
    field_url = reverse("field:device")
    return JsonResponse(
        {
            "id": field_url,
            "name": "OpenBGA Environmental LIMS Field Work",
            "short_name": "Field work",
            "start_url": field_url,
            "scope": field_url,
            "display": "standalone",
            "icons": [
                {
                    "src": static(f"img/field-mark-{size}.png"),
                    "sizes": f"{size}x{size}",
                    "type": "image/png",
                }
                for size in (192, 512)
            ],
        },
        content_type="application/manifest+json",
    )


def _browser_id(request):
    value = request.get_signed_cookie(BROWSER_COOKIE, default="", max_age=BROWSER_COOKIE_MAX_AGE)
    try:
        return UUID(value)
    except ValueError:
        return None


def _current_device(request):
    device = field_devices.current_device(request.user, _browser_id(request))
    request.field_window_device = device
    return device


def _registration_required(
    request, message="An active browser registration is required to record collections."
):
    messages.error(request, message)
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

    device = _current_device(request)
    response = render(
        request,
        "commercial/portal/field_device.html",
        {
            "page_title": "Field device",
            "device": device,
            "form": form,
            "field_recovery_login": collection_login_marker(request, device)
            if device and not device.revoked_at
            else "",
            "handover_photo_kinds": DispatchPhoto.Kind.choices,
            "handover_photo_max_bytes": MAX_DISPATCH_PHOTO_BYTES,
            **collection_context(request, device),
        },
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
    return allow_field_capture(response, enabled=device is not None and device.revoked_at is None)


def _planned_samples(actor):
    return field_devices.collection_candidates(actor).annotate(
        has_requested_tests=Exists(
            SubmissionSample.tests.through.objects.filter(submissionsample_id=OuterRef("pk"))
        )
    )


def _locked_client_shipments(actor):
    return (
        Submission.objects.select_related("client", "project", "quote")
        .select_for_update(of=("self",), no_key=True)
        .filter(client_id=actor.client_id, client__users=actor, client__users__is_active=True)
    )


@never_cache
@client_required
@require_safe
def prepare_shipment(request, submission_id):
    device = _current_device(request)
    if device is None or device.revoked_at is not None:
        return _registration_required(request)

    # The declaration and the collection plans describe the same revision under the draft lock.
    with transaction.atomic():
        shipment = get_object_or_404(
            _locked_client_shipments(request.user),
            pk=submission_id,
            status=Submission.Status.DRAFT,
        )
        samples = list(_planned_samples(request.user).filter(submission=shipment))
        field_context = collection_context(request, device)
        declaration = None
        declaration_unavailable = ""
        if not settings.FIELD_OFFLINE_CAPTURE_DAYS:
            declaration_unavailable = "The laboratory has disabled offline shipment access."
        elif not field_context["field_verified_at"]:
            declaration_unavailable = (
                "Sign in again and reopen this shipment to read its declaration offline."
            )
        elif field_context["field_offline_until"] <= field_context["field_server_now"]:
            declaration_unavailable = _DECLARATION_EXPIRED
        else:
            declaration = submissions.declaration_data(shipment)
        loaded_at = now()
    response = render(
        request,
        "commercial/portal/prepare_shipment.html",
        {
            "page_title": "Prepare shipment for offline use",
            "shipment": shipment,
            "samples": samples,
            "declaration": declaration,
            "declaration_unavailable": declaration_unavailable,
            "declaration_expired": _DECLARATION_EXPIRED,
            "field_review_login": collection_login_marker(request, device),
            "browser_name": device.name,
            "loaded_at": loaded_at,
            "bottle_lookup_form": FieldPreparedBottleLookupForm(),
            **field_context,
        },
    )
    return allow_field_capture(response, bottle_camera=bool(samples))


@never_cache
@client_required
@require_http_methods(["GET", "HEAD", "POST"])
def review_shipment(request, submission_id):
    registration_message = (
        "An active browser registration is required to review and submit a field shipment."
    )
    device = _current_device(request)
    if device is None or device.revoked_at is not None:
        return _registration_required(request, registration_message)

    if request.method == "POST":
        form = SubmissionActionForm(request.POST)
        if not form.is_valid():
            messages.error(request, "Review the current shipment before sending it.")
            return redirect("field:review-shipment", submission_id=submission_id)
        try:
            submitted = field_devices.submit_field_shipment(
                actor=request.user,
                browser_id=device.browser_id,
                submission_id=submission_id,
                expected_revision=form.cleaned_data["expected_revision"],
            )
        except Submission.DoesNotExist as exc:
            raise Http404 from exc
        except PermissionDenied:
            return _registration_required(request, registration_message)
        except ValidationError as exc:
            for message in exc.messages:
                messages.error(request, message)
            return redirect("field:review-shipment", submission_id=submission_id)
        if submitted.status == Submission.Status.SUBMITTED:
            messages.success(request, "Shipment submitted for laboratory review.")
        else:
            messages.info(
                request, "This shipment was already submitted. Check its current status below."
            )
        return redirect("client_commercial:submission-detail", pk=submission_id)

    # The declaration and the revision on the submit button must come from the same draft.
    with transaction.atomic():
        shipment = get_object_or_404(_locked_client_shipments(request.user), pk=submission_id)
        if shipment.status != Submission.Status.DRAFT:
            return redirect("client_commercial:submission-detail", pk=submission_id)
        blocker = field_devices.field_shipment_blocker(shipment)
        declaration = submissions.declaration_data(shipment)
    can_collect = any(
        not sample["collected_at"] and sample["tests"] for sample in declaration["samples"]
    )
    response = render(
        request,
        "commercial/portal/review_shipment.html",
        {
            "page_title": "Review shipment",
            "field_review_login": collection_login_marker(request, device),
            # Load the collection handlers before the first dialog can open.
            "field_scope": collection_scope(device) if can_collect else "",
            "shipment": shipment,
            "declaration": declaration,
            "browser_name": device.name,
            "submit_blocker": blocker,
            "submit_form": SubmissionActionForm(initial={"expected_revision": shipment.revision}),
        },
    )
    return allow_field_capture(response, enabled=can_collect)


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def carrier_dispatch(request, submission_id, snapshot_number):
    scope = request.headers.get(SCOPE_HEADER)
    if not request.user.is_authenticated:
        if scope is not None:
            return HttpResponse(status=401, headers={STATE_HEADER: "sign-in-required"})
        return redirect_to_login(request.get_full_path())
    require_client_user(request.user)
    device = _current_device(request)
    if scope is not None and (error := scope_error(device, scope)):
        return HttpResponseForbidden(headers={STATE_HEADER: error})
    shipment = get_object_or_404(
        Submission.objects.filter(client_id=request.user.client_id), pk=submission_id
    )
    snapshot = get_object_or_404(
        shipment.snapshots, number=snapshot_number, outcome=SubmissionSnapshot.Outcome.ACCEPTED
    )
    registration_message = (
        "An active browser registration is required to record carrier dispatch. "
        "Return to the accepted submission from a browser with an active registration."
    )
    if device is None or device.revoked_at is not None:
        return _registration_required(request, registration_message)
    if scope is not None and request.method == "HEAD" and "delivery_id" in request.GET:
        # Access to the saved observations is independent of whether the bottles can
        # still be dispatched. A lost reply can leave a recorded delivery on the device.
        try:
            delivery_id = UUID(request.GET["delivery_id"])
        except ValueError:
            return HttpResponseBadRequest()
        recorded = (
            field_dispatch.dispatch_events(shipment)
            .filter(
                actor=request.user,
                after__field_device_id=device.pk,
                after__snapshot_id=str(snapshot.pk),
                after__delivery_id=str(delivery_id),
            )
            .exists()
        )
        return HttpResponse(
            status=204, headers={STATE_HEADER: "recorded" if recorded else "unconfirmed"}
        )
    preparing = scope is not None and request.method != "POST"
    if shipment.status != Submission.Status.ACCEPTED:
        if preparing:
            return HttpResponse(status=409)
        messages.error(request, "This shipment is closed for dispatch. Check its current status.")
        return redirect("client_commercial:submission-detail", pk=shipment.pk)
    access = collection_context(request, device)
    if preparing:
        if access["field_offline_until"] <= access["field_server_now"]:
            return HttpResponse(status=409, headers={STATE_HEADER: OFFLINE_WINDOW_EXPIRED})
        if shipment.snapshots.filter(
            outcome=SubmissionSnapshot.Outcome.ACCEPTED, number__gt=snapshot_number
        ).exists():
            return HttpResponse(status=409)
        if request.method == "HEAD":
            available = next(field_dispatch.dispatch_groups(shipment, snapshot), None)
            return HttpResponse(status=204 if available else 409)
    form = CarrierDispatchForm(
        request.POST if request.method == "POST" else None,
        request.FILES if request.method == "POST" else None,
        shipment=shipment,
        snapshot=snapshot,
    )
    if preparing and not form.has_choices:
        return HttpResponse(status=409)
    if form.is_valid():
        try:
            field_dispatch.record_dispatch(
                actor=request.user,
                browser_id=device.browser_id,
                submission_id=shipment.pk,
                snapshot_number=snapshot_number,
                **form.cleaned_data,
            )
        except Submission.DoesNotExist as exc:
            raise Http404 from exc
        except PermissionDenied:
            return _registration_required(request, registration_message)
        except ValidationError as exc:
            apply_errors(form, exc)
        else:
            messages.success(request, "Carrier dispatch recorded.")
            return redirect("client_commercial:submission-detail", pk=shipment.pk)
    response = render(
        request,
        "commercial/portal/carrier_dispatch.html",
        {
            "page_title": "Record carrier dispatch",
            "shipment": shipment,
            "snapshot": snapshot,
            "device": device,
            "form": form,
            "field_dispatch_login": collection_login_marker(request, device),
            "field_dispatch_max_bytes": _MAX_DISPATCH_BODY_BYTES,
            "last_receivers": sampler_transfers.last_receivers(
                sampler_transfers.transfers(shipment, snapshot.pk), form.available_codes()
            ),
            **access,
        },
    )
    if form.has_choices:
        response["Permissions-Policy"] = BOTTLE_CAMERA_POLICY
    return response


def _json_object(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Repeated JSON property")
    return values


def _handover_payload(request, fields, max_bytes):
    """Read the handover observations and, if present, the single original photo."""
    uploaded = None
    if request.content_type == "application/json":
        body = request.read(max_bytes + 1)
    elif request.content_type == "multipart/form-data":
        if (
            request.POST.keys() != {"handover"}
            or request.FILES.keys() != {"uploaded"}
            or len(request.POST.getlist("handover")) != 1
            or len(request.FILES.getlist("uploaded")) != 1
        ):
            raise ValueError
        body = request.POST["handover"].encode("utf-8")
        uploaded = request.FILES["uploaded"]
        fields = fields | {"photo"}
    else:
        raise ValueError
    if len(body) > max_bytes:
        raise RequestDataTooBig
    payload = json.loads(body.decode(), object_pairs_hook=_json_object)
    if not isinstance(payload, dict) or payload.keys() != fields:
        raise ValueError
    return payload, uploaded


def _handover_confirmation(event):
    confirmation = {"delivery_id": event.after["delivery_id"]}
    if "photo" in event.after:
        confirmation["photo"] = event.after["photo"]
    return JsonResponse(confirmation)


def _handover_registration_error(state):
    return JsonResponse(
        {"error": _HANDOVER_REGISTRATION_ERRORS[state]},
        status=403,
        headers={STATE_HEADER: state},
    )


@never_cache
@require_POST
def deliver_carrier_dispatch(request, submission_id, snapshot_number):
    """Deliver a saved handover without navigating away or creating a receipt."""
    if not request.user.is_authenticated:
        return JsonResponse(
            {"error": "Sign in to send this carrier handover."},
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
        payload, uploaded = _handover_payload(
            request, _DISPATCH_DELIVERY_FIELDS, _MAX_DISPATCH_BODY_BYTES
        )
    except RequestDataTooBig:
        return JsonResponse(
            {"error": "This handover is too large. Send fewer bottles at a time."}, status=400
        )
    except ValueError, OSError, RecursionError:
        return JsonResponse({"error": "Send valid carrier handover details."}, status=400)

    try:
        event = field_dispatch.deliver_dispatch(
            actor=request.user,
            browser_id=device.browser_id,
            scope=scope,
            submission_id=submission_id,
            snapshot_number=snapshot_number,
            uploaded=uploaded,
            **payload,
        )
    except PermissionDenied:
        return _handover_registration_error(
            scope_error(_current_device(request), scope) or "registration-required"
        )
    except Submission.DoesNotExist:
        return JsonResponse({"error": "This shipment is unavailable."}, status=404)
    except ValidationError as exc:
        status = 409 if isinstance(exc, field_dispatch.DispatchConflict) else 400
        return JsonResponse({"error": " ".join(exc.messages)}, status=status)
    return _handover_confirmation(event)


@never_cache
@client_required
@require_safe
def planned_samples(request):
    device = _current_device(request)
    if device is None or device.revoked_at is not None:
        return _registration_required(request)

    def match_bottle(queryset, cleaned):
        if not (code := cleaned["bottle_code"]):
            return queryset
        if code.upper().startswith("KIT-"):
            # A packed kit's bottle belongs to the one sample it was assigned to.
            return queryset.filter(kit_bottles__kit_bottle__code=code.upper())
        _, submission_id, sample_id, number = code.split("-")
        # Planned bottle numbers run across all container groups on the sample.
        return (
            queryset.filter(submission_id=submission_id, pk=sample_id)
            .alias(bottle_count=Sum("containers__quantity", output_field=BigIntegerField()))
            .filter(bottle_count__gte=int(number))
        )

    response = grid_response(
        request,
        queryset=_planned_samples(request.user).select_related("submission__project"),
        columns=_PLANNED_SAMPLE_SORTS,
        default_sort="planned",
        form_class=FieldPlannedSampleFilter,
        refine=match_bottle,
        search_fields=(
            "client_sample_id",
            "submission__project__name",
            "submission__number",
            "submission__coc_reference",
        ),
        template="commercial/portal/field_planned_samples.html",
        title="Planned samples",
        extra={
            **collection_context(request, device),
            "field_search_login": collection_login_marker(request, device),
        },
    )
    return allow_field_capture(response, bottle_camera=True)


@never_cache
@require_POST
def collection_status(request):
    if not request.user.is_authenticated:
        return JsonResponse({"state": "sign-in-required"}, status=401)
    require_client_user(request.user)
    device = _current_device(request)
    if error := scope_error(device, request.headers.get(SCOPE_HEADER, "")):
        return JsonResponse({"state": error}, status=403)
    try:
        if request.content_type != "application/json":
            raise ValueError
        entries, clock_check, shipment_ids = field_collection_recovery.parse_status_request(
            request.body
        )
    except ValueError, RecursionError:
        return JsonResponse({"state": "invalid-request"}, status=400)
    statuses = field_collection_recovery.collection_statuses(request.user, device, entries)
    access = collection_access(request, device)
    if shipment_ids:
        drafts = Submission.objects.filter(
            pk__in=shipment_ids,
            client_id=device.client_id,
            client__users=request.user,
            client__users__is_active=True,
            status=Submission.Status.DRAFT,
        ).values_list("pk", "revision")
        access["shipment_revisions"] = {str(pk): str(revision) for pk, revision in drafts}
    if clock_check and statuses[0]["state"] == "open":
        entry = entries[0]
        access["clock_token"] = field_collection_clock.issue_token(
            scope=access["scope"],
            submission_id=entry["submission_id"],
            sample_id=entry["sample_id"],
            delivery_id=entry["delivery_id"],
            server_now=access["server_now"],
        )
    return JsonResponse({**access, "entries": statuses})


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


@transaction.atomic
def _read_collection_plan(actor, submission_id, sample_id):
    # Draft edits take this same parent lock so the saved sample, tests, bottles
    # and shipment declarations all belong to one revision.
    submission = get_object_or_404(
        _locked_client_shipments(actor),
        pk=submission_id,
    )
    sample = submission.samples.filter(pk=sample_id).first()
    if sample is None:
        return submission, None, None
    bottle = sample_bottle_facts(sample)
    plan = {
        "planned_collection_on": sample.planned_collection_on.isoformat()
        if sample.planned_collection_on
        else None,
        "tests": sorted(
            test_label(test) for test in sample.tests.select_related("method", "analyte")
        ),
        "containers": [
            {
                "description": container_display(container.description, bottle),
                "quantity": container.quantity,
                "preservation": container.preservation,
                "bottle_codes": [code for _, code in bottles],
            }
            for container, bottles in planned_bottle_groups(sample)
        ],
        "notes": sample.field_notes,
        "shipment": {
            "carrier": submission.carrier,
            "cooler_count": submission.cooler_count,
            "declared_seal_numbers": submission.declared_seal_numbers,
            "special_instructions": submission.special_instructions,
        },
    }
    return submission, sample, plan


def _delivery_clock(post, received_at):
    sent = post.getlist("device_sent_at")
    offsets = post.getlist("device_utc_offset_minutes")
    if len(sent) != 1 or len(offsets) != 1 or not _OFFSET_MINUTES.fullmatch(offsets[0]):
        return None
    offset = int(offsets[0])
    try:
        sent_at = field_collection_clock.parse_browser_time(sent[0], offset)
    except ValueError:
        return None
    received_at = received_at.astimezone(UTC)
    received_at = received_at.replace(microsecond=received_at.microsecond // 1000 * 1000)
    return {
        "device_sent_at": sent[0],
        "device_utc_offset_minutes": offset,
        "server_received_at": received_at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "difference_ms": (sent_at - received_at) // _MILLISECOND,
    }


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def collect_sample(request, submission_id, sample_id):
    received_at = now() if request.method == "POST" else None
    scope_header = request.headers.get(SCOPE_HEADER)
    saved_send = (
        received_at is not None
        and scope_header is not None
        and request.headers.get("X-Field-Collection-Send") == "1"
    )
    if not request.user.is_authenticated:
        if scope_header is not None:
            return HttpResponse(status=401, headers={STATE_HEADER: "sign-in-required"})
        return redirect_to_login(request.get_full_path())
    require_client_user(request.user)
    device = _current_device(request)
    scope_field = request.POST.get("field_scope") if request.method == "POST" else None
    supplied_scopes = [value for value in (scope_header, scope_field) if value is not None]
    if supplied_scopes:
        for value in supplied_scopes:
            if error := scope_error(device, value):
                if scope_header is not None:
                    return HttpResponseForbidden(headers={STATE_HEADER: error})
                if error in {"registration-revoked", "registration-required"}:
                    return _registration_required(request)
                raise PermissionDenied("Open a new collection form for this browser registration.")
        if request.method == "POST" and not request.POST.get("delivery_id", "").strip():
            return HttpResponseBadRequest("A valid delivery identifier is required.")
    elif device is None or device.revoked_at is not None:
        return _registration_required(request)
    submission, sample, plan = _read_collection_plan(request.user, submission_id, sample_id)
    previous_event = _previous_collection(request, device) if request.method == "POST" else None
    same_target = (
        previous_event is not None
        and previous_event.object_id == str(submission_id)
        and previous_event.after["sample_id"] == sample_id
    )
    # A sampler can confirm a previous delivery after a teammate removed the sample.
    if sample is None and not same_target:
        raise Http404
    if previous_event is None and not field_devices.collection_is_eligible(sample):
        if saved_send:
            return HttpResponse(status=409, headers={STATE_HEADER: "collection-blocked"})
        messages.error(
            request, "This sample is no longer awaiting collection on a draft submission."
        )
        return redirect("field:planned-samples")

    scope = collection_scope(device)
    post = request.POST if request.method == "POST" else None
    collection_clock_check = (
        field_collection_clock.read_check(
            post, scope=scope, submission_id=submission_id, sample_id=sample_id
        )
        if post is not None
        else None
    )
    form = FieldSampleCollectionForm(
        post,
        sample=sample,
        submission=submission,
        original=previous_event.after if same_target else None,
        scope=scope,
        device=device,
        clock_server_now=collection_clock_check["server_now"] if collection_clock_check else None,
    )
    if request.method == "POST" and form.is_valid():
        values = {key: value for key, value in form.cleaned_data.items() if key != "field_scope"}
        try:
            photo = SavedCollectionPhotoForm.read(post, request.FILES)
            if photo and not saved_send:
                raise ValidationError(
                    "Save on this device before sending a collection with a photo."
                )
            outcome = field_devices.deliver_collection(
                actor=request.user,
                photo=photo,
                browser_id=device.browser_id,
                submission_id=submission_id,
                sample_id=sample_id,
                delivery_clock=_delivery_clock(request.POST, received_at),
                collection_clock_check=collection_clock_check,
                **values,
            )
        except PermissionDenied:
            if scope_header is not None:
                error = scope_error(_current_device(request), scope_header)
                return HttpResponseForbidden(
                    headers={STATE_HEADER: error or "registration-required"}
                )
            return _registration_required(request)
        except (Submission.DoesNotExist, SubmissionSample.DoesNotExist) as exc:
            raise Http404 from exc
        except ValidationError as exc:
            apply_errors(form, exc)
        else:
            delivery_id = form.cleaned_data.get("delivery_id")
            if saved_send:
                if outcome == "conflict":
                    return HttpResponse(status=409, headers={STATE_HEADER: "delivery-conflict"})
                return HttpResponse(status=204, headers={RECORDED_HEADER: str(delivery_id)})
            response = redirect("field:planned-samples")
            # Another tab can switch labs before the next page displays these messages.
            origin = f"{request.lab.name} — " if request.multi_lab else ""
            if outcome == "conflict":
                messages.error(
                    request,
                    f"{origin}This delivery was already used with different collection details. "
                    "The laboratory has kept both entries for review.",
                )
            else:
                if delivery_id is not None:
                    response[RECORDED_HEADER] = str(delivery_id)
                confirmation = (
                    "Collection already recorded."
                    if outcome == "replayed"
                    else "Collection recorded."
                )
                messages.success(request, origin + confirmation)
                if outcome == "recorded":
                    for warning in field_readings.late_steps(
                        values.get("field_data"),
                        collection_type=sample.collection_type,
                        collected_at=values["collected_at"],
                    ):
                        messages.warning(request, origin + warning["text"])
            return response
    if saved_send:
        return JsonResponse(
            {"problems": [str(message) for errors in form.errors.values() for message in errors]},
            status=422,
            headers={STATE_HEADER: "collection-invalid"},
        )
    if sample is None:
        messages.error(
            request, "This sample was removed from the shipment. Check the original submission."
        )
        return redirect("field:planned-samples")
    response = render(
        request,
        "commercial/portal/field_collect_sample.html",
        {
            "page_title": "Record collection",
            "field_collection_login": collection_login_marker(request, device),
            "photo_form": SavedCollectionPhotoForm(),
            "sample": sample,
            "form": form,
            "plan": plan,
            "plan_json": json.dumps(plan),
            **collection_context(request, device),
        },
    )
    return allow_field_capture(response, enabled=bool(plan["tests"]))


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
