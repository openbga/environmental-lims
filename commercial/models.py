"""Commercial intake: price lists, versioned quotes and client-submitted chains of custody.

A submission is the client's declared intent. Physical receipt, temperature, condition and custody
stay in `receipt`; `SubmissionSample.sample` is set only when a qualified user receives the sample.
Money is Decimal(USD) end to end; issued quote versions and submitted snapshots are never edited.
"""

import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from catalog.models import TestDefinition
from core.workspaces import LabRecord
from receipt.models import Client, Order, Project, Sample

MONEY = {"max_digits": 12, "decimal_places": 2}
MISSING_TITLE = "Title not recorded"
MISSING_CLIENT = "Client not recorded"
MAX_DISPATCH_PHOTO_BYTES = 10 * 1024 * 1024


class FieldLabelSheet(LabRecord):
    """A batch of single-use bottle numbers issued before any sample exists."""

    request_id = models.UUIDField(unique=True, editable=False)
    client = models.ForeignKey(Client, on_delete=models.PROTECT)
    quantity = models.PositiveSmallIntegerField()
    issued_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    issued_at = models.DateTimeField(auto_now_add=True)

    @property
    def number(self):
        return f"FLD-{self.pk:06d}"

    def bottle_code(self, sequence):
        if not 1 <= sequence <= self.quantity:
            raise ValueError("Bottle number is outside the issued range.")
        return f"{self.number}-{sequence:03d}"

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(quantity__range=(1, 200)), name="field_label_sheet_quantity"
            )
        ]


class FieldLabelClaim(LabRecord):
    """A permanent association with the original collection, even after a return or edit."""

    sheet = models.ForeignKey(FieldLabelSheet, on_delete=models.PROTECT, related_name="claims")
    sequence = models.PositiveSmallIntegerField()
    collection = models.ForeignKey(
        "core.AuditEvent", on_delete=models.PROTECT, related_name="field_labels"
    )
    position = models.PositiveSmallIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["sheet", "sequence"], name="field_label_used_once"),
            models.UniqueConstraint(
                fields=["collection", "position"], name="field_label_bottle_once"
            ),
            models.CheckConstraint(
                condition=models.Q(sequence__range=(1, 200)), name="field_label_sequence"
            ),
            models.CheckConstraint(
                condition=models.Q(position__range=(1, 20)), name="field_label_position"
            ),
        ]


class FieldDevice(LabRecord):
    """A browser registration tied to the account and client at enrollment."""

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="field_devices"
    )
    client = models.ForeignKey(Client, on_delete=models.PROTECT, related_name="field_devices")
    browser_id = models.UUIDField(editable=False)
    name = models.CharField(max_length=80)
    registered_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    revocation_reason = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["workspace_id", "owner", "client", "browser_id"],
                name="field_device_enrollment_unique",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    revoked_at__isnull=True, revoked_by__isnull=True, revocation_reason=""
                )
                | (
                    models.Q(revoked_at__isnull=False, revoked_by__isnull=False)
                    & ~models.Q(revocation_reason="")
                ),
                name="field_device_revocation_attributed",
            ),
        ]

    def __str__(self):
        return self.name


class FieldCollectionDelivery(LabRecord):
    """Link a registered device's delivery identifier to the collection it recorded."""

    device = models.ForeignKey(FieldDevice, on_delete=models.PROTECT)
    delivery_id = models.UUIDField()
    event = models.OneToOneField("core.AuditEvent", on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["device", "delivery_id"], name="field_collection_delivery_unique"
            )
        ]


class DispatchPhotoManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().defer("content")

    def with_content(self):
        return super().get_queryset()


class DispatchPhoto(LabRecord):
    """Original photographic evidence added to a sampler's recorded custody handover."""

    class Kind(models.TextChoices):
        LABEL = "label", "Bottle label"
        SEAL = "seal", "Custody seal"
        COOLER = "cooler", "Cooler"

    dispatch = models.ForeignKey("core.AuditEvent", on_delete=models.PROTECT, related_name="photos")
    device = models.ForeignKey(FieldDevice, on_delete=models.PROTECT)
    kind = models.CharField(max_length=8, choices=Kind)
    content = models.BinaryField()
    content_type = models.CharField(max_length=16)
    size = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    objects = DispatchPhotoManager()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["dispatch", "sha256"], name="dispatch_photo_unique"),
            models.CheckConstraint(
                condition=models.Q(size__gt=0, size__lte=MAX_DISPATCH_PHOTO_BYTES),
                name="dispatch_photo_size",
            ),
        ]


