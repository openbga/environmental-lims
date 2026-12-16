"""Bottle references for a submission. A planned label is not a lab accession number."""

from django.core.exceptions import ValidationError
from django.db.models import Prefetch

from catalog.templatetags.catalog_extras import plain_decimal
from receipt.kit_models import kit_number
from receipt.labels import Label

from .models import FieldLabelClaim, Submission, SubmissionBottle

# Read the assigned kit bottles and their packed lines in one query when many samples are read.
KIT_PREFETCH = Prefetch(
    "kit_bottles", queryset=SubmissionBottle.objects.select_related("kit_bottle__line")
)


def _short(text, limit):
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _collected(sample):
    if sample.collected_at:
        return f"{sample.collected_at:%Y-%m-%d} (client-declared)"
    if sample.planned_collection_on:
        return f"not yet, planned {sample.planned_collection_on:%Y-%m-%d}"
    return "not yet"


def kit_links(sample):
    """The sample's assigned kit bottles in kit order. Callers that read many samples prefetch
    KIT_PREFETCH; one sample is read with a single join."""
    if "kit_bottles" in getattr(sample, "_prefetched_objects_cache", {}):
        return list(sample.kit_bottles.all())
    return list(sample.kit_bottles.select_related("kit_bottle__line"))


def sample_bottle_facts(sample):
    """The packed bottle a kit sample's containers are (the kit line as packed), or None. The
    values are the kit's own, never the current catalog's."""
    for link in kit_links(sample):
        line = link.kit_bottle.line
        return {
            "code": line.bottle_code,
            "name": line.bottle_name,
            "container_type": line.container_type,
            "preservative": line.preservative,
            "nominal_volume": plain_decimal(line.nominal_volume),
            "volume_unit": line.volume_unit,
        }
    return None


def sample_kit_number(sample):
    """The number of the kit a sample's bottles came from, or an empty string."""
    for link in kit_links(sample):
        return kit_number(link.kit_bottle.kit_id)
    return ""


def container_display(description, bottle):
    """How a declared container reads on any page, sheet or plan. When the container came from a
    kit the whole text is built from the packed bottle facts (volume, unit and container type) and
    never from the stored description, so a description that already starts with the volume
    cannot show it twice. Any other container reads as declared. Never shortened; only a label
    shortens."""
    if not bottle:
        return description
    return f"{bottle['nominal_volume']} {bottle['volume_unit']} {bottle['container_type']}"


def field_codes(submission_id):
    """Read every assigned field label on the shipment in original bottle order."""
    claims = (
        FieldLabelClaim.objects.filter(
            collection__object_type=Submission._meta.label_lower,
            collection__object_id=str(submission_id),
            collection__action="submission.sample_collected",
        )
        .select_related("sheet", "collection")
        .only("sheet__quantity", "collection__after", "sequence", "position")
        .order_by("position")
    )
    result = {}
    for claim in claims:
        codes = result.setdefault(claim.collection.after["sample_id"], [])
        if claim.position != len(codes) + 1:
            raise ValueError("Incomplete field bottle assignment.")
        codes.append(claim.sheet.bottle_code(claim.sequence))
    return result


def ordered_containers(sample):
    """Keep each bottle in declaration order even when container rows were prefetched."""
    return sorted(sample.containers.all(), key=lambda container: container.pk)


def planned_bottle_groups(sample, *, assigned=None):
    """Yield each container group with its bottle numbers and codes for the current plan.

    Retain preprinted field labels or packed kit codes, otherwise generate plan references."""
    if assigned is None:
        assigned = field_codes(sample.submission_id)
    bound = assigned.get(sample.pk) or [link.kit_bottle.code for link in kit_links(sample)]
    containers = ordered_containers(sample)
    if bound and len(bound) != sum(container.quantity for container in containers):
        raise ValueError(f"Sample {sample.pk} holds a different number of containers than bottles.")
    first = 1
    for container in containers:
        end = first + container.quantity
        numbers = range(first, end)
        if bound:
            codes = bound[first - 1 : end - 1]
        else:
            codes = [f"PLN-{sample.submission_id}-{sample.pk}-{number:02d}" for number in numbers]
        yield container, list(zip(numbers, codes, strict=True))
        first = end


def planned_labels(submission, *, draft_revision=None):
    """One label per declared container, in sample order."""
    labels = []
    samples = (
        submission.samples.only(
            "submission_id", "client_sample_id", "collected_at", "planned_collection_on"
        )
        .prefetch_related("containers", KIT_PREFETCH)
        .order_by("position", "pk")
    )
    assigned = field_codes(submission.pk)
    for sample in samples:
        total = sample.container_total
        field_copy = sample.pk in assigned
        heading = "FIELD COPY" if field_copy else "PLANNED"
        notice = "Same bottle only, no lab ID" if field_copy else "Not received, not a lab ID"
        kit = sample_kit_number(sample)
        facts = sample_bottle_facts(sample)
        for container, bottles in planned_bottle_groups(sample, assigned=assigned):
            # A label has a fixed size. A kit container's type comes from the packed bottle facts
            # and is the only thing shortened; the packed volume and unit stay whole on a line of
            # their own that wraps within the label.
            detail = _short(facts["container_type"] if facts else container.description, 40)
            if container.preservation:
                detail += f" · {_short(container.preservation, 40)}"
            for number, code in bottles:
                labels.append(
                    Label(
                        code=code,
                        heading=f"{heading} · {submission.number} · bottle {number} of {total}",
                        sample_id=_short(sample.client_sample_id, 60),
                        detail=f"{notice} · {detail}",
                        collected=_collected(sample),
                        draft_revision=None if field_copy else draft_revision,
                        extra=f"From kit {kit}" if kit else "",
                        volume=f"{facts['nominal_volume']} {facts['volume_unit']}" if facts else "",
                    )
                )
    if not labels:
        raise ValidationError("This submission declares no containers to label.")
    return labels
