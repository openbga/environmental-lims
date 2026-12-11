from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation

from django import template

from commercial import labels

register = template.Library()


@register.filter
def handover_device_time(observation):
    """Display a saved handover in the UTC offset the device reported at capture."""
    instant = datetime.fromisoformat(observation["handed_over_at"])
    local = instant.astimezone(timezone(timedelta(minutes=observation["offset_minutes"])))
    wall_time = local.replace(tzinfo=None).isoformat(" ", timespec="milliseconds")
    return f"{wall_time} {local.tzname()}"


@register.filter
def container_display(container):
    """A declared container (a dict of the submitted version or plan) as it reads on a page or
    sheet: the packed volume and unit, when it came from a kit, then the full container type."""
    return labels.container_display(container.get("description", ""), container.get("bottle"))


@register.filter
def usd(value):
    """Exact US-dollar text from a Decimal: 1234.5 -> $1,234.50, -5 -> -$5.00. Never a float."""
    if value is None or value == "":
        return "—"
    try:
        amount = Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
    except InvalidOperation:
        return str(value)
    sign = "-" if amount < 0 else ""
    return f"{sign}${abs(amount):,.2f}"


TONES = {
    "draft": "neutral",
    "issued": "info",
    "revising": "warning",
    "accepted": "success",
    "declined": "danger",
    "withdrawn": "neutral",
    "expired": "warning",
    "submitted": "progress",
    "returned": "warning",
}


@register.filter
def tone(value):
    return TONES.get(value, "neutral")


@register.simple_tag
def field_data_steps():
    """The field steps Table II sets at 15 minutes, with the sentence that explains each."""
    from commercial import field_readings

    return [
        {
            "name": name,
            "label": field_readings.STEP_LABELS[step],
            "rule": field_readings.rule_text(step),
            "rule_composite": field_readings.rule_text(step, "composite"),
            "grab_only": step == field_readings.PRESERVATION,
        }
        for name, step in field_readings.TIME_STEPS.items()
        if field_readings.watched(step, "grab")
    ]
