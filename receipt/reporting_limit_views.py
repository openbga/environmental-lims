from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_safe

from accounts.roles import has_role, require_role, require_staff
from catalog.models import Analyte
from core.lookups import RemoteSelect
from core.models import AuditEvent

from .forms import REASON_HELP, StyledForm
from .models import Project, ProjectReportingLimit
from .reporting_limits import FIELDS, save_requirement
from .views import _errors


class EndRequirementForm(StyledForm, forms.Form):
    expected_revision = forms.IntegerField(widget=forms.HiddenInput)
    reason = forms.CharField(
        max_length=1000, widget=forms.Textarea(attrs={"rows": 3}), help_text=REASON_HELP
    )


class RequirementForm(StyledForm, forms.ModelForm):
    analyte = forms.ModelChoiceField(
        queryset=Analyte.objects.all(), widget=RemoteSelect("analytes")
    )
    reason = forms.CharField(
        max_length=1000, widget=forms.Textarea(attrs={"rows": 3}), help_text=REASON_HELP
    )

    class Meta:
        model = ProjectReportingLimit
        fields = (*FIELDS, "reason")
        widgets = {"limit": forms.TextInput(attrs={"inputmode": "decimal"})}
        help_texts = {
            "unit": "Enter the unit as it appears on results, such as ug/L.",
            "basis": "Select wet or dry weight for soil. Leave blank for water and wastewater.",
            "source": "Enter the reference for this requirement, such as a client specification.",
        }


@login_required
@require_safe
def project_requirements(request, pk):
    require_staff(request.user)
    project = get_object_or_404(Project.objects.select_related("client"), pk=pk)
    requirements = (
        project.reporting_limits.filter(is_active=True)
        .select_related("analyte")
        .order_by("analyte__name", "matrix", "unit", "basis")
    )
    requirement_ids = [str(pk) for pk in project.reporting_limits.values_list("pk", flat=True)]
    history = (
        AuditEvent.objects.filter(
            object_type=ProjectReportingLimit._meta.label_lower, object_id__in=requirement_ids
        )
        .select_related("actor")
        .order_by("occurred_at", "pk")
    )
    return render(
        request,
        "receipt/project_requirements.html",
        {
            "page_title": f"Reporting limits for {project.name}",
            "project": project,
            "requirements": requirements,
            "history": history,
            "can_manage": has_role(request.user, "project_manager"),
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def requirement_form(request, pk, requirement_pk=None, *, end=False):
    require_role(request.user, "project_manager")
    project = get_object_or_404(Project, pk=pk)
    requirements = project.reporting_limits.all()
    if request.method == "GET":
        requirements = requirements.filter(is_active=True)
    requirement = (
        get_object_or_404(requirements, pk=requirement_pk)
        if requirement_pk is not None
        else ProjectReportingLimit(project=project)
    )
    data = request.POST if request.method == "POST" else None
    initial = {"expected_revision": requirement.revision}
    if end:
        label, submit = "End requirement", "End requirement"
        form = EndRequirementForm(data, initial=initial)
    else:
        label = "Edit requirement" if requirement_pk else "Add requirement"
        submit = "Save requirement" if requirement_pk else "Add requirement"
        form = RequirementForm(data, instance=requirement, initial=initial)
        if requirement_pk:
            form.fields["expected_revision"] = forms.IntegerField(widget=forms.HiddenInput)

    if request.method == "POST" and form.is_valid():
        cleaned = form.cleaned_data
        try:
            save_requirement(
                actor=request.user,
                project_id=project.pk,
                pk=requirement_pk,
                expected_revision=cleaned.get("expected_revision"),
                reason=cleaned["reason"],
                values=None if end else {name: cleaned[name] for name in FIELDS},
            )
        except ValidationError as exc:
            _errors(form, exc)
        else:
            messages.success(request, "Requirement ended." if end else "Requirement saved.")
            return redirect("receipt:project-requirements", pk=project.pk)

    cancel_url = reverse("receipt:project-requirements", args=[project.pk])
    return render(
        request,
        "receipt/reporting_limit_form.html",
        {
            "page_title": label,
            "form": form,
            "submit_label": submit,
            "cancel_url": cancel_url,
            "requirement": requirement,
            "end": end,
            "crumbs": [
                ("Projects", reverse("receipt:project-list")),
                (f"Reporting limits for {project.name}", cancel_url),
                (label, None),
            ],
        },
    )
