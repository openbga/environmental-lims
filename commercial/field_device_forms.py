"""Forms for client field devices and the intake register."""

import re
from datetime import UTC
from uuid import uuid4
from zoneinfo import ZoneInfo

from django import forms
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from catalog.models import TestDefinition
from receipt.forms import StyledForm
from receipt.labels import MAX_LABELS
from receipt.models import Sample
from receipt.widgets import RequestedTestsField

from . import (
    collection_photos,
    dispatch_photos,
    field_collection_clock,
    field_devices,
    field_dispatch,
    field_position,
    field_readings,
    sampler_transfers,
)
from .forms import (
    DATETIME,
    FilterForm,
    SubmissionActionForm,
    SubmissionContainerFormSet,
    SubmissionSampleForm,
)
from .models import CollectionPhoto, DispatchPhoto, FieldDevice, SubmissionSample
from .pricing import test_label

PHOTO_KINDS = [("", "Choose a type"), *DispatchPhoto.Kind.choices]
PHOTO_FILE_ATTRS = {
    "accept": ".jpg,.jpeg,.png",
    "data-photo-max-bytes": dispatch_photos.MAX_PHOTO_BYTES,
}
PHOTO_FILE_HELP = "Choose a still JPEG or PNG up to 10 MiB and 16 million pixels."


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


class FieldPlannedSampleFilter(FilterForm):
    bottle_code = forms.RegexField(
        # A planned label of a client submission, or one bottle of a packed kit.
        re.compile(
            r"\A(?:PLN-[1-9][0-9]{0,18}-[1-9][0-9]{0,18}-(?:0[1-9]|[1-9][0-9]{1,18})"
            r"|KIT-[0-9]{6,18}-[0-9]{3})\Z",
            re.I | re.ASCII,
        ),
        required=False,
        label="Planned bottle code",
        widget=forms.TextInput(attrs={"placeholder": "Scan or type the full code"}),
        error_messages={"invalid": "Enter the full code printed on the bottle label."},
    )


class FieldPreparedBottleLookupForm(StyledForm, forms.Form):
    bottle_code = forms.CharField(
        label="Planned bottle code",
        required=False,
        widget=forms.TextInput(
            attrs={
                "aria-describedby": "prepared-bottle-hint prepared-bottle-status",
                "autocomplete": "off",
                "autocapitalize": "none",
                "spellcheck": "false",
                "disabled": True,
            }
        ),
    )


class DispatchPhotoForm(StyledForm, forms.Form):
    kind = forms.ChoiceField(label="Photo type", choices=PHOTO_KINDS)
    uploaded = forms.FileField(
        label="Photo file",
        widget=forms.FileInput(attrs=PHOTO_FILE_ATTRS),
        help_text=PHOTO_FILE_HELP,
    )
    sha256 = forms.RegexField(
        r"\A[0-9a-fA-F]{64}\Z",
        label="Photo checksum",
        max_length=64,
        widget=forms.HiddenInput,
        error_messages={
            "required": "Your browser did not prepare the photo. Reselect it and try again.",
            "invalid": "The checksum is invalid. Reselect the photo and try again.",
        },
    )


class CollectionPhotoForm(DispatchPhotoForm):
    kind = forms.ChoiceField(
        label="Photo shows",
        choices=[("", "Choose what the photo shows"), *CollectionPhoto.Kind.choices],
    )


class SavedCollectionPhotoForm(StyledForm, forms.Form):
    """Optional on the device. Once selected, all three parts travel together."""

    photo_kind = forms.ChoiceField(
        required=False,
        label="Photo shows",
        choices=[("", "Choose what the photo shows"), *CollectionPhoto.Kind.choices],
    )
    photo_file = forms.FileField(
        required=False,
        label="Photo file",
        widget=forms.FileInput(
            attrs={**PHOTO_FILE_ATTRS, "data-photo-max-pixels": dispatch_photos.MAX_PHOTO_PIXELS}
        ),
        help_text=PHOTO_FILE_HELP,
    )

    @staticmethod
    def read(data, files):
        if not files and not any(
            value
            for key in ("photo_kind", "photo_file", "photo_sha256")
            for value in data.getlist(key)
        ):
            return None
        if (
            set(files) != {"photo_file"}
            or "photo_file" in data
            or len(files.getlist("photo_file")) != 1
            or len(data.getlist("photo_kind")) != 1
            or len(data.getlist("photo_sha256")) != 1
        ):
            raise forms.ValidationError(
                "Send one saved photo with its type and checksum, or clear the photo before saving."
            )
        return collection_photos.prepare_photo(
            kind=data["photo_kind"], uploaded=files["photo_file"], sha256=data["photo_sha256"]
        )


