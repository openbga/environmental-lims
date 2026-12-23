"""Staff pages: price lists, quotes and submission review. Every view authorizes by role first;
services enforce it again."""

from datetime import UTC, datetime, timedelta
from datetime import timezone as fixed_timezone
from zoneinfo import ZoneInfo

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.roles import has_role
from catalog.models import TestDefinition
from core.lab_access import confirm_link_lab
from core.project_scope import apply_manager
from core.security_headers import BOTTLE_CAMERA_POLICY
from receipt.models import Project, Sample

from . import (
    collection_photos,
    direct_handover,
    field_collection_clock,
    field_dispatch,
    field_readings,
    pickups,
    pricing,
    quotes,
    sampler_transfers,
    submissions,
)
from .field_devices import COLLECTION_DELIVERY_CONFLICT
from .field_new_collections import NEW_COLLECTION_CONFLICT
from .forms import (
    ExpectedContainerFormSet,
    ExpectedSampleReceiptForm,
    PriceListFilter,
    PriceListForm,
    QuoteCreateForm,
    QuoteDraftForm,
    QuoteFilter,
    QuoteLineFormSet,
    ReasonForm,
    ReturnForm,
    ReviewActionForm,
    SubmissionFilter,
    VersionActionForm,
    apply_errors,
    line_initial,
)
from .labels import planned_labels
from .lists import grid_response
from .models import (
    CollectionPhoto,
    PriceList,
    Quote,
    Submission,
    SubmissionSample,
    SubmissionSnapshot,
)
from .permissions import INTAKE_ROLES, PRICING_ROLES, QUOTE_ROLES, staff_role_required
from .pricing import test_label
from .selectors import (
    expected_shipments,
    history,
    load_dispatch_photo_metadata,
    price_lists_with_counts,
    quotes_with_latest,
    submissions_with_counts,
)

PRICE_LIST_COLUMNS = {
    "name": "name",
    "items": "item_count",
    "status": "is_active",
    "created_at": "created_at",
}
QUOTE_COLUMNS = {
    "number": "pk",
    "client": "client__name",
    "project": "project__name",
    "title": "title",
    "status": "status",
    "total": "latest_total",
    "valid_until": "latest_valid_until",
    "issued_at": "latest_issued_at",
    "created_at": "created_at",
}
SUBMISSION_COLUMNS = {
    "number": "pk",
    "client": "client__name",
    "project": "project__name",
    "coc_reference": "coc_reference",
    "status": "status",
    "samples": "sample_count",
    "pending": "pending_count",
    "expected_arrival": "expected_arrival",
    "submitted_at": "submitted_at",
}


def _problem(request, exc):
    messages.error(request, " ".join(exc.messages))


# ------------------------------------------------------------------ price lists


@staff_role_required(*PRICING_ROLES)
def price_list_list(request):
    def refine(qs, cleaned):
        if cleaned.get("active") in {"yes", "no"}:
            qs = qs.filter(is_active=cleaned["active"] == "yes")
        return qs

    return grid_response(
        request,
        queryset=price_lists_with_counts(),
        columns=PRICE_LIST_COLUMNS,
        default_sort="name",
        form_class=PriceListFilter,
        search_fields=("name", "description"),
        refine=refine,
        template="commercial/price_list_list.html",
        title="Price lists",
    )


@staff_role_required(*PRICING_ROLES)
def price_list_edit(request, pk=None):
    price_list = get_object_or_404(PriceList, pk=pk) if pk else None
    form = PriceListForm(request.POST or None, price_list=price_list)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            saved = pricing.save_price_list(
                actor=request.user,
                price_list_id=price_list.pk if price_list else None,
                expected_revision=data.get("expected_revision"),
                name=data["name"],
                description=data["description"],
                is_active=data["is_active"],
                prices=form.prices(),
                reason=data.get("reason", ""),
            )
        except ValidationError as exc:
            apply_errors(form, exc)
        else:
            messages.success(request, f"Saved price list {saved.name}.")
            return redirect("commercial:price-list-edit", pk=saved.pk)
    return render(
        request,
        "commercial/price_list_form.html",
        {
            "page_title": f"Edit {price_list.name}" if price_list else "New price list",
            "form": form,
            "price_list": price_list,
            "history": history(price_list)[:20] if price_list else [],
        },
    )


