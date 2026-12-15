"""Forms for kit templates, packing a kit and the two lists."""

from django import forms
from django.db.models import Q

from catalog.models import BottleType, TestDefinition
from core.lookups import RemoteSelect

from .filters import SearchFilter
from .forms import GroupedForm, StyledForm
from .kit_models import MAX_KIT_BOTTLES, MAX_LINE_QUANTITY, KitTemplate
from .models import Client, Project
from .widgets import RequestedTestsField

TEST_ORDER = ("analyte__name", "method__code", "matrix")


class BottleChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, bottle):
        from catalog.templatetags.catalog_extras import plain_decimal

        text = (
            f"{bottle.code} · {bottle.name} · {plain_decimal(bottle.nominal_volume)} "
            f"{bottle.volume_unit} · {bottle.preservative}"
        )
        return text if bottle.is_active else f"{text} (retired)"


class KitTemplateForm(GroupedForm, StyledForm, forms.Form):
    """Header of a kit template. The lines are the formset beside it."""

    groups = (
        (
            "Kit template",
            (("project", "col-12"), ("name", "col-md-8"), ("is_active", "col-md-4")),
        ),
        ("Notes", (("notes", "col-12"),)),
    )

    project = forms.ModelChoiceField(
        queryset=Project.objects.filter(is_active=True, client__is_active=True).select_related(
            "client"
        ),
        widget=RemoteSelect("active-projects"),
        help_text="Kits packed from this template are for this project. It cannot be changed.",
    )
    name = forms.CharField(
        max_length=120, help_text="Unique within the project, for example Quarterly metals."
    )
    notes = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="Packing instructions for the person who packs the kit. Not printed on labels.",
    )
    is_active = forms.BooleanField(
        required=False,
        initial=True,
        label="Active",
        help_text="Clear to retire the template. Kits can only be packed from an active template.",
    )
    reason = forms.CharField(
        required=False,
        label="Reason for change",
        help_text="Required when you change anything. Kept in the template's history.",
        widget=forms.Textarea(attrs={"rows": 2}),
    )
    expected_revision = forms.IntegerField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, template=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.template = template
        self.fields["is_active"].widget.attrs["class"] = "form-check-input"
        if template is None:
            del self.fields["reason"], self.fields["expected_revision"], self.fields["is_active"]
            return
        del self.fields["project"]
        # An edit always says which revision it was opened at, so it cannot replace a newer one.
        self.fields["expected_revision"].required = True
        self.initial.update(
            name=template.name,
            notes=template.notes,
            is_active=template.is_active,
            expected_revision=template.revision,
        )

    def clean(self):
        data = super().clean()
        if self.template is not None and "reason" in self.fields:
            changed = [n for n in self.changed_data if n not in {"reason", "expected_revision"}]
            if changed and not (data.get("reason") or "").strip():
                self.add_error("reason", "Give the reason for this change.")
        return data


