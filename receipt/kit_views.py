"""Pages for kit templates and packed kits. Staff read; the roles in receipt.kits act."""

from functools import partial

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import Case, CharField, Count, Exists, OuterRef, Value, When
from django.db.models.functions import Cast, Concat, LPad
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from accounts.roles import has_role, require_role, require_staff
from core import lab_ops
from core.lab_access import confirm_link_lab
from core.models import AuditEvent

from . import kit_orders
from .kit_forms import KitFilter, KitLineFormSet, KitTemplateFilter, KitTemplateForm, PackKitForm
from .kit_labels import kit_labels
from .kit_models import Kit, KitTemplate
from .kits import PACK_ROLES, TEMPLATE_ROLES, pack_kit, save_kit_template
from .labels import render_label_pdf
from .lists import list_response

KIT_COLUMNS = {
    "number": "pk",
    "client": "project__client__name",
    "project": "project__name",
    "template": "template_name",
    "order_reference": "order_reference",
    "bottles": "bottle_count",
    "packed_at": "packed_at",
    "packed_by": "packed_by__first_name",
}
TEMPLATE_COLUMNS = {
    "name": "name",
    "client": "project__client__name",
    "project": "project__name",
    "bottles": "bottle_count",
    "kits": "kit_count",
    "is_active": "is_active",
    "created_at": "created_at",
}


def _errors(form, error):
    if hasattr(error, "message_dict"):
        for name, errors in error.message_dict.items():
            form.add_error(name if name in form.fields else None, errors)
    else:
        form.add_error(None, error)


def _can(user):
    return {
        "can_define": has_role(user, *TEMPLATE_ROLES),
        "can_pack": has_role(user, *PACK_ROLES),
    }


EVENT_TITLES = {
    kit_orders.MATCHED: "Supply order matched",
    kit_orders.LINKED: "Kit linked in Lab Ops",
    "receipt.kit.packed": "Kit packed",
    "receipt.kit.custody_started": "Custody record started",
    "receipt.kit.custody_released": "Custody record deleted, kit free again",
    "receipt.kittemplate.created": "Template created",
    "receipt.kittemplate.updated": "Template changed",
    "receipt.kittemplate.retired": "Template retired",
    "receipt.kittemplate.reactivated": "Template reactivated",
}


def _history(model_label, pk):
    events = list(
        AuditEvent.objects.filter(object_type=model_label, object_id=str(pk))
        .select_related("actor")
        .order_by("occurred_at")
    )
    for event in events:
        event.title = EVENT_TITLES.get(event.action, event.action)
    return events


# ------------------------------------------------------------------------ packed kits


@login_required
def kit_list(request):
    require_staff(request.user)
    links = AuditEvent.objects.filter(
        object_type="receipt.kit", object_id=Cast(OuterRef("pk"), CharField())
    )
    return list_response(
        request,
        queryset=Kit.objects.select_related("project__client", "packed_by").annotate(
            order_link=Case(
                When(Exists(links.filter(action=kit_orders.LINKED)), then=Value("linked")),
                When(Exists(links.filter(action=kit_orders.MATCHED)), then=Value("pending")),
                default=Value("none"),
            ),
            bottle_count=Count("bottles"),
            number_text=Concat(Value("KIT-"), LPad(Cast("pk", CharField()), 6, Value("0"))),
        ),
        columns=KIT_COLUMNS,
        default_sort="-number",
        form_class=KitFilter,
        search_fields=(
            "number_text",
            "order_reference",
            "template_name",
            "project__name",
            "project__number",
            "project__client__name",
        ),
        filter_fields={
            "client": "project__client",
            "project": "project",
            "template": "template",
            "order_link": "order_link",
        },
        date_fields=(("packed", "packed_at"),),
        template="receipt/kit_list.html",
        title="Bottle kits",
        placeholder="Kit number, order number, template, project or client",
        inline=("client", "project"),
        more=("template", "order_link", "packed_from", "packed_to"),
        extra=_can(request.user),
    )