# ------------------------------------------------------------------ quotes


def _quote_for_staff(pk):
    return get_object_or_404(quotes_with_latest(), pk=pk)


@staff_role_required(*PRICING_ROLES)
def quote_list(request):
    def refine(qs, cleaned):
        qs = apply_manager(qs, cleaned.get("manager"), request.user)
        status = cleaned.get("status")
        if status == "expired":
            return qs.filter(is_expired=True)
        if status:
            return (
                qs.filter(status=status, is_expired=False)
                if status == "issued"
                else qs.filter(status=status)
            )
        return qs

    return grid_response(
        request,
        queryset=quotes_with_latest(),
        columns=QUOTE_COLUMNS,
        default_sort="-number",
        form_class=QuoteFilter,
        search_fields=("number", "title", "client__name", "project__name", "client_reference"),
        filter_fields={"client": "client"},
        refine=refine,
        template="commercial/quote_list.html",
        title="Quotes",
        extra={"can_edit": has_role(request.user, *QUOTE_ROLES)},
    )


@staff_role_required(*QUOTE_ROLES)
def quote_create(request):
    form = QuoteCreateForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            quote = quotes.create_quote(actor=request.user, **form.cleaned_data)
        except ValidationError as exc:
            apply_errors(form, exc)
        else:
            return redirect("commercial:quote-edit", pk=quote.pk)
    return render(
        request, "commercial/quote_create.html", {"page_title": "New quote", "form": form}
    )


def _version_for(quote, request):
    versions = list(quote.versions.select_related("issued_by", "price_list", "created_by"))
    wanted = request.GET.get("v", "")
    chosen = next((v for v in versions if str(v.number) == wanted), versions[-1])
    return versions, chosen


@staff_role_required(*PRICING_ROLES)
def quote_detail(request, pk):
    quote = _quote_for_staff(pk)
    versions, version = _version_for(quote, request)
    is_latest = version.number == versions[-1].number
    can_edit = has_role(request.user, *QUOTE_ROLES)
    return render(
        request,
        "commercial/quote_detail.html",
        {
            "page_title": quote.number,
            "quote": quote,
            "versions": versions,
            "version": version,
            "lines": version.lines.select_related("test"),
            "is_latest": is_latest,
            "can_edit": can_edit,
            "is_draft": quote.status in quotes.EDITABLE and not versions[-1].is_issued,
            "history": history(quote),
            "action_form": VersionActionForm(
                initial={"expected_revision": quote.revision, "version_number": version.number}
            ),
            "withdraw_form": ReasonForm(initial={"expected_revision": quote.revision}),
            "audience": "staff",
        },
    )


@staff_role_required(*QUOTE_ROLES)
def quote_edit(request, pk):
    quote = get_object_or_404(Quote.objects.select_related("client"), pk=pk)
    version = quotes.latest_version(quote)
    if quote.status not in quotes.EDITABLE or version.is_issued:
        messages.error(request, "Only a draft version can be edited. Revise the quote first.")
        return redirect("commercial:quote-detail", pk=pk)
    form = QuoteDraftForm(request.POST or None, quote=quote, version=version)
    formset = QuoteLineFormSet(
        request.POST or None,
        initial=None if request.POST else line_initial(version),
        prefix="lines",
    )
    if request.method == "POST":
        valid = form.is_valid() & formset.is_valid()
        if valid:
            data = form.cleaned_data
            try:
                quotes.save_draft(
                    actor=request.user,
                    quote_id=quote.pk,
                    expected_revision=data["expected_revision"],
                    title=data["title"],
                    project=data["project"],
                    price_list=data["price_list"],
                    valid_until=data["valid_until"],
                    turnaround_days=data["turnaround_days"],
                    scope_notes=data["scope_notes"],
                    terms=data["terms"],
                    lines=formset.lines(),
                )
            except ValidationError as exc:
                apply_errors(form, exc)
            else:
                messages.success(request, "Draft saved.")
                return redirect("commercial:quote-detail", pk=pk)
    return render(
        request,
        "commercial/quote_form.html",
        {
            "page_title": f"Edit {quote.number}",
            "quote": quote,
            "version": version,
            "form": form,
            "formset": formset,
        },
    )