class BottleConditionForm(StyledForm, forms.Form):
    condition = forms.CharField(label="Bottle condition", max_length=160)
    seal_numbers = forms.CharField(
        label="Observed seal numbers",
        max_length=500,
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
    )


class HandoverForm(BottleConditionForm):
    photo_kind = forms.ChoiceField(required=False, label="Photo type", choices=PHOTO_KINDS)
    photo_file = forms.FileField(
        required=False,
        label="Photo file",
        widget=forms.FileInput(
            attrs={**PHOTO_FILE_ATTRS, "data-photo-max-pixels": dispatch_photos.MAX_PHOTO_PIXELS}
        ),
        help_text=PHOTO_FILE_HELP,
    )

    def clean(self):
        data = super().clean()
        photo_kind = data.pop("photo_kind", "")
        photo_file = data.pop("photo_file", None)
        # An ordinary URL-encoded form can submit a selected filename without its bytes.
        if photo_kind or photo_file or self.data.get(self.add_prefix("photo_file")):
            raise forms.ValidationError(
                "Save the handover on this device to keep its photo, "
                "or clear the photo before recording."
            )
        return data


class BottleSelectionForm(StyledForm, forms.Form):
    bottle_codes = forms.MultipleChoiceField(
        label="Bottles handed over",
        help_text=(
            "Choose each bottle you are handing to the carrier. "
            "Match its label to the sample and container."
        ),
        error_messages={"invalid_choice": "Bottle %(value)s is unavailable for this dispatch."},
    )

    def __init__(self, *args, shipment, snapshot, **kwargs):
        super().__init__(*args, **kwargs)
        # Use the whole frozen list so a concurrent receipt cannot change the input format.
        frozen_codes = [
            code
            for sample in snapshot.data.get("samples", [])
            for container in sample.get("containers", [])
            for code in container.get("bottle_codes", [])
        ]
        self.bottle_count = len(frozen_codes)
        if self.bottle_count > MAX_LABELS:
            self.bottle_groups = list(field_dispatch.dispatch_groups(shipment, snapshot))
            self.fields["bottle_codes"] = forms.CharField(
                label="Bottles handed over",
                help_text=(
                    "Scan or type one full bottle code per line. "
                    "Check the sample and container under Available bottles."
                ),
                # Each printed code followed by CRLF, including after the final scan.
                max_length=sum(len(code) + 2 for code in frozen_codes),
                widget=forms.Textarea(
                    attrs={"class": "form-control", "rows": 5, "spellcheck": "false"}
                ),
            )
            self.has_choices = bool(self.bottle_groups)
        else:
            choices = list(field_dispatch.dispatch_choices(shipment, snapshot))
            self.fields["bottle_codes"].choices = choices
            self.has_choices = bool(choices)

    def available_codes(self):
        if self.bottle_count > MAX_LABELS:
            return [code for _, _, codes in self.bottle_groups for code in codes]
        return [code for code, _ in self.fields["bottle_codes"].choices]

    def clean_bottle_codes(self):
        value = self.cleaned_data["bottle_codes"]
        if isinstance(value, str):
            codes = [line.strip() for line in value.splitlines() if line.strip()]
            if len(codes) > self.bottle_count:
                raise forms.ValidationError(
                    "Enter each bottle from this accepted version only once."
                )
            return codes
        return value


class CarrierDispatchForm(BottleSelectionForm, HandoverForm):
    field_order = ("bottle_codes", "carrier", "tracking")
    carrier = forms.CharField(max_length=160)
    tracking = forms.CharField(label="Tracking number", max_length=160)


class SamplerTransferForm(BottleSelectionForm, BottleConditionForm):
    field_order = ("receiver_id", "bottle_codes")
    receiver_id = forms.TypedChoiceField(
        label="Receiving sampler",
        coerce=int,
        help_text="Choose the sampler taking the bottles. They confirm on their own browser.",
        error_messages={
            "invalid_choice": "Choose another active sampler from your client account."
        },
    )

    def __init__(self, *args, actor, **kwargs):
        super().__init__(*args, **kwargs)
        choices = [
            (user.pk, sampler_transfers.name(user)) for user in sampler_transfers.partners(actor)
        ]
        self.has_partners = bool(choices)
        self.fields["receiver_id"].choices = [("", "Choose a sampler"), *choices]
        bottles = self.fields["bottle_codes"]
        if isinstance(bottles, forms.MultipleChoiceField):
            bottles.help_text = (
                "Match each bottle label to the sample and container before selecting it."
            )
            bottles.error_messages["invalid_choice"] = (
                "Bottle %(value)s is unavailable for transfer."
            )