@login_required
def kit_detail(request, pk):
    require_staff(request.user)
    if confirmation := confirm_link_lab(request):
        return confirmation
    kit = get_object_or_404(
        Kit.objects.select_related(
            "project__client",
            "template",
            "packed_by",
            "custody_link__submission",
            "custody_link__started_by",
        ),
        pk=pk,
    )
    events = _history("receipt.kit", kit.pk)
    lines = list(kit.lines.prefetch_related("bottles").order_by("position"))
    return render(
        request,
        "receipt/kit_detail.html",
        {
            "page_title": kit.number,
            "kit": kit,
            "custody_link": getattr(kit, "custody_link", None),
            "lines": lines,
            "bottle_total": sum(line.quantity for line in lines),
            "events": events,
            "order": kit_orders.order_details(events),
            **_can(request.user),
        },
    )


@login_required
def kit_create(request):
    """Pack a kit from a template. `?template=<id>` opens the page for that template."""
    require_role(request.user, *PACK_ROLES)
    initial_id = request.GET.get("template", "")
    form = PackKitForm(
        request.POST or None,
        initial={"template": initial_id} if initial_id.isdigit() else {},
    )
    template = order = kit = None
    if request.method == "POST" and form.is_valid():
        template = form.cleaned_data["template"]
        number = form.cleaned_data["order_reference"]
        action = request.POST.get("order_action", "")
        checked = form.cleaned_data["order_check"]
        try:
            if action == "check":
                order, token = kit_orders.check_order(
                    actor=request.user,
                    template=template,
                    number=number,
                    expected_revision=form.expected_revision(template),
                )
                form = PackKitForm(
                    initial={
                        "template": template,
                        "order_reference": number,
                        "order_check": token,
                    }
                )
            elif action == "confirm":
                kit = kit_orders.pack_matched(
                    actor=request.user,
                    template=template,
                    number=number,
                    token=checked,
                )
            elif action == "manual" or (not action and not checked):
                kit = pack_kit(
                    actor=request.user,
                    template=template,
                    order_reference=number,
                    expected_revision=form.expected_revision(template),
                )
            else:
                raise ValidationError(kit_orders.RECHECK)
        except ValidationError as exc:
            _errors(form, exc)
        if kit:
            messages.success(request, f"Packed {kit.number}.")
            if action == "confirm":
                _send_kit_link(request, kit)
            return redirect("receipt:kit-detail", pk=kit.pk)
    else:
        try:
            template = form.fields["template"].clean(form["template"].value())
        except ValidationError:
            template = None
    preview = None
    if template is not None:
        form.prepare_preview(template)
        preview = list(
            template.lines.select_related("bottle_type")
            .prefetch_related("tests")
            .order_by("position")
        )
    return render(
        request,
        "receipt/kit_form.html",
        {
            "page_title": "Pack a kit",
            "form": form,
            "template": template,
            "preview": preview,
            "order": order,
            "can_check": kit_orders.enabled(),
            "cancel_url": reverse("receipt:kit-list"),
        },
    )


def _send_kit_link(request, kit):
    def report(linked):
        if linked:
            messages.success(request, "Lab Ops confirmed the kit link.")
        else:
            messages.warning(
                request, "Kit link pending. Retry from this kit when Lab Ops is available."
            )

    try:
        lab_ops.send_after_commit(
            partial(kit_orders.send_link, actor=request.user, kit=kit), report
        )
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))


@login_required
@require_POST
def kit_order_link(request, pk):
    require_role(request.user, *PACK_ROLES)
    kit = get_object_or_404(Kit, pk=pk)
    if not AuditEvent.objects.filter(
        object_type="receipt.kit", object_id=str(pk), action=kit_orders.MATCHED
    ).exists():
        messages.error(request, "This kit has no matched supply order.")
    else:
        _send_kit_link(request, kit)
    return redirect("receipt:kit-detail", pk=pk)