def _quote_action(request, pk, service, form_class, **fixed):
    form = form_class(request.POST)
    quote = get_object_or_404(Quote, pk=pk)
    if form.is_valid():
        try:
            service(actor=request.user, quote_id=quote.pk, **form.cleaned_data, **fixed)
        except ValidationError as exc:
            _problem(request, exc)
        else:
            return True
    else:
        messages.error(request, "That request was incomplete. Reload the quote and try again.")
        for field, errors in form.errors.items():
            messages.error(request, f"{field}: {' '.join(errors)}")
    return False


@require_POST
@staff_role_required(*QUOTE_ROLES)
def quote_issue(request, pk):
    if _quote_action(request, pk, quotes.issue_quote, VersionActionForm):
        messages.success(request, "Quote issued. The client can now see this version.")
    return redirect("commercial:quote-detail", pk=pk)


@require_POST
@staff_role_required(*QUOTE_ROLES)
def quote_revise(request, pk):
    form = VersionActionForm(request.POST)
    quote = get_object_or_404(Quote, pk=pk)
    if form.is_valid():
        try:
            quotes.revise_quote(
                actor=request.user,
                quote_id=quote.pk,
                expected_revision=form.cleaned_data["expected_revision"],
            )
        except ValidationError as exc:
            _problem(request, exc)
        else:
            messages.success(request, "A new draft version was started.")
            return redirect("commercial:quote-edit", pk=pk)
    return redirect("commercial:quote-detail", pk=pk)


@require_POST
@staff_role_required(*QUOTE_ROLES)
def quote_withdraw(request, pk):
    if _quote_action(request, pk, quotes.withdraw_quote, ReasonForm):
        messages.success(request, "Quote withdrawn.")
    return redirect("commercial:quote-detail", pk=pk)


# ------------------------------------------------------------------ submissions


@staff_role_required(*INTAKE_ROLES)
def submission_list(request):
    def refine(qs, cleaned):
        qs = apply_manager(qs, cleaned.get("manager"), request.user)
        if cleaned.get("status"):
            qs = qs.filter(status=cleaned["status"])
        if cleaned.get("inactive") == "yes":
            qs = submissions.on_inactive_account(qs)
        qs = pickups.filter_links(qs, cleaned.get("pickup_link"))
        return expected_shipments(qs, cleaned.get("arrival", ""), timezone.localdate())

    return grid_response(
        request,
        queryset=submissions_with_counts(
            Submission.objects.exclude(status=Submission.Status.DRAFT)
        ),
        columns=SUBMISSION_COLUMNS,
        default_sort="-submitted_at",
        form_class=SubmissionFilter,
        search_fields=(
            "number",
            "coc_reference",
            "client__name",
            "project__name",
            "samples__client_sample_id",
        ),
        filter_fields={"client": "client"},
        refine=refine,
        template="commercial/submission_list.html",
        title="Client submissions",
    )


def _staff_submission(pk):
    return get_object_or_404(
        Submission.objects.select_related(
            "client", "project", "quote", "order", "created_by", "kit_link"
        ),
        pk=pk,
    )


_NEW_COLLECTION_ROWS = [
    ("submission_number", "Submission"),
    ("project", "Project"),
    ("client_sample_id", "Client sample ID"),
    ("sample_type", "Field designation"),
    ("matrix", "Matrix"),
    ("source_type", "Sample source"),
    ("collection_type", "Collection type"),
    ("time_zone", "Collection time zone"),
    ("collection_started_at", "Collection started at (UTC)"),
    ("collected_at", "Collected at (UTC)"),
    ("collector_name", "Collector"),
    ("collection_location", "Collection location"),
    ("tests", "Intended tests"),
    ("containers", "Containers"),
    ("field_labels", "Field label codes in bottle order"),
]


_UTC_KEYS = {"collection_started_at", "collected_at", "captured_at"}


