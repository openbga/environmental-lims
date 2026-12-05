"""Planned bottle labels for a client submission. They say PLANNED and carry their own PLN- code:
no lab accession number and no claim that anything was received, collected or preserved."""

from django.core.exceptions import ValidationError

from receipt.labels import Label


def _short(text, limit):
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _collected(sample):
    if sample.collected_at:
        return f"{sample.collected_at:%Y-%m-%d} (client-declared)"
    if sample.planned_collection_on:
        return f"not yet, planned {sample.planned_collection_on:%Y-%m-%d}"
    return "not yet"


def planned_bottle_groups(sample):
    """Yield each container group with its bottle numbers and codes for the current plan."""
    first = 1
    for container in sorted(sample.containers.all(), key=lambda container: container.pk):
        end = first + container.quantity
        yield (
            container,
            [
                (number, f"PLN-{sample.submission_id}-{sample.pk}-{number:02d}")
                for number in range(first, end)
            ],
        )
        first = end


def planned_labels(submission, *, draft_revision=None):
    """One label per declared container, in sample order."""
    labels = []
    samples = (
        submission.samples.only(
            "submission_id", "client_sample_id", "collected_at", "planned_collection_on"
        )
        .prefetch_related("containers")
        .order_by("position", "pk")
    )
    for sample in samples:
        total = sample.container_total
        for container, bottles in planned_bottle_groups(sample):
            detail = _short(container.description, 40)
            if container.preservation:
                detail += f" · {_short(container.preservation, 40)}"
            for number, code in bottles:
                labels.append(
                    Label(
                        code=code,
                        heading=f"PLANNED · {submission.number} · bottle {number} of {total}",
                        sample_id=_short(sample.client_sample_id, 60),
                        detail=f"Not received, not a lab ID · {detail}",
                        collected=_collected(sample),
                        draft_revision=draft_revision,
                    )
                )
    if not labels:
        raise ValidationError("This submission declares no containers to label.")
    return labels