class KitTemplateLineForm(StyledForm, forms.Form):
    bottle_type = BottleChoiceField(
        queryset=BottleType.objects.none(),
        label="Bottle type",
        empty_label="Choose a bottle type",
    )
    quantity = forms.IntegerField(
        min_value=1,
        max_value=MAX_LINE_QUANTITY,
        initial=1,
        widget=forms.NumberInput(attrs={"inputmode": "numeric"}),
        help_text=f"Bottles of this type in each kit, 1 to {MAX_LINE_QUANTITY}.",
    )
    tests = RequestedTestsField(
        queryset=TestDefinition.objects.none(),
        label="Tests",
        help_text="The tests this bottle is for. Only tests the bottle type serves can be chosen.",
    )

    def __init__(self, *args, keep_bottles=(), keep_tests=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["bottle_type"].queryset = BottleType.objects.filter(
            Q(is_active=True) | Q(pk__in=keep_bottles)
        ).order_by("code")
        self.fields["tests"].queryset = (
            TestDefinition.objects.filter(Q(is_active=True) | Q(pk__in=keep_tests))
            .select_related("analyte", "method")
            .order_by(*TEST_ORDER)
        )


class BaseKitLineFormSet(forms.BaseFormSet):
    default_error_messages = {"too_few_forms": "Add at least one bottle to the kit."}

    def clean(self):
        super().clean()
        if any(self.errors):
            return
        seen, total = set(), 0
        for form in self.forms:
            if not form.cleaned_data or form.cleaned_data.get("DELETE"):
                continue
            bottle = form.cleaned_data["bottle_type"]
            if bottle.pk in seen:
                raise forms.ValidationError(
                    "Each bottle type can appear once; raise its quantity instead."
                )
            seen.add(bottle.pk)
            total += form.cleaned_data["quantity"]
        if total > MAX_KIT_BOTTLES:
            raise forms.ValidationError(
                f"A kit holds at most {MAX_KIT_BOTTLES} bottles (this one has {total})."
            )

    def lines(self):
        """Submitted lines for receipt.kits.save_kit_template, in form order."""
        return [
            {
                "bottle_type": form.cleaned_data["bottle_type"],
                "quantity": form.cleaned_data["quantity"],
                "tests": list(form.cleaned_data["tests"]),
            }
            for form in self.forms
            if form.cleaned_data and not form.cleaned_data.get("DELETE")
        ]


KitLineFormSet = forms.formset_factory(
    KitTemplateLineForm,
    formset=BaseKitLineFormSet,
    extra=1,
    min_num=1,
    validate_min=True,
    max_num=40,
    validate_max=True,
    absolute_max=40,
    can_delete=True,
)


class PackKitForm(StyledForm, forms.Form):
    # Every template validates here. The lookup offers only active templates of active projects,
    # and packing refuses an inactive one by name, so a template that went inactive after it was
    # chosen gets the reason instead of a generic invalid-choice error.
    template = forms.ModelChoiceField(
        queryset=KitTemplate.objects.select_related("project__client"),
        widget=RemoteSelect("kit-templates"),
        label="Kit template",
        help_text="Active templates of active projects. The kit is for the template's project.",
    )
    order_reference = forms.CharField(
        required=False,
        max_length=120,
        label="Order number",
        help_text="Optional. Without a confirmed match, the kit keeps the typed reference.",
    )
    order_check = forms.CharField(required=False, widget=forms.HiddenInput, max_length=4096)
    # "<template id>:<revision>" of the template previewed on this page, so a different template
    # chosen afterwards is not refused for the preview's revision.
    previewed = forms.CharField(required=False, widget=forms.HiddenInput)

    def prepare_preview(self, template):
        """Tie the next action to the contents shown, even on a failed lookup or pack."""
        previewed = f"{template.pk}:{template.revision}"
        if self.is_bound:
            # The submitted values have already been checked. Keep operator input and errors,
            # but the new preview supersedes the previous revision and any failed confirmation.
            self.data = self.data.copy()
            self.data[self.add_prefix("previewed")] = previewed
            self.data[self.add_prefix("order_check")] = ""
        else:
            self.initial["previewed"] = previewed

    def expected_revision(self, template):
        """The revision the preview showed for `template`, or None when it showed another."""
        pk, _, revision = (self.cleaned_data.get("previewed") or "").partition(":")
        return int(revision) if pk == str(template.pk) and revision.isdigit() else None


class KitTemplateFilter(SearchFilter):
    client = forms.ModelChoiceField(
        queryset=Client.objects.all(),
        required=False,
        empty_label="Any client",
        widget=RemoteSelect("clients"),
    )
    project = forms.ModelChoiceField(
        queryset=Project.objects.select_related("client"),
        required=False,
        empty_label="Any project",
        widget=RemoteSelect("projects"),
    )
    active = forms.ChoiceField(
        required=False,
        label="Status",
        choices=[("", "All statuses"), ("yes", "Active"), ("no", "Retired")],
    )

    def clean(self):
        data = super().clean()
        client, project = data.get("client"), data.get("project")
        if client and project and project.client_id != client.pk:
            self.add_error("project", "Select a project belonging to the selected client.")
        return data


class KitFilter(KitTemplateFilter):
    active = None
    order_link = forms.ChoiceField(
        required=False,
        choices=[
            ("", "Any order link"),
            ("pending", "Link pending"),
            ("linked", "Link confirmed"),
            ("none", "No match"),
        ],
    )
    template = forms.ModelChoiceField(
        queryset=KitTemplate.objects.select_related("project"),
        required=False,
        empty_label="Any template",
        widget=RemoteSelect("all-kit-templates"),
    )
    packed_from = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    packed_to = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))

    def clean(self):
        data = super().clean()
        start, end = data.get("packed_from"), data.get("packed_to")
        if start and end and start > end:
            self.add_error("packed_to", "End date must be on or after the start date.")
        return data