def _utc_text(value):
    """A recorded instant as `2025-01-15 14:45 UTC`; text that is not an instant stays as is."""
    if not isinstance(value, str):
        return value
    try:
        instant = datetime.fromisoformat(value)
    except ValueError:
        return value
    if timezone.is_naive(instant):
        return value
    wall = instant.astimezone(UTC).replace(tzinfo=None)
    if wall.microsecond:
        timespec = "microseconds" if wall.microsecond % 1000 else "milliseconds"
    else:
        timespec = "seconds" if wall.second else "minutes"
    return f"{wall.isoformat(' ', timespec=timespec)} UTC"


def _delivery_photo_rows(original, attempted):
    """Compare only what travelled with the delivery, excluding later attachments."""
    previous = original.get("delivery_photo") or {}
    current = attempted.get("delivery_photo") or {}
    if previous.get("kind") != current.get("kind"):
        labels = dict(CollectionPhoto.Kind.choices)
        yield "Photo subject", labels.get(previous.get("kind")), labels.get(current.get("kind"))
    if previous.get("sha256") != current.get("sha256"):
        yield "Photo SHA-256", previous.get("sha256"), current.get("sha256")


def _new_collection_comparisons(events):
    """A refused resend of a new field collection beside the version first recorded."""
    conflicts = [event for event in events if event.action == NEW_COLLECTION_CONFLICT]
    if not conflicts:
        return
    test_ids = {
        test_id
        for event in conflicts
        for side in (event.before, event.after)
        for test_id in side.get("tests") or []
    }
    tests = {
        test.pk: test_label(test)
        for test in TestDefinition.objects.select_related("method", "analyte").filter(
            pk__in=test_ids
        )
    }
    project_ids = {
        side.get("project_id") for event in conflicts for side in (event.before, event.after)
    }
    projects = dict(Project.objects.filter(pk__in=project_ids - {None}).values_list("pk", "name"))
    choices = {
        "sample_type": dict(Sample.SampleType.choices),
        "matrix": dict(Sample.Matrix.choices),
        "source_type": dict(Sample.Source.choices),
        "collection_type": {"grab": "Grab", "composite": "Composite"},
    }

    def shown(side, key):
        if not side:
            return None
        if key == "project":
            return projects.get(side.get("project_id"), side.get("project_id"))
        value = side.get(key)
        if key == "tests" and value is not None:
            return "; ".join(sorted(tests.get(pk, str(pk)) for pk in value))
        if key == "field_labels" and value:
            return ", ".join(value)
        if key == "containers" and value is not None:
            return "; ".join(
                f"{row['quantity']} × {row['description']} · "
                f"{row['preservation'] or 'Preservative not stated'}"
                for row in value
            )
        if key in choices and value:
            return choices[key].get(value, value)
        if key in _UTC_KEYS:
            return _utc_text(value) or None
        return value or None

    for event in conflicts:
        original = event.before if "client_sample_id" in event.before else {}
        # Without an original new-collection version, the identifier was first used for a
        # planned collection: there is nothing of the same kind to compare.
        event.original_visible = bool(original)
        if not original:
            event.original_note = (
                "This identifier was first used for a planned collection on this submission, "
                "not for a version sent as a new collection, so there is no original to compare."
            )
        context = {"submission_number", "client_sample_id"}
        event.delivery_rows = [
            (
                label,
                shown(original, key) if key != "submission_number" else event.before.get(key),
                shown(event.after, key) if key != "submission_number" else event.after.get(key),
            )
            for key, label in _NEW_COLLECTION_ROWS
            if key in context or shown(original, key) != shown(event.after, key)
        ]
        event.delivery_rows.extend(_delivery_photo_rows(original, event.after))


