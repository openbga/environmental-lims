"""Validated list filters. Inactive records remain searchable historical records."""

from django import forms

from core.lookups import RemoteSelect
from core.months import MonthField, PeriodField
from core.project_scope import MANAGER_CHOICES

from .forms import StaffChoiceField, StyledForm
from .models import Client, Order, Project, Sample
from .vocabulary import US_STATES


class SearchFilter(StyledForm, forms.Form):
    q = forms.CharField(required=False, max_length=200, label="Search")

    def clean(self):
        data = super().clean()
        client, project = data.get("client"), data.get("project")
        if client and project and project.client_id != client.pk:
            self.add_error("project", "Select a project belonging to the selected client.")
        for prefix in ("received", "collected", "created"):
            start, end = data.get(f"{prefix}_from"), data.get(f"{prefix}_to")
            if start and end and start > end:
                self.add_error(f"{prefix}_to", "End date must be on or after the start date.")
        return data


class ClientFilter(SearchFilter):
    active = forms.ChoiceField(
        required=False,
        choices=[("", "All statuses"), ("all", "All"), ("yes", "Active"), ("no", "Inactive")],
        label="Status",
    )
    state = forms.ChoiceField(required=False, choices=[("", "Any state"), *US_STATES])


class ProjectFilter(ClientFilter):
    state = None
    client = forms.ModelChoiceField(
        queryset=Client.objects.all(),
        required=False,
        empty_label="Any client",
        widget=RemoteSelect("clients"),
    )
    regulatory_program = forms.ChoiceField(
        required=False,
        label="Program",
        choices=[("", "Any program"), *Project.RegulatoryProgram.choices],
    )
    project_manager = StaffChoiceField(
        required=False, label="Project manager", empty_label="Any project manager"
    )


class OrderFilter(SearchFilter):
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
    priority = forms.ChoiceField(
        required=False,
        label="Turnaround",
        choices=[("", "Any turnaround"), *Order.Priority.choices],
    )
    manager = forms.ChoiceField(required=False, label="Project manager", choices=MANAGER_CHOICES)
    work = forms.ChoiceField(
        required=False,
        label="Work",
        choices=[("", "Any"), ("outstanding", "Tests not yet reported")],
    )
    billing = forms.ChoiceField(
        required=False,
        label="Invoice",
        choices=[
            ("", "Any"),
            ("uninvoiced", "Fully reported, no invoice"),
            ("unbillable", "Fully reported, no invoice, and cannot be invoiced yet"),
        ],
    )
    deadline = forms.ChoiceField(
        required=False,
        label="Delivery target",
        choices=[("", "Any"), ("unscheduled", "None set, samples received")],
    )
    created_from = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    created_to = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    delivered = PeriodField(
        label="Delivered in",
        help_text=(
            "Calendar month (YYYY-MM, laboratory time), or last30 or prior30 for the last 30 days "
            "and the 30 days before, in which every test was first reported. "
            "Cancelled orders and rejected samples are left out."
        ),
    )
    delivery = forms.ChoiceField(
        required=False,
        label="Delivery",
        choices=[
            ("", "Any delivered order"),
            ("on_time", "On time"),
            ("late", "Late"),
            ("with_target", "With a delivery target (on time or late)"),
            ("no_target", "Delivered with no target"),
        ],
    )

    def clean(self):
        data = super().clean()
        if data.get("delivery") and not data.get("delivered"):
            self.add_error("delivered", "Enter the period delivered to filter by delivery.")
        return data


class SampleFilter(SearchFilter):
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
    matrix = forms.ChoiceField(
        required=False, choices=[("", "All matrices"), *Sample.Matrix.choices]
    )
    disposition = forms.ChoiceField(
        required=False, choices=[("", "All dispositions"), *Sample.Disposition.choices]
    )
    sample_type = forms.ChoiceField(
        required=False, choices=[("", "All sample types"), *Sample.SampleType.choices]
    )
    source_type = forms.ChoiceField(
        required=False,
        label="Sample source",
        choices=[("", "All sources"), *Sample.Source.choices],
    )
    received_from = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    received_to = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    received_month = MonthField(
        label="Received in",
        help_text="Calendar month (YYYY-MM, laboratory time) the sample was received.",
    )
    at_receipt = forms.ChoiceField(
        required=False,
        label="At receipt",
        choices=[
            ("", "Any"),
            ("exception", "Hold, qualify, reject or a discrepancy"),
            ("hold", "Hold"),
            ("qualify", "Qualify"),
            ("reject", "Reject"),
            ("discrepancy", "Discrepancy recorded"),
            ("recorded", "A receipt event is recorded"),
            ("not_recorded", "No receipt event recorded"),
        ],
        help_text="Read from the receipt event, not the sample's current disposition.",
    )
    collected_from = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    collected_to = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))

    def clean(self):
        data = super().clean()
        if data.get("at_receipt") and not data.get("received_month"):
            self.add_error("received_month", "Enter the month received to filter by receipt.")
        return data