class OfflineTransferForm(BottleSelectionForm, BottleConditionForm):
    """Both roles use the same blank form. Each saves only their own observation."""

    field_order = ("side", "other_id", "bottle_codes")
    side = forms.ChoiceField(
        label="Your part in the transfer",
        choices=(
            ("", "Choose an action"),
            ("sender", "I handed over bottles"),
            ("receiver", "I received bottles"),
        ),
    )
    other_id = forms.ChoiceField(
        label="Other sampler",
        help_text="Choose the sampler who handed you the bottles or took them from you.",
    )

    def __init__(self, *args, actor, **kwargs):
        super().__init__(*args, **kwargs)
        choices = [
            (user.pk, sampler_transfers.name(user)) for user in sampler_transfers.partners(actor)
        ]
        self.has_partners = bool(choices)
        self.fields["other_id"].choices = [("", "Choose a sampler"), *choices]
        bottles = self.fields["bottle_codes"]
        bottles.label = "Bottles transferred"
        if isinstance(bottles, forms.MultipleChoiceField):
            bottles.help_text = (
                "Match each label to the sample and container. "
                "Select only the bottles that changed hands."
            )


class WithdrawTransferForm(StyledForm, forms.Form):
    reason = forms.CharField(
        label="Reason for withdrawal",
        max_length=500,
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="Explain why you are withdrawing the transfer. Both records stay on file.",
    )


class FieldDeviceRevocationForm(StyledForm, forms.Form):
    reason = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="The laboratory keeps this reason with the registration.",
    )


class CollectionLocalTimeField(forms.DateTimeField):
    def to_python(self, value):
        if value in self.empty_values:
            return None
        value = value.strip()
        try:
            local_time = parse_datetime(value)
        except ValueError:
            local_time = None
        if local_time is None or ":" not in value:
            raise forms.ValidationError(self.error_messages["invalid"], code="invalid")
        if timezone.is_aware(local_time):
            raise forms.ValidationError("Enter a local date and time without a UTC offset.")
        return local_time


def _local_occurrences(wall_time, zone):
    """Round-trip through UTC to discard nonexistent times and deduplicate ordinary ones."""
    occurrences = set()
    for fold in (0, 1):
        try:
            instant = wall_time.replace(tzinfo=zone, fold=fold).astimezone(UTC)
            returned = instant.astimezone(zone).replace(tzinfo=None)
        except OverflowError:
            continue
        if returned == wall_time:
            occurrences.add(instant)
    return sorted(occurrences)


def _occurrence_label(position, instant, zone):
    local = instant.astimezone(zone)
    offset = local.strftime("%z")
    offset_parts = [offset[:3], offset[3:5]]
    if offset[5:]:
        offset_parts.append(offset[5:])
    return f"{position} occurrence ({local.tzname()}, UTC{':'.join(offset_parts)})"


def collection_time_zone_choices(default_zone):
    """The laboratory zone first, then named locations and UTC, as the field forms offer them."""
    lab_zone = timezone.get_default_timezone()
    zones = field_devices.collection_time_zones()
    locations = {name for name in zones if "/" in name and not name.startswith("Etc/")}
    if default_zone in zones:
        locations.add(default_zone)
    other_locations = sorted((locations | {"UTC"}) - {lab_zone.key})
    return [
        ("", "Choose a time zone"),
        *(
            (zone, zone.replace("_", " ").replace("/", " / "))
            for zone in [lab_zone.key, *other_locations]
        ),
    ]


def occurrence_template():
    """The shared radio field markup used when the browser detects a repeated time."""
    template = forms.Form()
    template.fields["occurrence"] = forms.ChoiceField(
        choices=[("first", "First occurrence"), ("second", "Second occurrence")],
        widget=forms.RadioSelect,
        help_text="This local time occurs twice. Select the actual occurrence.",
    )
    return template["occurrence"]


def field_readings_unit_names():
    """Unit controls start with a value for a single-unit parameter, so they never signal input."""
    return {field_readings.reading_field(p.key, "unit") for p in field_readings.PARAMETERS}


