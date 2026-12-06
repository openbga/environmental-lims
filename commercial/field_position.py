"""Validation for a browser geolocation reading, retaining the supplied decimal text."""

import json
import re
from datetime import datetime
from decimal import Decimal

from django.core.exceptions import ValidationError

FIELD_NAME = "device_position"
_ERROR = "Capture the position again or clear it."
_MAX_INPUT_LENGTH = 512
_MAX_DECIMAL_LENGTH = 48
# String(number) can use scientific notation, including at the limits of a browser double.
_DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]{1,3})?")
_MAX_BROWSER_NUMBER = Decimal("1.7976931348623157e308")
_UTC_MILLISECONDS = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z")
_DECIMAL_FIELDS = ("latitude", "longitude", "accuracy_m")


def _object_without_duplicates(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _reject_json_number(_value):
    raise ValueError


def read_device_position(raw):
    """Read the optional hidden form field without decoding numbers as floats."""
    if raw == "":
        return None
    if len(raw) > _MAX_INPUT_LENGTH:
        raise ValidationError(_ERROR)
    try:
        payload = json.loads(
            raw,
            object_pairs_hook=_object_without_duplicates,
            parse_int=_reject_json_number,
            parse_float=_reject_json_number,
            parse_constant=_reject_json_number,
        )
    except ValueError as exc:
        raise ValidationError(_ERROR) from exc
    if payload is None:
        raise ValidationError(_ERROR)
    return validate_device_position(payload)


def validate_device_position(value):
    """Check an optional reading while preserving its exact textual evidence."""
    if value is None:
        return None
    if not isinstance(value, dict) or value.keys() != {*_DECIMAL_FIELDS, "captured_at"}:
        raise ValidationError(_ERROR)
    coordinates = []
    for name in _DECIMAL_FIELDS:
        text = value[name]
        if (
            not isinstance(text, str)
            or len(text) > _MAX_DECIMAL_LENGTH
            or not _DECIMAL.fullmatch(text)
        ):
            raise ValidationError(_ERROR)
        coordinates.append(Decimal(text))
    latitude, longitude, accuracy = coordinates
    if not (
        -90 <= latitude <= 90 and -180 <= longitude <= 180 and 0 <= accuracy <= _MAX_BROWSER_NUMBER
    ):
        raise ValidationError(_ERROR)
    captured_at = value["captured_at"]
    if not isinstance(captured_at, str) or not _UTC_MILLISECONDS.fullmatch(captured_at):
        raise ValidationError(_ERROR)
    try:
        datetime.fromisoformat(captured_at)
    except ValueError as exc:
        raise ValidationError(_ERROR) from exc
    return value