class CollectionPhoto(LabRecord):
    """Original photo sent with a field collection or attached by its sampler afterwards.

    `uploaded_at` is when the photo reached the laboratory, separate from the collection time.
    """

    class Kind(models.TextChoices):
        SAMPLING_POINT = "sampling_point", "Sampling point"
        SAMPLE = "sample", "Sample"
        LABEL = "label", "Bottle label"

    collection = models.ForeignKey(
        "core.AuditEvent", on_delete=models.PROTECT, related_name="collection_photos"
    )
    device = models.ForeignKey(FieldDevice, on_delete=models.PROTECT)
    kind = models.CharField(max_length=16, choices=Kind)
    content = models.BinaryField()
    content_type = models.CharField(max_length=16)
    size = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    objects = DispatchPhotoManager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["collection", "sha256"], name="collection_photo_unique"
            ),
            models.CheckConstraint(
                condition=models.Q(size__gt=0, size__lte=MAX_DISPATCH_PHOTO_BYTES),
                name="collection_photo_size",
            ),
            models.CheckConstraint(
                condition=models.Q(content_type__in=("image/jpeg", "image/png")),
                name="collection_photo_type",
            ),
        ]


class PriceList(LabRecord):
    name = models.CharField(max_length=120)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    revision = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["workspace_id", "name"], name="pricelist_name_per_lab")
        ]
        ordering = ["name"]

    def __str__(self):
        return self.name


class PriceListItem(LabRecord):
    price_list = models.ForeignKey(PriceList, on_delete=models.PROTECT, related_name="items")
    test = models.ForeignKey(TestDefinition, on_delete=models.PROTECT, related_name="prices")
    unit_price = models.DecimalField(**MONEY, help_text="US dollars per sample.")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["price_list", "test"], name="price_list_test"),
            models.CheckConstraint(
                condition=models.Q(unit_price__gte=0), name="price_not_negative"
            ),
        ]