def _field_data_fields():
    """The optional readings and preservation steps, as one block of named form fields."""
    fields = {}
    groups = []
    for parameter in field_readings.PARAMETERS:
        name = field_readings.reading_field
        single_unit = len(parameter.units) == 1
        fields[name(parameter.key, "value")] = forms.CharField(
            required=False,
            label="Value",
            # Nothing runs before field_readings.prepare_text, which the offline form also applies:
            # no stripping and no length limit here, so every limit counts the prepared text.
            strip=False,
            widget=forms.TextInput(
                attrs={"inputmode": "decimal", "autocomplete": "off", "spellcheck": "false"}
            ),
        )
        fields[name(parameter.key, "unit")] = forms.ChoiceField(
            required=False,
            label="Unit",
            initial=parameter.units[0] if single_unit else "",
            choices=[("", "Choose a unit"), *((unit, unit) for unit in parameter.units)],
            error_messages={"invalid_choice": "Choose a unit from the list."},
        )
        fields[name(parameter.key, "measured_at")] = CollectionLocalTimeField(
            required=False, label="Time measured", widget=DATETIME
        )
        fields[name(parameter.key, "instrument")] = forms.CharField(
            required=False,
            label="Instrument",
            strip=False,
            help_text="The meter or kit you used, with its serial number if you have it.",
        )
        groups.append(
            (
                parameter.label,
                parameter.help_text,
                [
                    name(parameter.key, "value"),
                    name(parameter.key, "unit"),
                    name(parameter.key, "measured_at"),
                    name(parameter.key, "measured_at") + "_occurrence",
                    name(parameter.key, "instrument"),
                ],
                (name(parameter.key, "measured_at"),),
            )
        )
    fields["preservation_filtered_at"] = CollectionLocalTimeField(
        required=False, label="Time filtered", widget=DATETIME
    )
    fields["preservation_added_at"] = CollectionLocalTimeField(
        required=False, label="Time preservative added", widget=DATETIME
    )
    fields["preservation_added"] = forms.CharField(
        required=False,
        label="Preservative added",
        strip=False,
        help_text="For example nitric acid to pH below 2.",
    )
    groups.append(
        (
            "Field preservation",
            "",
            [
                "preservation_filtered_at",
                "preservation_filtered_at_occurrence",
                "preservation_added_at",
                "preservation_added_at_occurrence",
                "preservation_added",
            ],
            ("preservation_filtered_at", "preservation_added_at"),
        )
    )
    return fields, groups


FIELD_DATA_FIELDS, FIELD_DATA_GROUPS = _field_data_fields()
FieldDataFields = type("FieldDataFields", (forms.Form,), dict(FIELD_DATA_FIELDS))
_FIELD_DATA_ORDER = tuple(
    name for _legend, _help, names, _times in FIELD_DATA_GROUPS for name in names
)
FIELD_DATA_NAMES = frozenset(_FIELD_DATA_ORDER) | FIELD_DATA_FIELDS.keys()


