"""The laboratory administrator's starting favorites for each staff role."""

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.shortcuts import redirect, render

from accounts.roles import ROLES, require_role

from . import menu_defaults
from .concurrency import protect_form
from .models import Lab
from .templatetags.navigation import ITEMS
from .workspaces import current_lab_id

LABELS = {
    "admin": "Administrator",
    "custodian": "Sample custodian",
    "analyst": "Analyst",
    "reviewer": "Reviewer",
    "approver": "Approver",
    "project_manager": "Project manager",
}


class MenuDefaultsForm(forms.Form):
    def __init__(self, *args, lab, **kwargs):
        super().__init__(*args, **kwargs)
        for role in ROLES:
            allowed = menu_defaults.choices_for(role)
            initial = menu_defaults.defaults_for(lab, role)
            # A multiple select presents its selection in option order, including on redisplay.
            selected = self.data.getlist(role) if self.is_bound else initial
            order = dict.fromkeys([*selected, *allowed])
            self.fields[role] = forms.MultipleChoiceField(
                label=LABELS[role],
                choices=[(key, ITEMS[key].label) for key in order if key in allowed],
                initial=initial,
                required=False,
            )
        if lab is not None:
            protect_form(self, lab)


@login_required
def edit_defaults(request):
    require_role(request.user, "admin")
    lab = Lab.objects.filter(pk=current_lab_id()).first()
    form = MenuDefaultsForm(request.POST if request.method == "POST" else None, lab=lab)
    if lab is not None and form.is_bound and form.is_valid():
        try:
            changed = menu_defaults.save_defaults(
                actor=request.user,
                selections={role: form.cleaned_data[role] for role in ROLES},
                expected_state=form.cleaned_data["original_state"],
            )
        except ValidationError as error:
            form.add_error(None, error)
        else:
            if changed:
                messages.success(request, "Role defaults saved.")
            else:
                messages.info(request, "No changes to save.")
            return redirect("dashboard")
    return render(
        request,
        "core/menu_defaults.html",
        {"page_title": "Edit role defaults", "form": form, "lab": lab},
    )