class InvoiceDraft(LabRecord):
    """Billing worksheet and lifecycle of the invoice for one order."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        CANCELLED = "cancelled", "Cancelled"
        ISSUED = "issued", "Issued"
        VOIDED = "voided", "Voided"

    number = models.CharField(max_length=20, unique=True)
    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="invoice_drafts")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.DRAFT)
    revision = models.PositiveIntegerField(default=1)
    price_list = models.ForeignKey(
        PriceList, null=True, blank=True, on_delete=models.PROTECT, related_name="invoice_drafts"
    )
    price_list_name = models.CharField(max_length=120, blank=True)
    price_list_revision = models.PositiveIntegerField(null=True, blank=True)
    quote_version = models.ForeignKey(
        "QuoteVersion",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="invoice_drafts",
    )
    quote_snapshot = models.JSONField(null=True, blank=True)
    order_reference = models.CharField(max_length=120)
    project_name = models.CharField(max_length=160)
    client_name = models.CharField(max_length=160)
    account_code = models.CharField(max_length=40, blank=True)
    billing_contact_name = models.CharField(max_length=160, blank=True)
    billing_email = models.EmailField(blank=True)
    billing_address = models.TextField(blank=True)
    payment_terms = models.CharField(max_length=16, blank=True, choices=Client.PaymentTerms.choices)
    due_date = models.DateField(null=True, blank=True)
    po_number = models.CharField(max_length=60, blank=True)
    total = models.DecimalField(max_digits=14, decimal_places=2)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    cancel_reason = models.TextField(blank=True)

    class Meta:
        ordering = ["-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["order"],
                condition=models.Q(status__in=["draft", "issued"]),
                name="invoice_one_active_per_order",
            ),
            models.CheckConstraint(
                condition=models.Q(total__gte=0), name="invoice_total_nonnegative"
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        price_list__isnull=False,
                        price_list_revision__isnull=False,
                        quote_version__isnull=True,
                        quote_snapshot__isnull=True,
                    )
                    | models.Q(
                        price_list__isnull=True,
                        price_list_revision__isnull=True,
                        price_list_name="",
                        quote_version__isnull=False,
                        quote_snapshot__isnull=False,
                    )
                ),
                name="invoice_pricing_source",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    status__in=["draft", "issued"],
                    cancelled_at__isnull=True,
                    cancelled_by__isnull=True,
                    cancel_reason="",
                )
                | (
                    models.Q(
                        status__in=["cancelled", "voided"],
                        cancelled_at__isnull=False,
                        cancelled_by__isnull=False,
                    )
                    & ~models.Q(cancel_reason="")
                ),
                name="invoice_cancel_attributed",
            ),
        ]

    def __str__(self):
        return self.number


class IssuedInvoice(LabRecord):
    """Frozen bill and the original PDF served on every download, including after a void."""

    draft = models.OneToOneField(
        InvoiceDraft, on_delete=models.PROTECT, related_name="issued_invoice"
    )
    number = models.CharField(max_length=24, unique=True)
    issued_at = models.DateTimeField()
    issued_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    snapshot = models.JSONField()
    pdf = models.BinaryField()
    sha256 = models.CharField(max_length=64)

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Issued invoices cannot be changed.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Issued invoices cannot be deleted.")


class InvoiceDraftLine(LabRecord):
    class Kind(models.TextChoices):
        TEST = "test", "Test"
        FEE = "fee", "Fee"
        ADJUSTMENT = "adjustment", "Discount"
        TAX = "tax", "Tax"

    draft = models.ForeignKey(InvoiceDraft, on_delete=models.PROTECT, related_name="lines")
    position = models.PositiveSmallIntegerField()
    kind = models.CharField(
        max_length=12, choices=Kind.choices, default=Kind.TEST, db_default="test"
    )
    # A requested test can later be withdrawn. Its original identity and labels stay here.
    source_requested_test_id = models.PositiveBigIntegerField(null=True, blank=True)
    source_quote_line = models.ForeignKey(
        "QuoteLine",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="invoice_draft_lines",
    )
    sample = models.ForeignKey(
        Sample, null=True, blank=True, on_delete=models.PROTECT, related_name="invoice_draft_lines"
    )
    definition = models.ForeignKey(
        TestDefinition,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="invoice_draft_lines",
    )
    lab_id = models.CharField(max_length=32, blank=True)
    client_sample_id = models.CharField(max_length=120, blank=True)
    sample_disposition = models.CharField(
        max_length=20, choices=Sample.Disposition.choices, blank=True
    )
    test_description = models.CharField(max_length=400, blank=True)
    method_code = models.CharField(max_length=60, blank=True)
    method_version = models.CharField(max_length=40, blank=True)
    matrix = models.CharField(max_length=20, choices=Sample.Matrix.choices, blank=True)
    unit = models.CharField(max_length=40, blank=True)
    description = models.CharField(max_length=400)
    quantity = models.PositiveIntegerField(default=1)
    unit_price = models.DecimalField(**MONEY)
    amount = models.DecimalField(max_digits=14, decimal_places=2)

    class Meta:
        ordering = ["draft_id", "position", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["draft", "source_requested_test_id"], name="invoice_source_test_unique"
            ),
            models.UniqueConstraint(fields=["draft", "position"], name="invoice_line_position"),
            models.CheckConstraint(
                condition=models.Q(quantity__gte=1, quantity__lte=2147483647),
                name="invoice_line_values",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        kind="test",
                        source_requested_test_id__isnull=False,
                        sample__isnull=False,
                        definition__isnull=False,
                        unit_price__gte=0,
                    )
                    | (
                        models.Q(
                            source_requested_test_id__isnull=True,
                            sample__isnull=True,
                            definition__isnull=True,
                            lab_id="",
                            client_sample_id="",
                            sample_disposition="",
                            test_description="",
                            method_code="",
                            method_version="",
                            matrix="",
                            unit="",
                        )
                        & (
                            models.Q(kind="fee", unit_price__gte=0)
                            | models.Q(kind="adjustment", unit_price__lte=0)
                            | models.Q(
                                kind="tax",
                                unit_price__gte=0,
                                quantity=1,
                                source_quote_line__isnull=True,
                            )
                        )
                    )
                ),
                name="invoice_line_kind_source",
            ),
            models.CheckConstraint(
                condition=models.Q(amount=models.F("quantity") * models.F("unit_price")),
                name="invoice_line_amount",
            ),
        ]


class Quote(LabRecord):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        ISSUED = "issued", "Issued"
        REVISING = "revising", "Being revised"
        ACCEPTED = "accepted", "Accepted"
        DECLINED = "declined", "Declined"
        WITHDRAWN = "withdrawn", "Withdrawn"

    number = models.CharField(max_length=20, unique=True, blank=True)
    token = models.UUIDField(null=True, unique=True, editable=False)
    client = models.ForeignKey(Client, on_delete=models.PROTECT, related_name="quotes")
    project = models.ForeignKey(
        Project, null=True, blank=True, on_delete=models.PROTECT, related_name="quotes"
    )
    title = models.CharField(max_length=160)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.DRAFT)
    revision = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    # Client decision on one issued version.
    decision_version = models.PositiveSmallIntegerField(null=True, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    decision_note = models.TextField(blank=True)
    client_reference = models.CharField(max_length=120, blank=True)

    class Meta:
        ordering = ["-pk"]

    def __str__(self):
        return self.number


class QuoteVersion(LabRecord):
    quote = models.ForeignKey(Quote, on_delete=models.PROTECT, related_name="versions")
    number = models.PositiveSmallIntegerField()
    price_list = models.ForeignKey(PriceList, null=True, blank=True, on_delete=models.PROTECT)
    valid_until = models.DateField(null=True, blank=True)
    turnaround_days = models.PositiveSmallIntegerField(
        null=True, blank=True, help_text="Standard turnaround in business days from lab receipt."
    )
    scope_notes = models.TextField(blank=True)
    terms = models.TextField(blank=True)
    total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    # Presentation frozen at issue time (blank on drafts). An issued version never falls back to
    # the live quote, client or project; an empty project_name means the quote had no project.
    title = models.CharField(max_length=160, blank=True)
    client_name = models.CharField(max_length=160, blank=True)
    project_name = models.CharField(max_length=160, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    issued_at = models.DateTimeField(null=True, blank=True)
    issued_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )

    class Meta:
        ordering = ["quote_id", "number"]
        constraints = [
            models.UniqueConstraint(fields=["quote", "number"], name="quote_version_number"),
            models.CheckConstraint(
                condition=models.Q(issued_at__isnull=True, issued_by__isnull=True)
                | models.Q(issued_at__isnull=False, issued_by__isnull=False),
                name="quote_issue_actor_time",
            ),
            models.CheckConstraint(
                condition=models.Q(total__gte=0), name="quote_total_not_negative"
            ),
        ]

    @property
    def is_issued(self):
        return self.issued_at is not None

    # Issued versions present only what was frozen at issue; a draft shows the live quote so
    # staff see what they are editing. A project is optional, so a frozen empty project is valid.
    @property
    def presented_title(self):
        if self.is_issued:
            return self.title or MISSING_TITLE
        return self.quote.title

    @property
    def presented_client(self):
        if self.is_issued:
            return self.client_name or MISSING_CLIENT
        return self.quote.client.name

    @property
    def presented_project(self):
        if self.is_issued:
            return self.project_name
        return self.quote.project.name if self.quote.project_id else ""


class QuoteLine(LabRecord):
    class Kind(models.TextChoices):
        TEST = "test", "Test"
        FEE = "fee", "Fee"
        ADJUSTMENT = "adjustment", "Discount / adjustment"

    version = models.ForeignKey(QuoteVersion, on_delete=models.PROTECT, related_name="lines")
    position = models.PositiveSmallIntegerField(default=0)
    kind = models.CharField(max_length=12, choices=Kind.choices)
    test = models.ForeignKey(
        TestDefinition, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    description = models.CharField(max_length=240)
    quantity = models.PositiveIntegerField(default=1)
    unit_price = models.DecimalField(**MONEY)
    amount = models.DecimalField(max_digits=14, decimal_places=2)

    class Meta:
        ordering = ["version_id", "position", "pk"]
        constraints = [
            models.CheckConstraint(condition=models.Q(quantity__gte=1), name="quote_line_quantity"),
            models.CheckConstraint(
                condition=models.Q(amount=models.F("quantity") * models.F("unit_price")),
                name="quote_line_amount",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(kind="test", test__isnull=False, unit_price__gte=0)
                    | models.Q(kind="fee", unit_price__gte=0)
                    | models.Q(kind="adjustment", unit_price__lte=0)
                ),
                name="quote_line_kind_price",
            ),
        ]


class Submission(LabRecord):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        SUBMITTED = "submitted", "Submitted"
        RETURNED = "returned", "Returned for changes"
        ACCEPTED = "accepted", "Accepted"
        CANCELLED = "cancelled", "Cancelled"

    number = models.CharField(max_length=20, unique=True, blank=True)
    token = models.UUIDField(null=True, unique=True, editable=False)
    client = models.ForeignKey(Client, on_delete=models.PROTECT, related_name="submissions")
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="submissions")
    quote = models.ForeignKey(
        Quote, null=True, blank=True, on_delete=models.PROTECT, related_name="submissions"
    )
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.DRAFT)
    revision = models.PositiveIntegerField(default=1)
    coc_reference = models.CharField(max_length=120, verbose_name="Chain of custody reference")
    expected_arrival = models.DateField(null=True, blank=True)
    carrier = models.CharField(max_length=160, blank=True, verbose_name="Carrier / tracking")
    cooler_count = models.PositiveSmallIntegerField(null=True, blank=True)
    declared_seal_numbers = models.CharField(max_length=500, blank=True, default="", db_default="")
    contact_name = models.CharField(max_length=160, blank=True)
    contact_phone = models.CharField(max_length=40, blank=True)
    special_instructions = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    order = models.OneToOneField(
        Order, null=True, blank=True, on_delete=models.PROTECT, related_name="submission"
    )

    class Meta:
        ordering = ["-pk"]

    def __str__(self):
        return self.number


class SubmissionSample(LabRecord):
    submission = models.ForeignKey(Submission, on_delete=models.PROTECT, related_name="samples")
    position = models.PositiveSmallIntegerField(default=0)
    client_sample_id = models.CharField(max_length=120)
    matrix = models.CharField(max_length=20, choices=Sample.Matrix.choices)
    # Declared by the client with the same lists the laboratory records at receipt.
    source_type = models.CharField(
        "Sample source", max_length=20, blank=True, db_default="", choices=Sample.Source.choices
    )
    sample_type = models.CharField(
        max_length=20,
        choices=Sample.SampleType.choices,
        default=Sample.SampleType.SAMPLE,
        db_default=Sample.SampleType.SAMPLE,
    )
    collection_type = models.CharField(
        max_length=20, choices=[("grab", "Grab"), ("composite", "Composite")], default="grab"
    )
    collection_started_at = models.DateTimeField(null=True, blank=True)
    # Blank collected_at means "not collected yet": the client is preparing bottles. Only a real
    # collection is ever recorded here; a plan goes in planned_collection_on.
    collected_at = models.DateTimeField(
        null=True, blank=True, help_text="Collection time, or composite collection end."
    )
    planned_collection_on = models.DateField(
        null=True, blank=True, help_text="Expected collection date, while not yet collected."
    )
    collector_name = models.CharField(max_length=160)
    collection_location = models.CharField(max_length=200)
    field_notes = models.TextField(blank=True)
    tests = models.ManyToManyField(TestDefinition, related_name="+")
    # Set only when the laboratory physically receives this sample.
    sample = models.OneToOneField(
        Sample, null=True, blank=True, on_delete=models.PROTECT, related_name="submission_sample"
    )

    class Meta:
        ordering = ["submission_id", "position", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["submission", "client_sample_id"], name="submission_client_sample_id"
            ),
            models.CheckConstraint(
                condition=models.Q(collection_started_at__isnull=True)
                | models.Q(
                    collected_at__isnull=False,
                    collection_started_at__lte=models.F("collected_at"),
                ),
                name="submission_collection_order",
            ),
        ]

    @property
    def is_collected(self):
        return self.collected_at is not None

    @property
    def container_total(self):
        return sum(c.quantity for c in self.containers.all())


class SubmissionContainer(LabRecord):
    sample = models.ForeignKey(
        SubmissionSample, on_delete=models.CASCADE, related_name="containers"
    )
    description = models.CharField(max_length=160, help_text="For example 1 L amber glass.")
    preservation = models.CharField(max_length=200, blank=True)
    quantity = models.PositiveSmallIntegerField(default=1)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(quantity__gte=1, quantity__lte=20), name="container_quantity"
            )
        ]


class SubmissionKit(LabRecord):
    """The packed kit a draft chain of custody was started from. A kit has at most one: the row
    goes when the draft is discarded, which frees the kit, and stays for every other outcome."""

    submission = models.OneToOneField(Submission, on_delete=models.CASCADE, related_name="kit_link")
    kit = models.OneToOneField("receipt.Kit", on_delete=models.PROTECT, related_name="custody_link")
    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    started_at = models.DateTimeField(auto_now_add=True)


class SubmissionBottle(LabRecord):
    """One packed bottle assigned to a planned sample. Its code is that bottle's planned code, in
    the order of `position`, spread across the sample's containers by their quantities."""

    sample = models.ForeignKey(
        SubmissionSample, on_delete=models.CASCADE, related_name="kit_bottles"
    )
    kit_bottle = models.OneToOneField(
        "receipt.KitBottle", on_delete=models.PROTECT, related_name="custody_bottle"
    )
    position = models.PositiveSmallIntegerField()

    class Meta:
        ordering = ["sample_id", "position"]
        constraints = [
            models.UniqueConstraint(
                fields=["sample", "position"], name="submission_bottle_position"
            )
        ]