def _field_delivery_comparisons(events, submission):
    _new_collection_comparisons(events)
    conflicts = [event for event in events if event.action == COLLECTION_DELIVERY_CONFLICT]
    # A device can reuse an identifier across shipments. A conflict on a sent shipment
    # must not publish collection details belonging to another, still-private draft.
    original_ids = {int(event.before["submission_id"]) for event in conflicts}
    visible = {submission.pk}
    visible.update(
        Submission.objects.filter(pk__in=original_ids - visible, client_id=submission.client_id)
        .exclude(status=Submission.Status.DRAFT)
        .values_list("pk", flat=True)
    )
    fields = [
        ("submission_number", "Submission"),
        ("client_sample_id", "Client sample ID"),
        ("revision", "Draft revision when opened"),
        ("time_zone", "Collection time zone"),
        ("collection_started_at", "Collection started at (UTC)"),
        ("collected_at", "Collected at (UTC)"),
        ("collector_name", "Collector"),
        ("collection_location", "Collection location"),
    ]

    def shown(side, key):
        value = side.get(key)
        return _utc_text(value) if key in _UTC_KEYS else value

    for event in conflicts:
        event.original_visible = int(event.before["submission_id"]) in visible
        original = event.before if event.original_visible else {}
        context = {"client_sample_id"}
        if event.after.get("time_zone") or original.get("time_zone"):
            context.update(("time_zone", "collected_at"))
            if event.after.get("collection_started_at") or original.get("collection_started_at"):
                context.add("collection_started_at")
        event.delivery_rows = [
            (label, *(shown(side, key) for side in (original, event.after)))
            for key, label in fields
            if key in context
            or (key != "time_zone" and not event.original_visible)
            or original.get(key) != event.after.get(key)
        ]
        event.delivery_rows.extend(_delivery_photo_rows(original, event.after))
        original_position = original.get("device_position") or {}
        attempted_position = event.after.get("device_position") or {}
        event.delivery_rows.extend(
            (label, shown(original_position, key), shown(attempted_position, key))
            for key, label in (
                ("latitude", "Device latitude (°)"),
                ("longitude", "Device longitude (°)"),
                ("accuracy_m", "Device position reported accuracy (m)"),
                ("captured_at", "Position captured at (device clock, UTC)"),
            )
            if original_position.get(key) != attempted_position.get(key)
        )
        original_data = field_readings.summary(original.get("field_data"))
        attempted_data = field_readings.summary(event.after.get("field_data"))
        if original_data != attempted_data:
            event.delivery_rows.append(
                (
                    "Field readings and preservation",
                    original_data or None,
                    attempted_data or None,
                )
            )


def _event_field_data(after):
    """Show the sampler's field data of a collection event, in the zone the sampler chose."""
    from .field_devices import collection_time_zones, historical_zone_key

    data = after.get("field_data")
    if not isinstance(data, dict):
        return None
    zone_key = historical_zone_key(after.get("time_zone"))
    zone = ZoneInfo(zone_key) if zone_key in collection_time_zones() else None
    return field_readings.declaration(data, lambda value: submissions.declared_time(value, zone))


def _field_delivery_clock(clock):
    if not isinstance(clock, dict):
        return None
    offset_minutes = clock.get("device_utc_offset_minutes")
    difference_ms = clock.get("difference_ms")
    if type(offset_minutes) is not int or type(difference_ms) is not int:
        return None
    try:
        dispatch = datetime.fromisoformat(clock["device_sent_at"])
        receipt = datetime.fromisoformat(clock["server_received_at"])
        if timezone.is_naive(dispatch) or timezone.is_naive(receipt):
            return None
        dispatch = dispatch.astimezone(fixed_timezone(timedelta(minutes=offset_minutes)))
        receipt = receipt.astimezone(UTC)
    except KeyError, TypeError, ValueError, OverflowError:
        return None

    if difference_ms == 0:
        difference = "0 ms (same timestamp)"
    else:
        direction = "earlier" if difference_ms < 0 else "later"
        difference = f"{abs(difference_ms):,} ms {direction} than server receipt"

    dispatch_wall_time = dispatch.replace(tzinfo=None).isoformat(" ", timespec="milliseconds")
    receipt_wall_time = receipt.replace(tzinfo=None).isoformat(" ", timespec="milliseconds")
    return {
        "dispatch_iso": dispatch.isoformat(timespec="milliseconds"),
        "dispatch_display": f"{dispatch_wall_time} {dispatch.tzname()}",
        "receipt_iso": receipt.isoformat(timespec="milliseconds"),
        "receipt_display": f"{receipt_wall_time} UTC",
        "difference": difference,
    }