class FieldSampleCollectionForm(StyledForm, SubmissionActionForm, FieldDataFields):
    field_scope = forms.CharField(required=False, widget=forms.HiddenInput)
    collection_clock_check = forms.CharField(required=False, widget=forms.HiddenInput)
    device_position = forms.CharField(required=False, widget=forms.HiddenInput, strip=False)
    delivery_id = forms.UUIDField(
        required=False,
        widget=forms.HiddenInput(
            attrs={
                "data-vr-unconfirmed-message": (
                    "Your confirmation did not arrive. Check the connection and select "
                    "Record collection again with the same details."
                )
            }
        ),
    )
    time_zone = forms.ChoiceField(
        label="Collection time zone",
        help_text="Choose the time zone where you collected the sample. Search by city or region.",
        error_messages={"invalid_choice": "Choose a time zone from the list."},
    )
    collection_started_at = CollectionLocalTimeField(widget=DATETIME)
    collected_at = CollectionLocalTimeField(widget=DATETIME)
    collector_name = forms.CharField(
        label="Collector",
        max_length=SubmissionSample._meta.get_field("collector_name").max_length,
    )
    collection_location = forms.CharField(
        max_length=SubmissionSample._meta.get_field("collection_location").max_length,
    )

    field_order = (
        "time_zone",
        "collection_started_at",
        "collection_started_at_occurrence",
        "collected_at",
        "collected_at_occurrence",
        "collector_name",
        "collection_location",
        *_FIELD_DATA_ORDER,
    )
    _occurrence_labels = {
        "collection_started_at": "Collection start occurrence",
        "collected_at": "Collected time occurrence",
        **{name: f"{label} occurrence" for name, label in field_readings.TIME_FIELDS.items()},
    }

    def __init__(
        self,
        *args,
        sample,
        submission,
        original=None,
        scope=None,
        device=None,
        clock_server_now=None,
        **kwargs,
    ):
        self.device = device
        self.sample = sample
        self.original = original
        lab_zone = timezone.get_default_timezone()
        default_zone = (
            field_devices.historical_zone_key(original.get("time_zone"))
            if original
            else lab_zone.key
        )
        super().__init__(
            *args,
            initial={
                "expected_revision": submission.revision,
                "field_scope": scope,
                "delivery_id": uuid4,
                "time_zone": default_zone,
                "collector_name": sample.collector_name if sample else original["collector_name"],
                "collection_location": sample.collection_location
                if sample
                else original["collection_location"],
            },
            **kwargs,
        )
        if scope is None or (self.is_bound and "field_scope" not in self.data):
            del self.fields["field_scope"]
        clock_field = field_collection_clock.FIELD_NAME
        if clock_server_now is not None:
            self.fields[clock_field].widget.attrs["data-field-clock-server-now"] = clock_server_now
        elif self.is_bound and clock_field in self.data:
            self.data = self.data.copy()
            self.data.pop(clock_field)
        # Keep the initial server UUID for browsers without JS. Validation responses already
        # carry the submitted identifier, including when the sampler must choose a UTC offset.
        if not self.is_bound:
            self.fields["delivery_id"].widget.attrs["data-vr-new-uuid"] = ""
        elif "delivery_id" in self.data:
            self.fields["delivery_id"].required = True
        else:
            # A form opened before deployment can still correct an invalid entry and resubmit.
            del self.fields["delivery_id"]
        zone_field = self.fields["time_zone"]
        zone_field.choices = collection_time_zone_choices(default_zone)
        zone_name = self.add_prefix("time_zone")
        # Already-open forms have no selector. Retain their earlier default for a delivery retry.
        self._legacy_zone = self.is_bound and zone_name not in self.data
        if self._legacy_zone:
            self.data = self.data.copy()
            self.data[zone_name] = default_zone
            zone_field.widget.attrs["data-field-legacy-zone"] = ""
        selected = self["time_zone"].value()
        self.time_zone = (
            ZoneInfo(selected) if selected and zone_field.valid_value(selected) else None
        )
        collection_type = original["collection_type"] if original else sample.collection_type
        if collection_type == "composite":
            self.fields["collection_started_at"].required = original is None
            self.fields["collected_at"].help_text = "Enter when the composite collection ended."
        elif self.is_bound and self.data.get("collection_started_at"):
            # Keep a supplied start for server validation, even on a grab sample.
            self.fields["collection_started_at"].required = False
        else:
            del self.fields["collection_started_at"]
        for name in self._occurrence_labels.keys() & self.fields.keys():
            attrs = self.fields[name].widget.attrs
            attrs["data-vr-time-zone-field"] = zone_name
            if self.is_bound:
                submitted = self.data.get(self.add_prefix(f"{name}_occurrence"))
                if submitted:
                    attrs["data-field-submitted-occurrence"] = submitted
        self._occurrences = {}
        if self.is_bound and self.time_zone is not None:
            self._add_occurrence_fields()

    @property
    def has_observation_changes(self):
        # A new delivery UUID is generated for each form. Only warn about sampler input.
        return self.is_bound and bool(
            set(self.changed_data) - {"delivery_id", "expected_revision", "field_scope"}
        )

    @property
    def occurrence_template(self):
        return occurrence_template()

    def _add_occurrence_fields(self):
        for name, label in self._occurrence_labels.items():
            field = self.fields.get(name)
            if field is None:
                continue
            raw = field.widget.value_from_datadict(self.data, self.files, self.add_prefix(name))
            try:
                wall_time = field.to_python(raw)
            except forms.ValidationError:
                continue  # The field reports malformed input during cleaning.
            if wall_time is None:
                continue
            occurrences = _local_occurrences(wall_time, self.time_zone)
            values = {
                f"{self.time_zone.key} {instant.isoformat()}": instant for instant in occurrences
            }
            self._occurrences[name] = values
            if len(occurrences) == 2:
                choice_name = f"{name}_occurrence"
                if self._legacy_zone:
                    field_name = self.add_prefix(choice_name)
                    legacy_value = self.data.get(field_name)
                    if legacy_value in {instant.isoformat() for instant in occurrences}:
                        self.data[field_name] = f"{self.time_zone.key} {legacy_value}"
                self.fields[choice_name] = forms.ChoiceField(
                    label=label,
                    choices=[
                        (value, _occurrence_label(position, instant, self.time_zone))
                        for position, (value, instant) in zip(
                            ("First", "Second"), values.items(), strict=True
                        )
                    ],
                    widget=forms.RadioSelect,
                    help_text=(
                        f"This local time occurs twice in {self.time_zone.key}. "
                        "Select the actual occurrence."
                    ),
                    error_messages={
                        "required": "Choose an occurrence for the time shown.",
                        "invalid_choice": "Choose an occurrence for the time shown.",
                    },
                )
        self.order_fields(self.field_order)

    @property
    def collection_fields(self):
        """The visible fields of the collection itself, before the optional field data."""
        return [field for field in self.visible_fields() if field.name not in FIELD_DATA_NAMES]

    @property
    def field_data_groups(self):
        """Each reading or step as (legend, help text, its visible fields, its time fields)."""
        return [
            (
                legend,
                help_text,
                [self[name] for name in names if name in self.fields],
                [
                    {
                        "name": name,
                        "label": field_readings.STEP_LABELS[step],
                        "rule": field_readings.rule_text(step),
                        "rule_composite": field_readings.rule_text(step, "composite"),
                        "grab_only": step == field_readings.PRESERVATION,
                    }
                    for name in times
                    if field_readings.watched(step := field_readings.TIME_STEPS[name], "grab")
                ],
            )
            for legend, help_text, names, times in FIELD_DATA_GROUPS
        ]

    @property
    def field_data_open(self):
        """Open the optional section when it holds input or an error."""
        if any(name in self.errors for name in FIELD_DATA_NAMES):
            return True
        if not self.is_bound:
            return False
        return any(
            self.data.get(self.add_prefix(name))
            for name in FIELD_DATA_NAMES
            if name not in field_readings_unit_names()
        )

    def clean_device_position(self):
        name = self.add_prefix(field_position.FIELD_NAME)
        if hasattr(self.data, "getlist") and len(self.data.getlist(name)) > 1:
            raise forms.ValidationError("Capture the position again or clear it.")
        return field_position.read_device_position(self.cleaned_data[field_position.FIELD_NAME])

    def clean(self):
        data = super().clean()
        # Validated separately as optional audit metadata, outside receipt equality.
        data.pop(field_collection_clock.FIELD_NAME, None)
        # Report stale drafts alongside inline errors. Valid entries are checked under the
        # submission lock, where a concurrent first delivery can also be recognized.
        if (
            self.errors
            and not self.original
            and (revision := data.get("expected_revision")) is not None
        ):
            try:
                field_devices.check_collection_revision(
                    self.device, self.sample, revision, data.get("delivery_id")
                )
            except forms.ValidationError as exc:
                self.add_error(None, exc)
        for name, occurrences in self._occurrences.items():
            if not occurrences:
                self.add_error(
                    name,
                    "The clock change skipped this local time. "
                    + (
                        "Enter the actual time."
                        if name in field_readings.TIME_FIELDS
                        else "Enter the actual collection time."
                    ),
                )
            elif len(occurrences) == 1:
                value, instant = next(iter(occurrences.items()))
                submitted = self.data.get(self.add_prefix(f"{name}_occurrence"))
                if (
                    submitted
                    and submitted != value
                    and not (self._legacy_zone and submitted == instant.isoformat())
                ):
                    self.add_error(
                        name,
                        "The selected occurrence no longer matches this local time. "
                        "Review the date, time and time zone.",
                    )
                else:
                    data[name] = instant
            elif selected := data.pop(f"{name}_occurrence", None):
                data[name] = occurrences[selected]
        self._clean_field_data(data)
        if self._legacy_zone:
            data["time_zone"] = None
        return data

    def _clean_field_data(self, data):
        """Gather the readings and steps into one value, naming the field of each problem."""
        raw = {name: data.pop(name, None) for name in FIELD_DATA_NAMES}
        for name in FIELD_DATA_NAMES:
            data.pop(f"{name}_occurrence", None)
        times = [raw[name] for name in field_readings.TIME_FIELDS]
        if any(name in self.errors for name in FIELD_DATA_NAMES) or any(
            value is not None and timezone.is_naive(value) for value in times
        ):
            return  # Fix the time or occurrence first. The rest is checked with the next try.
        readings = []
        for parameter in field_readings.PARAMETERS:
            row = {
                part: raw[field_readings.reading_field(parameter.key, part)]
                for part in ("value", "unit", "measured_at", "instrument")
            }
            if (
                field_readings.prepare_text(row["value"])
                or row["measured_at"]
                or field_readings.prepare_text(row["instrument"])
            ):
                readings.append({"parameter": parameter.key, **row})
        steps = {
            "filtered_at": raw["preservation_filtered_at"],
            "preservative_added_at": raw["preservation_added_at"],
            "preservative": raw["preservation_added"],
        }
        try:
            data["field_data"] = field_readings.canonical(
                {"readings": readings, "preservation": steps if any(steps.values()) else None}
            )
        except forms.ValidationError as exc:
            for name, messages in exc.message_dict.items():
                self.add_error(name if name in self.fields else None, messages)


