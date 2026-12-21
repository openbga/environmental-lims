"""Kit templates and packed kits.

A template says what a kit for one project contains: bottle types from the laboratory's bottle
catalog, how many of each, and the tests each line is for. Packing copies a template into a kit
that never changes afterwards: the kit holds its own copy of every bottle specification and test,
so later changes to the template or the catalog do not alter what was packed. Kits and their
lines and planned bottle codes are append-only in PostgreSQL.
"""

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models.functions import Lower

from core.workspaces import LabRecord

from .models import Project

MAX_LINE_QUANTITY = 50
MAX_KIT_BOTTLES = 200  # the most labels one print job takes (receipt.labels.MAX_LABELS)
KIT_CODE_PREFIX = "KIT-"


def kit_number(pk):
    """The kit number printed on labels and pages, from the kit's primary key."""
    return f"{KIT_CODE_PREFIX}{pk:06d}"


class KitTemplate(LabRecord):
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="kit_templates")
    name = models.CharField(max_length=120)
    notes = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    # Counts content changes (header or lines); an edit form carries the number it was opened at.
    revision = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                "project",
                Lower("name"),
                name="kit_template_name_unique",
                violation_error_message="This project already has a kit template with this name.",
            )
        ]
        ordering = ["project__name", "name", "pk"]

    def __str__(self):
        return f"{self.project.name} · {self.name}"


class KitTemplateLine(LabRecord):
    template = models.ForeignKey(KitTemplate, on_delete=models.CASCADE, related_name="lines")
    position = models.PositiveSmallIntegerField()
    bottle_type = models.ForeignKey(
        "catalog.BottleType", on_delete=models.PROTECT, related_name="kit_template_lines"
    )
    quantity = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(MAX_LINE_QUANTITY)]
    )
    tests = models.ManyToManyField("catalog.TestDefinition", related_name="kit_template_lines")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["template", "bottle_type"], name="kit_template_line_bottle"
            ),
            models.UniqueConstraint(
                fields=["template", "position"], name="kit_template_line_position"
            ),
            models.CheckConstraint(
                condition=models.Q(quantity__gte=1, quantity__lte=MAX_LINE_QUANTITY),
                name="kit_template_line_quantity",
            ),
        ]
        ordering = ["position"]


class Kit(LabRecord):
    """One packed kit. The identifier is derived from the primary key, so it is unique by
    construction, and the planned bottle codes are built from it."""

    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="kits")
    template = models.ForeignKey(KitTemplate, on_delete=models.PROTECT, related_name="kits")
    # What the template was called and which revision of it was packed.
    template_name = models.CharField(max_length=120)
    template_revision = models.PositiveIntegerField()
    # A reference typed by staff, for example the client's supply order number. Not looked up.
    order_reference = models.CharField(max_length=120, blank=True, db_default="")
    packed_at = models.DateTimeField(auto_now_add=True)
    packed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    # Open while pack_kit writes the lines and codes, sealed in the same transaction before the
    # audit event. PostgreSQL refuses new lines and codes for a sealed kit, refuses to commit an
    # unsealed one, and allows no update to a kit except sealed false -> true.
    sealed = models.BooleanField(default=False, db_default=False)

    class Meta:
        ordering = ["-pk"]

    @property
    def number(self):
        return kit_number(self.pk)

    def __str__(self):
        return self.number


class KitLine(LabRecord):
    """The kit's own copy of one template line: the bottle specification and tests as packed."""

    kit = models.ForeignKey(Kit, on_delete=models.PROTECT, related_name="lines")
    position = models.PositiveSmallIntegerField()
    bottle_type = models.ForeignKey(
        "catalog.BottleType", on_delete=models.PROTECT, related_name="kit_lines"
    )
    bottle_code = models.CharField(max_length=60)
    bottle_name = models.CharField(max_length=160)
    container_type = models.CharField(max_length=160)
    preservative = models.CharField(max_length=200)
    nominal_volume = models.DecimalField(max_digits=20, decimal_places=8)
    volume_unit = models.CharField(max_length=40)
    quantity = models.PositiveSmallIntegerField()
    # [{"id", "analyte", "method_code", "method_version", "matrix", "label"}, ...] as packed.
    tests = models.JSONField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["kit", "position"], name="kit_line_position")
        ]
        ordering = ["position"]

    @property
    def test_labels(self):
        return [test["label"] for test in self.tests]


class KitBottle(LabRecord):
    """One planned bottle label. The code is globally unique and printable as a barcode."""

    kit = models.ForeignKey(Kit, on_delete=models.PROTECT, related_name="bottles")
    line = models.ForeignKey(KitLine, on_delete=models.PROTECT, related_name="bottles")
    sequence = models.PositiveSmallIntegerField()
    code = models.CharField(max_length=40, unique=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["kit", "sequence"], name="kit_bottle_sequence")
        ]
        ordering = ["sequence"]