def _field_collection_clock_check(clock):
    if not isinstance(clock, dict):
        return None
    checked_at = field_collection_clock.checked_at(clock.get("server_now"))
    low, high, elapsed = (clock.get(key) for key in ("low_ms", "high_ms", "elapsed_ms"))
    if checked_at is None or any(type(value) is not int for value in (low, high, elapsed)):
        return None
    if low > 0:
        difference = f"{low:,} to {high:,} ms ahead of the laboratory server"
    elif high < 0:
        difference = f"{-high:,} to {-low:,} ms behind the laboratory server"
    else:
        difference = f"Up to {-low:,} ms behind or {high:,} ms ahead of the laboratory server"
    checked_wall_time = checked_at.replace(tzinfo=None).isoformat(" ", timespec="milliseconds")
    return {
        "checked_iso": checked_at.isoformat(timespec="milliseconds"),
        "checked_display": f"{checked_wall_time} UTC",
        "difference": difference,
        "round_trip": f"About {elapsed:,} ms" if elapsed else "Below the timer’s resolution",
    }


def _receipt_clock_confirmation(confirmation):
    if not isinstance(confirmation, dict):
        return None
    clock = _field_collection_clock_check(confirmation.get("clock_check"))
    threshold = confirmation.get("threshold_minutes")
    if clock is None or type(threshold) is not int:
        return None
    return {**clock, "threshold_minutes": threshold}


@staff_role_required(*INTAKE_ROLES)
def submission_detail(request, pk):
    if confirmation := confirm_link_lab(request):
        return confirmation
    submission = _staff_submission(pk)
    if submission.status == Submission.Status.DRAFT:
        raise Http404("This submission has not been sent to the laboratory.")
    snaps = list(submission.snapshots.select_related("submitted_by", "decided_by"))
    wanted = request.GET.get("s", "")
    snap = next((s for s in snaps if str(s.number) == wanted), snaps[-1])
    is_latest = snap.number == snaps[-1].number
    awaiting = submission.status == Submission.Status.SUBMITTED and is_latest
    expected = list(submission.samples.select_related("sample"))
    camera_samples = set()
    if submission.status == Submission.Status.ACCEPTED:
        accepted = next(
            (s for s in reversed(snaps) if s.outcome == SubmissionSnapshot.Outcome.ACCEPTED), None
        )
        if accepted:
            camera_samples = {
                sample.get("id")
                for sample in accepted.data.get("samples", [])
                if any(group.get("bottle_codes") for group in sample.get("containers", []))
            }
    events = list(history(submission))
    _field_delivery_comparisons(events, submission)
    for event in events:
        event.pickup_title = pickups.TITLES.get(event.action, "")
    collection_photos.load_photo_metadata(
        [event for event in events if event.action == collection_photos.COLLECTION_ACTION]
    )
    for event in events:
        if event.action in sampler_transfers.TITLES:
            event.transfer_title = sampler_transfers.TITLES[event.action]
            event.detail = (
                f"{event.after['sender_name']} → {event.after['receiver_name']} · "
                f"{event.after['field_device_name']} · {', '.join(event.after['bottle_codes'])}"
            )
        elif event.action == "submission.sample_collected":
            event.device_position = event.after.get("device_position")
            event.field_data = _event_field_data(event.after)
            event.delivery_clock = _field_delivery_clock(event.after.get("delivery_clock"))
            event.collection_clock_check = _field_collection_clock_check(
                event.after.get("collection_clock_check")
            )
            if zone := event.after.get("time_zone"):
                event.detail = f"{event.after['client_sample_id']} · Collection time zone · {zone}"
        elif event.action == collection_photos.PHOTO_ADDED_ACTION:
            kind = CollectionPhoto.Kind(event.after["kind"]).label
            event.detail = f"{event.after['client_sample_id']} · {kind}"
        elif event.action == "submission.kit_started":
            event.detail = f"Started from kit {event.after['kit']}"
        elif event.action == "submission.submitted" and event.after.get("field_device_name"):
            event.detail = (
                f"Version {event.after['snapshot']} submitted from field device "
                f"{event.after['field_device_name']}"
            )
        elif event.action == "submission.sample_received" and "snapshot" in event.after:
            number = event.after["snapshot"]
            event.detail = f"{event.after['lab_id']} · Received against submitted version {number}"
            event.changes = [
                (change["label"], change["declared"], change["received"])
                for change in event.after.get("declaration_changes", [])
            ]
            event.collection_time_confirmation = _receipt_clock_confirmation(
                event.after.get("collection_time_confirmation")
            )
            event.planned_bottle_links = event.after.get("planned_bottle_links")
    transfers = []
    dispatches = []
    direct_handovers = []
    if snap.outcome == SubmissionSnapshot.Outcome.ACCEPTED:
        transfers = sampler_transfers.transfers(submission, snap.pk, events=events)
        dispatches = [
            event
            for event in reversed(events)
            if event.action == field_dispatch.DISPATCH_ACTION
            and event.after["snapshot"] == snap.number
        ]
        direct_handovers = [
            event
            for event in direct_handover.handover_history(submission, events=events)
            if event.after["snapshot_id"] == str(snap.pk)
        ]
        load_dispatch_photo_metadata([*dispatches, *direct_handovers])
    pickup = pickups.details(submission, events=events, staff=True) if is_latest else None
    return render(
        request,
        "commercial/submission_detail.html",
        {
            "page_title": submission.number,
            "submission": submission,
            "kit_link": getattr(submission, "kit_link", None),
            "snapshots": snaps,
            "snap": snap,
            "data": snap.data,
            "is_latest": is_latest,
            "awaiting": awaiting,
            "expected": expected,
            "camera_samples": camera_samples,
            "transfers": transfers,
            "pickup": pickup,
            "pickup_available": is_latest
            and (pickups.editable(submission) or pickups.pending(pickup)),
            "dispatches": dispatches,
            "direct_handovers": direct_handovers,
            "history": events,
            "reason_form": ReasonForm(initial={"expected_revision": submission.revision}),
            "none_received": not any(e.sample_id for e in expected),
            "accept_form": ReviewActionForm(initial={"snapshot_number": snap.number}),
            "return_form": ReturnForm(initial={"snapshot_number": snap.number}),
        },
    )