@login_required
def kit_labels_pdf(request, pk):
    require_staff(request.user)
    kit = get_object_or_404(Kit, pk=pk)
    try:
        pdf = render_label_pdf(kit_labels(kit))
    except ValidationError as exc:
        return HttpResponseBadRequest("; ".join(exc.messages))
    response = HttpResponse(pdf, content_type="application/pdf")
    response["Content-Disposition"] = f'inline; filename="{kit.number}-labels.pdf"'
    response["Cache-Control"] = "private, no-store"
    return response


# ---------------------------------------------------------------------- kit templates


@login_required
def kit_template_list(request):
    require_staff(request.user)
    return list_response(
        request,
        queryset=KitTemplate.objects.select_related("project__client").annotate(
            bottle_count=Count("lines__bottle_type", distinct=True),
            kit_count=Count("kits", distinct=True),
        ),
        columns=TEMPLATE_COLUMNS,
        default_sort="project",
        form_class=KitTemplateFilter,
        search_fields=(
            "name",
            "notes",
            "project__name",
            "project__number",
            "project__client__name",
        ),
        filter_fields={"client": "project__client", "project": "project"},
        template="receipt/kit_template_list.html",
        title="Bottle kits",
        placeholder="Template, project or client",
        inline=("client", "active"),
        more=("project",),
        extra=_can(request.user),
    )


@login_required
def kit_template_detail(request, pk):
    require_staff(request.user)
    template = get_object_or_404(KitTemplate.objects.select_related("project__client"), pk=pk)
    lines = list(
        template.lines.select_related("bottle_type")
        .prefetch_related("tests__analyte", "tests__method")
        .order_by("position")
    )
    return render(
        request,
        "receipt/kit_template_detail.html",
        {
            "page_title": template.name,
            "template": template,
            "lines": lines,
            "bottle_total": sum(line.quantity for line in lines),
            "kit_count": template.kits.count(),
            "events": _history("receipt.kittemplate", template.pk),
            **_can(request.user),
        },
    )


def _template_page(request, template=None):
    require_role(request.user, *TEMPLATE_ROLES)
    keep_bottles, keep_tests, initial = [], [], []
    if template is not None:
        for line in template.lines.prefetch_related("tests").order_by("position"):
            tests = [test.pk for test in line.tests.all()]
            keep_bottles.append(line.bottle_type_id)
            keep_tests.extend(tests)
            initial.append(
                {"bottle_type": line.bottle_type_id, "quantity": line.quantity, "tests": tests}
            )
    form_initial = {}
    if template is None and request.GET.get("project", "").isdigit():
        form_initial["project"] = request.GET["project"]
    form = KitTemplateForm(request.POST or None, template=template, initial=form_initial)
    formset = KitLineFormSet(
        request.POST or None,
        initial=initial,
        form_kwargs={"keep_bottles": keep_bottles, "keep_tests": keep_tests},
    )
    if request.method == "POST" and form.is_valid() and formset.is_valid():
        data = form.cleaned_data
        try:
            saved, changed = save_kit_template(
                actor=request.user,
                template=template,
                project=data.get("project"),
                name=data["name"],
                notes=data["notes"],
                is_active=data.get("is_active", True),
                lines=formset.lines(),
                reason=data.get("reason", ""),
                expected_revision=data.get("expected_revision"),
            )
        except ValidationError as exc:
            _errors(form, exc)
        else:
            messages.success(request, "Kit template saved." if changed else "No changes to save.")
            return redirect("receipt:kit-template-detail", pk=saved.pk)
    return render(
        request,
        "receipt/kit_template_form.html",
        {
            "page_title": f"Edit {template.name}" if template else "New kit template",
            "submit_label": "Save changes" if template else "Create kit template",
            "form": form,
            "formset": formset,
            "template": template,
            "cancel_url": (
                reverse("receipt:kit-template-detail", args=[template.pk])
                if template
                else reverse("receipt:kit-template-list")
            ),
        },
    )


@login_required
def kit_template_create(request):
    return _template_page(request)


@login_required
def kit_template_edit(request, pk):
    require_role(request.user, *TEMPLATE_ROLES)
    return _template_page(
        request, get_object_or_404(KitTemplate.objects.select_related("project"), pk=pk)
    )
