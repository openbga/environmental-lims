"""Forms for client field devices and the intake register."""

from django import forms

from receipt.forms import StyledForm

from .forms import FilterForm
from .models import FieldDevice


class FieldDeviceRegistrationForm(StyledForm, forms.Form):
    name = forms.CharField(
        label="Device name",
        max_length=FieldDevice._meta.get_field("name").max_length,
        help_text="Choose a name the laboratory will recognize, such as North crew tablet.",
    )


class FieldDeviceFilter(FilterForm):
    status = forms.ChoiceField(
        required=False,
        choices=[("", "All statuses"), ("active", "Active"), ("revoked", "Revoked")],
    )


class FieldDeviceRevocationForm(StyledForm, forms.Form):
    reason = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="The laboratory keeps this reason with the registration.",
    )