def _review(request, pk, service, form_class, success):
    form = form_class(request.POST)
    submission = _staff_submission(pk)
    if form.is_valid():
        try:
            service(actor=request.user, submission_id=submission.pk, **form.cleaned_data)
        except ValidationError as exc:
            _problem(request, exc)
        else:
            messages.success(request, success)
    else:
        for errors in form.errors.values():
            messages.error(request, " ".join(errors))
    return redirect("commercial:submission-detail", pk=pk)


@require_POST
@staff_role_required(*INTAKE_ROLES)
def submission_accept(request, pk):
    return _review(
        request,
        pk,
        submissions.accept_submission,
        ReviewActionForm,
        "Accepted into intake. Receive each sample as it arrives; none is received yet.",
    )


@require_POST
@staff_role_required(*INTAKE_ROLES)
def submission_return(request, pk):
    return _review(
        request,
        pk,
        submissions.return_submission,
        ReturnForm,
        "Returned to the client for changes.",
    )


@require_POST
@staff_role_required(*INTAKE_ROLES)
def submission_cancel(request, pk):
    return _review(
        request,
        pk,
        submissions.cancel_expected_submission,
        ReasonForm,
        "Cancelled. The client's submission and the reason stay on record.",
    )


@require_POST
@staff_role_required(*INTAKE_ROLES)
def submission_reinstate(request, pk):
    return _review(
        request,
        pk,
        submissions.reinstate_cancelled_submission,
        ReasonForm,
        "Reinstated. Samples can be received again.",
    )