class FieldNewCollectionForm(StyledForm, forms.Form):
    """An unplanned sample started on a registered browser, possibly without a connection.

    Unbound, it renders the project, test and container choices the portal offers for a new
    sample; the browser keeps the entries. Bound to a sent entry, it checks them as the portal
    checks a declared sample. A retry of a recorded delivery (`retry=True`) is read for
    comparison only, so a test retired since the first delivery still reads as the same entry.
    """

    delivery_id = forms.UUIDField(widget=forms.HiddenInput(attrs={"data-vr-new-uuid": ""}))
    use_field_labels = forms.BooleanField(
        required=False,
        label="Use preprinted field labels",
        help_text=(
            "Use an unused FLD label from your laboratory for every bottle. "
            "Leave this off for handwritten labels."
        ),
    )
    client_sample_id = forms.CharField(
        label="Your sample ID",
        max_length=SubmissionSample._meta.get_field("client_sample_id").max_length,
        help_text="The ID you write on the bottle labels.",
    )
    sample_type = forms.ChoiceField(
        label="Field designation",
        choices=SubmissionSample._meta.get_field("sample_type").choices,
        initial=SubmissionSample._meta.get_field("sample_type").default,
        help_text="Mark field blanks, trip blanks and field duplicates.",
    )
    collection_type = forms.ChoiceField(
        label="Collection type",
        choices=SubmissionSample._meta.get_field("collection_type").choices,
        initial=SubmissionSample._meta.get_field("collection_type").default,
    )
    matrix = forms.ChoiceField(
        choices=[("", "Choose a matrix"), *SubmissionSample._meta.get_field("matrix").choices]
    )
    source_type = forms.ChoiceField(
        required=False,
        label="Sample source",
        choices=[("", "Not stated"), *Sample.source_choices()],
        help_text="What was sampled. It must belong to the matrix.",
    )
    time_zone = forms.ChoiceField(
        label="Collection time zone",
        help_text="Choose the time zone where you collected the sample. Search by city or region.",
        error_messages={"invalid_choice": "Choose a time zone from the list."},
    )
    collection_started_at = CollectionLocalTimeField(
        required=False,
        label="Collection started at",
        widget=DATETIME,
        help_text="Composite samples only.",
    )
    collected_at = CollectionLocalTimeField(
        label="Collected at",
        widget=DATETIME,
        help_text="For a composite, enter when collection ended.",
    )
    collector_name = forms.CharField(
        label="Collector",
        max_length=SubmissionSample._meta.get_field("collector_name").max_length,
    )
    collection_location = forms.CharField(
        max_length=SubmissionSample._meta.get_field("collection_location").max_length,
        help_text="Name the place, for example Outfall 001 sampling port.",
    )
    tests = RequestedTestsField(
        label="Intended tests",
        queryset=TestDefinition.objects.none(),
        help_text="Choose tests for the sample matrix. The laboratory confirms them at receipt.",
        error_messages={
            "invalid_choice": "A chosen test is no longer offered by the laboratory.",
            "invalid_pk_value": "A chosen test is no longer offered by the laboratory.",
        },
    )

    def __init__(self, *args, retry=False, **kwargs):
        super().__init__(*args, **kwargs)
        # The portal's own sample form decides which tests a client can request.
        offered = SubmissionSampleForm.base_fields["tests"].queryset.all()
        self.fields["tests"].queryset = (
            TestDefinition.objects.select_related("method", "analyte") if retry else offered
        )
        self.retry = retry
        lab_zone = timezone.get_default_timezone().key
        self.fields["time_zone"].choices = collection_time_zone_choices(lab_zone)
        self.fields["time_zone"].initial = lab_zone
        for name in ("collection_started_at", "collected_at"):
            self.fields[name].widget.attrs["data-vr-time-zone-field"] = self.add_prefix("time_zone")
        self.containers = SubmissionContainerFormSet(
            self.data if self.is_bound else None, prefix="containers"
        )

    @property
    def occurrence_template(self):
        return occurrence_template()

    @property
    def field_label_template(self):
        """One blank input per bottle. Delivery reads all values in bottle order."""
        template = forms.Form()
        template.fields["field_labels"] = forms.CharField(
            required=False,
            widget=forms.TextInput(
                attrs={
                    "class": "form-control",
                    "autocomplete": "off",
                    "autocapitalize": "characters",
                    "spellcheck": "false",
                    "placeholder": "FLD-000001-001",
                }
            ),
        )
        return template["field_labels"]

    def is_valid(self):
        containers_valid = self.containers.is_valid()
        return super().is_valid() and containers_valid

    def _instant(self, name, wall_time, zone):
        """The instant a site wall time names, with the occurrence the sampler chose."""
        occurrences = {
            f"{zone.key} {instant.isoformat()}": instant
            for instant in _local_occurrences(wall_time, zone)
        }
        chosen = self.data.get(self.add_prefix(f"{name}_occurrence")) or ""
        if not occurrences:
            self.add_error(
                name, "The clock change skipped this local time. Enter the actual collection time."
            )
        elif len(occurrences) == 1 and chosen and chosen not in occurrences:
            self.add_error(
                name,
                "The selected occurrence no longer matches this local time. "
                "Review the date, time and time zone.",
            )
        elif len(occurrences) == 1:
            return next(iter(occurrences.values()))
        elif chosen in occurrences:
            return occurrences[chosen]
        else:
            self.add_error(
                name,
                f"This local time occurs twice in {zone.key}. Choose the actual occurrence.",
            )
        return None

    def clean(self):
        data = super().clean()
        if self.containers.is_bound and not self.containers.is_valid():
            problems = [
                message
                for row in self.containers.errors
                for messages in row.values()
                for message in messages
            ]
            problems += list(self.containers.non_form_errors())
            self.add_error(None, f"Containers: {' '.join(dict.fromkeys(problems))}")
        zone_key = data.get("time_zone")
        zone = ZoneInfo(zone_key) if zone_key else None
        composite = data.get("collection_type") == "composite"
        if not composite:
            data["collection_started_at"] = None
        for name in ("collection_started_at", "collected_at"):
            if zone is not None and data.get(name) is not None:
                data[name] = self._instant(name, data[name], zone)
            elif data.get(name) is not None:
                data[name] = None
        start, end = data.get("collection_started_at"), data.get("collected_at")
        if composite and "collection_started_at" not in self.errors and start is None and zone:
            self.add_error(
                "collection_started_at", "Composite samples need a collection start time."
            )
        if end is not None and end > timezone.now():
            self.add_error("collected_at", "Collection time cannot be in the future.")
        if start is not None and end is not None and start > end:
            self.add_error("collection_started_at", "Start must not be after the end time.")
        matrix = data.get("matrix")
        if matrix and not Sample.source_matches(matrix, data.get("source_type", "")):
            self.add_error(
                "source_type", f"This source does not belong to {Sample.Matrix(matrix).label}."
            )
        if matrix and data.get("tests"):
            wrong = [test for test in data["tests"] if test.matrix != matrix]
            if wrong:
                labels = "; ".join(test_label(test) for test in wrong)
                self.add_error(
                    "tests", f"These tests do not match {Sample.Matrix(matrix).label}: {labels}."
                )
        return data

    def entry(self):
        """The cleaned entry as the services take it: the sample, its times and containers."""
        data = self.cleaned_data
        return {
            "client_sample_id": data["client_sample_id"],
            "sample_type": data["sample_type"],
            "collection_type": data["collection_type"],
            "matrix": data["matrix"],
            "source_type": data["source_type"],
            "time_zone": data["time_zone"],
            "collection_started_at": data["collection_started_at"],
            "collected_at": data["collected_at"],
            "collector_name": data["collector_name"],
            "collection_location": data["collection_location"],
            "tests": list(data["tests"]),
            "containers": self.containers.rows(),
        }
