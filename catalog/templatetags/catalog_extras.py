from decimal import Decimal, InvalidOperation

from django import template

register = template.Library()


@register.filter
def plain_decimal(value):
    """Exact decimal text without storage-scale zeros: 0.01000000 -> 0.01, 2.00000000 -> 2."""
    if value is None or value == "":
        return "—"
    try:
        return format(Decimal(value).normalize(), "f")
    except InvalidOperation:
        return str(value)


@register.filter
def signed_decimal(value):
    """A correction with its sign and without storage-scale zeros: 0.400 -> +0.4, -0.25 -> -0.25."""
    text = plain_decimal(value)
    return text if text in ("—", "0") or text.startswith("-") else f"+{text}"
