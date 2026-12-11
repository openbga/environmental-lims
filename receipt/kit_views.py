"""Pages for kit templates and packed kits. Staff read; the roles in receipt.kits act."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import CharField, Count, Value
from django.db.models.functions import Cast, Concat, LPad
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from accounts.roles import has_role, require_role, require_staff
from core.models import AuditEvent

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
    return list_response(
        request,
        queryset=Kit.objects.select_related("project__client", "packed_by").annotate(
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
        },
        date_fields=(("packed", "packed_at"),),
        template="receipt/kit_list.html",
        title="Bottle kits",
        placeholder="Kit number, order number, template, project or client",
        inline=("client", "project"),
        more=("template", "packed_from", "packed_to"),
        extra=_can(request.user),
    )


@login_required
def kit_detail(request, pk):
    require_staff(request.user)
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
            "events": _history("receipt.kit", kit.pk),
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
    template = None
    if request.method == "POST" and form.is_valid():
        template = form.cleaned_data["template"]
        try:
            kit = pack_kit(
                actor=request.user,
                template=template,
                order_reference=form.cleaned_data["order_reference"],
                expected_revision=form.expected_revision(template),
            )
        except ValidationError as exc:
            _errors(form, exc)
        else:
            messages.success(request, f"Packed {kit.number}.")
            return redirect("receipt:kit-detail", pk=kit.pk)
    else:
        try:
            template = form.fields["template"].clean(form["template"].value())
        except ValidationError:
            template = None
    if template is not None and not form.is_bound:
        form.initial["previewed"] = f"{template.pk}:{template.revision}"
    preview = None
    if template is not None:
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
            "cancel_url": reverse("receipt:kit-list"),
        },
    )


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
