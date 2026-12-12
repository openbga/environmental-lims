"""Forms of the client notice pages. core.notices applies the same rules when saving."""

from django import forms

from receipt.models import Client

from .lookups import RemoteSelect
from .models import ClientNotice
from .notices import KIND_DESCRIPTIONS, SWITCHES

PAGE_SIZES = [(size, f"{size} rows") for size in (25, 50, 100)]


class NoticeSettingsForm(forms.Form):
    """Which notices the laboratory sends to client users. All are off until turned on."""

    samples_received = forms.BooleanField(
        required=False,
        label="Samples received",
        help_text="One email per order and receipt day, naming the client sample IDs received.",
    )
    receipt_decision = forms.BooleanField(
        required=False,
        label="A receipt problem needs a decision",
        help_text="Sent when a sample is put on hold at receipt or afterwards.",
    )
    report_issued = forms.BooleanField(
        required=False,
        label="Report issued",
        help_text="Sent when the first version of a report is issued.",
    )
    report_amended = forms.BooleanField(
        required=False,
        label="Report amended",
        help_text="Sent when a new version replaces an issued report.",
    )

    def __init__(self, *args, lab=None, **kwargs):
        super().__init__(*args, **kwargs)
        if lab is not None:
            for kind, name in SWITCHES.items():
                self.initial[kind] = getattr(lab, name)

    def switches(self):
        return {kind: bool(self.cleaned_data[kind]) for kind in SWITCHES}

    def fields_in_order(self):
        return [self[kind] for kind in SWITCHES]


class NoticePreferenceForm(forms.Form):
    """A client user's own choice among the notices the laboratory currently sends."""

    send = forms.MultipleChoiceField(
        label="Email me when",
        required=False,
        widget=forms.CheckboxSelectMultiple(attrs={"class": "form-check-input"}),
    )

    def __init__(self, *args, kinds, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["send"].choices = [
            (kind.value, f"{kind.label}: {KIND_DESCRIPTIONS[kind]}") for kind in kinds
        ]


class NoticeFilterForm(forms.Form):
    """List filters. Invalid input is reported and never widened."""

    q = forms.CharField(
        label="Search",
        required=False,
        max_length=200,
        widget=forms.SearchInput(attrs={"placeholder": "Recipient, order or sample"}),
    )
    status = forms.ChoiceField(
        label="Status",
        required=False,
        choices=[("", "Any status"), *ClientNotice.Status.choices],
    )
    kind = forms.ChoiceField(
        label="Notice",
        required=False,
        choices=[("", "Any notice"), *ClientNotice.Kind.choices],
    )
    client = forms.ModelChoiceField(
        queryset=Client.objects.all(),
        required=False,
        empty_label="Any client",
        widget=RemoteSelect("clients"),
    )
    per_page = forms.TypedChoiceField(
        label="Rows per page", choices=PAGE_SIZES, coerce=int, required=False
    )
    sort = forms.CharField(required=False, widget=forms.HiddenInput())
