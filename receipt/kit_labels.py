"""Printable labels for the planned bottles of a packed kit.

They say PLANNED and carry the kit's own code: no lab accession number, and no claim that the
bottle was received, collected or preserved. Codes are the KitBottle codes."""

from django.core.exceptions import ValidationError

from .labels import Label


def _short(text, limit):
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _volume(line):
    from catalog.templatetags.catalog_extras import plain_decimal

    return f"{plain_decimal(line.nominal_volume)} {line.volume_unit}"


def kit_labels(kit):
    """One label per planned bottle, in kit order."""
    bottles = list(kit.bottles.select_related("line").order_by("sequence"))
    if not bottles:
        raise ValidationError("This kit has no bottles to label.")
    labels = []
    for bottle in bottles:
        line = bottle.line
        detail = (
            f"Not received, not a lab ID · {_short(line.bottle_name, 36)}"
            f" · {_short(line.preservative, 36)}"
        )
        tests = ", ".join(test["analyte"] for test in line.tests)
        labels.append(
            Label(
                code=bottle.code,
                heading=f"PLANNED · {kit.number} · bottle {bottle.sequence} of {len(bottles)}",
                sample_id="",
                detail=detail,
                collected="",
                extra=f"Tests: {_short(tests, 90)}",
                volume=_volume(line),
            )
        )
    return labels