@staff_role_required(*INTAKE_ROLES)
def submission_receive(request, pk, sample_pk):
    submission = _staff_submission(pk)
    expected = get_object_or_404(
        SubmissionSample.objects.prefetch_related("containers", "tests__method", "tests__analyte"),
        pk=sample_pk,
        submission=submission,
    )
    if submission.status != Submission.Status.ACCEPTED or submission.order_id is None:
        messages.error(request, "Accept this submission into intake before receiving samples.")
        return redirect("commercial:submission-detail", pk=pk)
    if expected.sample_id:
        messages.info(request, "This expected sample was already received.")
        return redirect("receipt:sample-detail", pk=expected.sample_id)
    order = submission.order
    initial, container_rows = submissions.prefill_receipt(expected)
    declaration = submissions.receipt_declaration_context(
        actor=request.user, submission=submission, expected=expected
    )
    handover = field_dispatch.receipt_handover(submission, declaration)
    direct = direct_handover.for_sample(submission, declaration["snapshot_id"], expected.pk)
    independently_received = direct and direct_handover.has_independent_receipt(submission, direct)
    pickup = pickups.details(submission, staff=True)
    if direct and not independently_received:
        initial["relinquished_by"] = direct.after["sampler_name"]
    elif handover and handover["carrier"]:
        initial["relinquished_by"] = handover["carrier"]
    elif not direct and not handover and pickup and pickup["courier"]:
        initial["relinquished_by"] = pickup["courier"]
    confirmation = declaration["collection_time_confirmation"]
    post = request.POST if request.method == "POST" else None
    form = ExpectedSampleReceiptForm(
        post,
        request.FILES if post is not None else None,
        initial={**initial, "expected_revision": order.revision},
        clock_confirmation_required=confirmation is not None,
        direct_handover=None if independently_received else direct,
    )
    codes = declaration["planned_bottle_codes"]
    containers = ExpectedContainerFormSet(
        post,
        initial=container_rows if post is None else None,
        prefix="containers",
        planned_bottle_codes=codes,
    )
    if request.method == "POST":
        if form.is_valid() & containers.is_valid():
            rows = [
                {k: v for k, v in data.items() if k != "DELETE"}
                for data in containers.cleaned_data
                if data and not data.get("DELETE")
            ]
            try:
                sample = submissions.receive_expected_sample(
                    actor=request.user,
                    submission_sample_id=expected.pk,
                    containers=rows,
                    **form.cleaned_data,
                )
            except ValidationError as exc:
                apply_errors(form, exc)
            else:
                messages.success(request, f"Received {sample.lab_id}.")
                return redirect("commercial:submission-detail", pk=pk)
    if direct:
        load_dispatch_photo_metadata([direct])
    field_collection = collection_photos.accepted_collection(
        submission, declaration["snapshot_id"], expected.pk
    )
    transfers = (
        sampler_transfers.transfers(submission, declaration["snapshot_id"], codes=codes)
        if codes
        else []
    )
    response = render(
        request,
        "commercial/receive_sample.html",
        {
            "page_title": "Receive sample",
            "order": order,
            "form": form,
            "container_formset": containers,
            "submission": submission,
            "expected": expected,
            "pickup": pickup,
            "receipt_handover": handover,
            "transfers": transfers,
            "last_receivers": sampler_transfers.last_receivers(transfers, codes),
            "direct_handover": direct,
            "independently_received": independently_received,
            "declared_seal_numbers": declaration["declared_seal_numbers"],
            "field_data": declaration["field_data"],
            "field_collection": field_collection,
            "bottle_plan": declaration if codes else None,
            "collection_time_confirmation": _receipt_clock_confirmation(confirmation),
            "now": timezone.now(),
            "cancel_url": reverse("commercial:submission-detail", args=[submission.pk]),
        },
    )
    if codes:
        response["Permissions-Policy"] = BOTTLE_CAMERA_POLICY
    return response


@staff_role_required(*INTAKE_ROLES)
def submission_labels(request, pk):
    """Copies of declared bottle labels. Printing does not receive a sample or record custody."""
    from receipt.labels import render_label_pdf

    submission = _staff_submission(pk)
    if submission.status == Submission.Status.DRAFT:
        raise Http404("This submission has not been sent to the laboratory.")
    try:
        pdf = render_label_pdf(planned_labels(submission))
    except ValidationError as exc:
        return HttpResponseBadRequest(" ".join(exc.messages))
    response = HttpResponse(pdf, content_type="application/pdf")
    response["Content-Disposition"] = f'inline; filename="{submission.number}-planned-labels.pdf"'
    return response