class SubmissionSnapshot(LabRecord):
    """Exactly what the client submitted, frozen, with the laboratory's decision on it."""

    class Outcome(models.TextChoices):
        PENDING = "", "Awaiting review"
        RETURNED = "returned", "Returned"
        ACCEPTED = "accepted", "Accepted"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    submission = models.ForeignKey(Submission, on_delete=models.PROTECT, related_name="snapshots")
    number = models.PositiveSmallIntegerField()
    submitted_at = models.DateTimeField()
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    data = models.JSONField()
    outcome = models.CharField(max_length=12, choices=Outcome.choices, blank=True, default="")
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    decision_note = models.TextField(blank=True)

    class Meta:
        ordering = ["submission_id", "number"]
        constraints = [
            models.UniqueConstraint(fields=["submission", "number"], name="submission_snapshot_no")
        ]

    @property
    def field_copies(self):
        return self.field_custody_files.only("pk", "snapshot_id", "created_at", "action_count")


class FieldCustodyFile(LabRecord):
    """An accepted declaration with the client-visible handovers recorded at download."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    snapshot = models.ForeignKey(
        SubmissionSnapshot, on_delete=models.PROTECT, related_name="field_custody_files"
    )
    action_count = models.PositiveIntegerField()
    event_ids = models.JSONField()
    content = models.BinaryField()
    sha256 = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-action_count"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(action_count__gte=1), name="field_record_actions"
            ),
            models.UniqueConstraint(
                fields=["snapshot", "action_count"], name="field_record_version"
            ),
        ]


class CustodySheetFile(LabRecord):
    """The first paper custody PDF prepared for download for a submitted version."""

    snapshot = models.OneToOneField(
        SubmissionSnapshot,
        on_delete=models.PROTECT,
        primary_key=True,
        related_name="custody_sheet_file",
    )
    content = models.BinaryField()
    sha256 = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
