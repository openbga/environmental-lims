from django import forms
from django.contrib import admin

from accounts.roles import has_role

from .lab_access import ROLE_ERROR, add_lab, select_lab
from .models import Lab
from .retention import set_record_retention, validate_retention_change
from .workspaces import current_lab_id, isolation_ready


class RecordRetentionForm(forms.ModelForm):
    expected_revision = forms.IntegerField(widget=forms.HiddenInput)
    reason = forms.CharField(max_length=2000, widget=forms.Textarea(attrs={"rows": 3}))

    class Meta:
        model = Lab
        fields = ["record_retention_statement"]
        widgets = {"record_retention_statement": forms.Textarea(attrs={"rows": 8})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial["expected_revision"] = self.instance.record_retention_revision

    def clean(self):
        data = super().clean()
        if not self.errors:
            # Django admin wraps change-form validation and save in one atomic transaction.
            lab = Lab.objects.select_for_update().get(pk=self.instance.pk)
            validate_retention_change(
                lab,
                expected_revision=data["expected_revision"],
                statement=data["record_retention_statement"],
                reason=data["reason"],
            )
        return data


class AddLabForm(forms.ModelForm):
    class Meta:
        model = Lab
        fields = ["name"]
        help_texts = {
            "name": (
                "Use a distinct laboratory name. It will print on this lab’s reports and invoices. "
                "Clients are shared. You will be the first staff member. "
                "Existing staff keep access to their current lab."
            )
        }

    def clean_name(self):
        name = self.cleaned_data["name"]
        if not isolation_ready():
            raise forms.ValidationError(ROLE_ERROR)
        Lab.objects.select_for_update().get(pk=1)
        if Lab.objects.filter(name__iexact=name).exists():
            raise forms.ValidationError("A laboratory already uses this name.")
        return name


@admin.register(Lab)
class LabAdmin(admin.ModelAdmin):
    form = RecordRetentionForm
    list_display = ["name", "record_retention_revision"]
    readonly_fields = ["name", "timezone"]
    fields = ["name", "timezone", "record_retention_statement", "reason", "expected_revision"]
    actions = None

    def get_queryset(self, request):
        return super().get_queryset(request).filter(pk=current_lab_id())

    def get_fields(self, request, obj=None):
        return super().get_fields(request, obj) if obj else ["name"]

    def get_readonly_fields(self, request, obj=None):
        return self.readonly_fields if obj else ()

    def get_form(self, request, obj=None, **kwargs):
        if obj is None:
            kwargs["form"] = AddLabForm
        return super().get_form(request, obj, **kwargs)

    def _allowed(self, request):
        return request.user.is_superuser and has_role(request.user, "admin")

    def has_module_permission(self, request):
        return self._allowed(request)

    def has_view_permission(self, request, obj=None):
        return self._allowed(request)

    def has_change_permission(self, request, obj=None):
        return self._allowed(request)

    def has_add_permission(self, request):
        return self._allowed(request) and bool(getattr(request, "lab", None))

    def has_delete_permission(self, request, obj=None):
        return False

    def response_add(self, request, obj, post_url_continue=None):
        # The confirmation link and "continue editing" both open this lab's record.
        select_lab(request, obj.pk)
        return super().response_add(request, obj, post_url_continue)

    def save_model(self, request, obj, form, change):
        if not change:
            add_lab(actor=request.user, lab=obj)
            return
        saved = set_record_retention(
            actor=request.user,
            lab_id=obj.pk,
            expected_revision=form.cleaned_data["expected_revision"],
            statement=form.cleaned_data["record_retention_statement"],
            reason=form.cleaned_data["reason"],
        )
        obj.record_retention_statement = saved.record_retention_statement
        obj.record_retention_revision = saved.record_retention_revision
