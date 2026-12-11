"""The sampler's field readings and field preservation steps, kept with a collection.

These are the sampler's own observations. They are stored in the collection's audit event and
frozen into a submitted version, shown beside the declared collection details, and never become
laboratory results. Values keep the text the sampler typed (checked as an exact decimal) beside
an explicit unit. Times are UTC instants, like the collection times they are compared with.

The 15-minute check follows 40 CFR 136.3 Table II (eCFR, read 2026-12-10): pH, temperature, total
residual chlorine and dissolved oxygen by probe are "Analyze within 15 minutes"; filtration for
dissolved metals (footnote 7) and orthophosphate (footnote 24) is within 15 minutes of collection,
after the end of collection for a composite; footnote 2 sets grab-sample preservation at 15
minutes of collection. Conductivity (specific conductance) has no 15-minute step. A step recorded
later is reported as a warning, never refused. docs/product.md records what was verified.
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from django.core.exceptions import ValidationError
from django.core.validators import ProhibitNullCharactersValidator

from analytical.parsing import parse_decimal

LIMIT = timedelta(minutes=15)
MAX_INSTRUMENT_LENGTH = 120
MAX_PRESERVATIVE_LENGTH = 160
MAX_VALUE_LENGTH = 40
_NO_NULL = ProhibitNullCharactersValidator()
FUTURE = "This time cannot be in the future."


@dataclass(frozen=True)
class Parameter:
    key: str
    label: str
    units: tuple[str, ...]
    fifteen_minutes: bool
    non_negative: bool = False
    help_text: str = ""
    table_name: str = ""


PARAMETERS = (
    Parameter("ph", "pH", ("pH units",), True, table_name="Hydrogen ion (pH)"),
    Parameter("temperature", "Temperature", ("°C", "°F"), True, table_name="Temperature"),
    Parameter(
        "residual_chlorine",
        "Residual chlorine",
        ("mg/L",),
        True,
        non_negative=True,
        help_text="The 15-minute warning applies to total residual chlorine.",
        table_name="Chlorine, total residual",
    ),
    Parameter(
        "dissolved_oxygen",
        "Dissolved oxygen (probe)",
        ("mg/L", "% saturation"),
        True,
        non_negative=True,
        table_name="Oxygen, dissolved (probe)",
    ),
    Parameter("conductivity", "Conductivity", ("µS/cm", "mS/cm"), False, non_negative=True),
)
BY_KEY = {parameter.key: parameter for parameter in PARAMETERS}

FILTRATION = "filtration"
PRESERVATION = "preservation"
STEP_LABELS = {
    **{parameter.key: parameter.label for parameter in PARAMETERS},
    FILTRATION: "Field filtration",
    PRESERVATION: "Preservative addition",
}


def reading_field(key, part):
    return f"reading_{key}_{part}"


TIME_STEPS = {
    **{reading_field(p.key, "measured_at"): p.key for p in PARAMETERS},
    "preservation_filtered_at": FILTRATION,
    "preservation_added_at": PRESERVATION,
}
TIME_FIELDS = {
    **{reading_field(p.key, "measured_at"): f"{p.label} time measured" for p in PARAMETERS},
    "preservation_filtered_at": "Time filtered",
    "preservation_added_at": "Time preservative added",
}


def _error(field, message):
    return ValidationError({field: message})


def prepare_text(value):
    """The one preparation step for every free-text input of the readings block.

    Remove leading and trailing spaces and tabs (U+0020 and U+0009) and nothing else, so a
    no-break space or a zero-width or byte-order character is never trimmed. The offline form
    does exactly this (`prepared` in static/js/field-collections.js). An empty result means
    the sampler entered nothing. Limits are applied to the prepared text.
    """
    return value.strip(" \t") if isinstance(value, str) else ""


# A bound on the raw text before preparation, so a short value cannot be padded with an unbounded
# run of blanks. Twice the prepared limit (value: 40 characters). Over the bound is a format error
# on both sides, and the text controls carry the same maxlength. The offline form has the same
# numbers (RAW_LIMITS in static/js/field-collections.js).
RAW_LIMITS = {"value": 80, "instrument": 240, "preservative": 320}


def raw_message(limit):
    return f"Enter at most {limit} characters, including spaces."


def too_long_raw(value, limit):
    return isinstance(value, str) and len(value) > limit


def entered(value, limit):
    """Whether the sampler entered anything: text after preparation, or more than the raw bound."""
    return bool(prepare_text(value)) or too_long_raw(value, limit)


def _text(field, value, max_length, label, raw_limit):
    if too_long_raw(value, raw_limit):
        raise _error(field, raw_message(raw_limit))
    value = prepare_text(value)
    if len(value) > max_length:
        raise _error(field, f"{label} must be at most {max_length} characters.")
    try:
        _NO_NULL(value)
    except ValidationError as exc:
        raise _error(field, exc) from exc
    return value


# One strict grammar for a reading value, the same as the offline form's script: an optional sign,
# ASCII digits 0-9 and an optional fraction with digits. No exponent and no bare point. It applies
# to the text after `prepare_text`, which is kept exactly as typed.
_VALUE = re.compile(r"([+-]?)([0-9]+)(?:\.([0-9]+))?")
DECIMAL_PLACES = 10
INTEGER_DIGITS = 14
FORMAT_MESSAGE = (
    "Enter a number with digits 0-9 only: an optional sign, the digits and an optional "
    "decimal part. No exponent, units or symbols."
)


def value_problem(text, key=None):
    """Return (kind, message) when a reading value is refused, or None when it is accepted.

    Kinds: length, format, too_large, decimal_places, negative. `key` names the parameter,
    for the rule that some readings cannot be negative.
    """
    if len(text) > MAX_VALUE_LENGTH:
        return "length", f"Value must be at most {MAX_VALUE_LENGTH} characters."
    match = _VALUE.fullmatch(text)
    if match is None:
        return "format", FORMAT_MESSAGE
    sign, whole, fraction = match.group(1), match.group(2), match.group(3) or ""
    significant = whole.lstrip("0")
    if len(significant) > INTEGER_DIGITS:
        return "too_large", "Value is too large to store."
    if len(fraction.rstrip("0")) > DECIMAL_PLACES:
        return "decimal_places", (
            f"Value has more than {DECIMAL_PLACES} decimal places and would be rounded. "
            "Enter a value that can be stored exactly."
        )
    parameter = BY_KEY.get(key)
    if (
        sign == "-"
        and parameter
        and parameter.non_negative
        and (significant or fraction.strip("0"))
    ):
        return "negative", f"{parameter.label} cannot be negative."
    return None


def typed_value_problem(typed, key):
    """The refusal (kind, message) for text as typed, or None: the raw bound, then preparation."""
    if too_long_raw(typed, RAW_LIMITS["value"]):
        return "format", raw_message(RAW_LIMITS["value"])
    text = prepare_text(typed)
    return value_problem(text, key) if text else None


def value_outcome(typed, key):
    """What typed text becomes: "none" (nothing entered), a refusal kind, or "saved"."""
    if not entered(typed, RAW_LIMITS["value"]):
        return "none"
    problem = typed_value_problem(typed, key)
    return problem[0] if problem else "saved"


def _value_text(parameter, text):
    field = reading_field(parameter.key, "value")
    if too_long_raw(text, RAW_LIMITS["value"]):
        raise _error(field, raw_message(RAW_LIMITS["value"]))
    text = prepare_text(text)
    if not text:
        raise _error(field, "Enter the value.")
    try:
        _NO_NULL(text)
    except ValidationError as exc:
        raise _error(field, exc) from exc
    if problem := value_problem(text, parameter.key):
        raise _error(field, problem[1])
    # The grammar admits only what the exact decimal parser stores; this confirms it does.
    parse_decimal(text, "Value")
    return text


def _instant(field, value, missing="Enter a valid time with a time zone."):
    """Read a stored UTC instant, or an aware datetime, into its canonical text."""
    if value in (None, ""):
        raise _error(field, missing)
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError as exc:
            raise _error(field, "Enter a valid time with a time zone.") from exc
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise _error(field, "Enter a valid time with a time zone.")
    return value.astimezone(UTC).isoformat()


def _canonical_reading(parameter, row):
    errors = {}
    unit_field = reading_field(parameter.key, "unit")
    time_field = reading_field(parameter.key, "measured_at")
    value = unit = measured_at = None
    instrument = ""
    try:
        value = _value_text(parameter, row.get("value"))
    except ValidationError as exc:
        errors.update(exc.message_dict)
    unit = row.get("unit")
    if unit not in parameter.units:
        errors[unit_field] = [f"Choose a unit for {parameter.label.lower()}."]
    try:
        measured_at = _instant(time_field, row.get("measured_at"), "Enter the time measured.")
    except ValidationError as exc:
        errors.update(exc.message_dict)
    try:
        instrument = _text(
            reading_field(parameter.key, "instrument"),
            row.get("instrument"),
            MAX_INSTRUMENT_LENGTH,
            "Instrument",
            RAW_LIMITS["instrument"],
        )
    except ValidationError as exc:
        errors.update(exc.message_dict)
    if errors:
        raise ValidationError(errors)
    return {
        "parameter": parameter.key,
        "value": value,
        "unit": unit,
        "measured_at": measured_at,
        "instrument": instrument,
    }


def canonical(field_data):
    """Validate the readings and steps a sampler supplied and return their stored form.

    The input is the stored shape without warnings: `readings` (a list of parameter, value,
    unit, measured_at and instrument) and `preservation` (filtered_at, preservative_added_at and
    preservative). Returns None when nothing was supplied. A recorded step that has neither a
    time nor any other detail is not a step. Raises a ValidationError keyed by form field name.
    """
    if field_data is None:
        return None
    if not isinstance(field_data, dict) or field_data.keys() - {"readings", "preservation"}:
        raise ValidationError("The field readings are not valid.")
    errors = {}
    readings = []
    seen = set()
    rows = field_data.get("readings") or []
    if not isinstance(rows, list):
        raise ValidationError("The field readings are not valid.")
    for row in rows:
        parameter = BY_KEY.get(row.get("parameter")) if isinstance(row, dict) else None
        if parameter is None or parameter.key in seen:
            raise ValidationError("The field readings are not valid.")
        seen.add(parameter.key)
        try:
            readings.append(_canonical_reading(parameter, row))
        except ValidationError as exc:
            errors.update(exc.message_dict)
    readings.sort(key=lambda reading: list(BY_KEY).index(reading["parameter"]))

    preservation = field_data.get("preservation")
    steps = None
    if preservation is not None:
        if not isinstance(preservation, dict) or preservation.keys() - {
            "filtered_at",
            "preservative_added_at",
            "preservative",
        }:
            raise ValidationError("The field readings are not valid.")
        steps = {}
        for name, field in (
            ("filtered_at", "preservation_filtered_at"),
            ("preservative_added_at", "preservation_added_at"),
        ):
            value = preservation.get(name)
            try:
                steps[name] = _instant(field, value) if value else None
            except ValidationError as exc:
                errors.update(exc.message_dict)
        try:
            steps["preservative"] = _text(
                "preservation_added",
                preservation.get("preservative"),
                MAX_PRESERVATIVE_LENGTH,
                "Preservative",
                RAW_LIMITS["preservative"],
            )
        except ValidationError as exc:
            errors.update(exc.message_dict)
        if steps.get("preservative_added_at") and not steps.get("preservative"):
            errors.setdefault("preservation_added", ["Enter what was added."])
        if steps.get("preservative") and not steps.get("preservative_added_at"):
            errors.setdefault(
                "preservation_added_at", ["Enter the time the preservative was added."]
            )
        if not any(steps.values()):
            steps = None
    if errors:
        raise ValidationError(errors)
    if not readings and steps is None:
        return None
    result = {"readings": readings}
    if steps is not None:
        result["preservation"] = steps
    return result


def reading_instants(field_data):
    """Yield (step, label, instant) for every recorded time, in display order."""
    if not field_data:
        return
    for reading in field_data["readings"]:
        yield (
            reading["parameter"],
            BY_KEY[reading["parameter"]].label,
            datetime.fromisoformat(reading["measured_at"]),
        )
    steps = field_data.get("preservation") or {}
    for key, step in (("filtered_at", FILTRATION), ("preservative_added_at", PRESERVATION)):
        if steps.get(key):
            yield step, STEP_LABELS[step], datetime.fromisoformat(steps[key])


def future_errors(field_data, now):
    """Name each recorded time that is later than now, keyed by form field."""
    errors = {}
    for reading in (field_data or {}).get("readings", []):
        if datetime.fromisoformat(reading["measured_at"]) > now:
            errors[reading_field(reading["parameter"], "measured_at")] = [FUTURE]
    steps = (field_data or {}).get("preservation") or {}
    for key, field in (
        ("filtered_at", "preservation_filtered_at"),
        ("preservative_added_at", "preservation_added_at"),
    ):
        if steps.get(key) and datetime.fromisoformat(steps[key]) > now:
            errors[field] = [FUTURE]
    return errors


def duration_text(seconds):
    minutes, rest = divmod(seconds, 60)
    return f"{minutes} min {rest} s" if rest else f"{minutes} min"


def rule_text(step, collection_type="grab"):
    """What Table II says about a step, stated as conditional on the analysis it was for.

    The app knows neither the analysis nor the method, so each sentence says when it applies.
    """
    if step == FILTRATION:
        if collection_type == "composite":
            return (
                "If this filtration was for dissolved metals in a composite collected with an "
                "automated sampler, 40 CFR 136.3 Table II footnote 7 sets it within 15 minutes "
                "after the end of collection. Disregard this for any other analysis."
            )
        return (
            "If this filtration was for dissolved metals or orthophosphate, 40 CFR 136.3 "
            "Table II (footnotes 7 and 24) sets it within 15 minutes of collection. "
            "Disregard this for any other analysis."
        )
    if step == PRESERVATION:
        return (
            "If this was preservation of a grab sample, 40 CFR 136.3 Table II footnote 2 sets "
            "it within 15 minutes of collection, except where Table II or the method for the "
            "parameter says otherwise."
        )
    return (
        f"For an analysis under 40 CFR 136.3, Table II lists {BY_KEY[step].table_name} as "
        "analyze within 15 minutes. Disregard this if it does not apply to your work."
    )


def watched(step, collection_type):
    """Whether Table II sets a 15-minute limit on this step for this kind of sample."""
    if step == PRESERVATION:
        return collection_type == "grab"  # footnote 2 sets the 15 minutes for grab samples
    if step in BY_KEY:
        return BY_KEY[step].fifteen_minutes
    return True


def warning_text(step, elapsed_seconds, *, collection_type):
    reference = "the end of collection" if collection_type == "composite" else "collection"
    return (
        f"{STEP_LABELS[step]} was recorded {duration_text(elapsed_seconds)} after {reference}. "
        f"{rule_text(step, collection_type)}"
    )


def late_steps(field_data, *, collection_type, collected_at):
    """Steps that Table II sets at 15 minutes and that were recorded more than 15 minutes late.

    The reference is the collection time, or the end of a composite. A warning is advice for the
    laboratory to weigh. It never stops a collection from being recorded.
    """
    warnings = []
    for step, _label, instant in reading_instants(field_data):
        if not watched(step, collection_type):
            continue
        elapsed = instant - collected_at
        if elapsed > LIMIT:
            seconds = int(elapsed.total_seconds())
            warnings.append(
                {
                    "step": step,
                    "elapsed_seconds": seconds,
                    "text": warning_text(step, seconds, collection_type=collection_type),
                }
            )
    return warnings


def comparable(field_data):
    """The recorded observations without derived warnings, for comparing a retry."""
    if not field_data:
        return None
    return {key: value for key, value in field_data.items() if key != "warnings"}


def with_warnings(field_data, *, collection_type, collected_at):
    """Add the warnings as the sampler saw them. Returns the data to store, or None."""
    if field_data is None:
        return None
    warnings = late_steps(field_data, collection_type=collection_type, collected_at=collected_at)
    return {**field_data, **({"warnings": warnings} if warnings else {})}


def declaration(field_data, when, corrected=None):
    """Freeze stored field data for a submitted version, with times shown in the site zone.

    `corrected` is given when the collection time was changed after the observations were
    delivered: the collection time they were recorded against, so a reader sees that the
    15-minute notes were evaluated against it and not against the corrected time.
    """
    if not isinstance(field_data, dict):
        return None
    readings = [
        {
            "parameter": reading["parameter"],
            "label": BY_KEY[reading["parameter"]].label,
            "value": reading["value"],
            "unit": reading["unit"],
            "measured_at": when(datetime.fromisoformat(reading["measured_at"])),
            "instrument": reading["instrument"],
        }
        for reading in field_data.get("readings", [])
        if reading.get("parameter") in BY_KEY
    ]
    steps = field_data.get("preservation")
    preservation = None
    if steps:
        preservation = {
            "filtered_at": when(datetime.fromisoformat(steps["filtered_at"]))
            if steps.get("filtered_at")
            else None,
            "preservative_added_at": when(datetime.fromisoformat(steps["preservative_added_at"]))
            if steps.get("preservative_added_at")
            else None,
            "preservative": steps.get("preservative", ""),
        }
    if not readings and preservation is None:
        return None
    result = {"readings": readings, "preservation": preservation}
    if corrected:
        result["collection_corrected"] = corrected
    if field_data.get("warnings"):
        result["warnings"] = [
            {"step": warning["step"], "text": warning["text"]} for warning in field_data["warnings"]
        ]
    return result


def summary(field_data):
    """One line of text describing stored field data, for comparing two entries."""
    if not field_data:
        return ""
    parts = [
        f"{BY_KEY[r['parameter']].label} {r['value']} {r['unit']} at {r['measured_at']}"
        + (f" ({r['instrument']})" if r["instrument"] else "")
        for r in field_data.get("readings", [])
    ]
    steps = field_data.get("preservation") or {}
    if steps.get("filtered_at"):
        parts.append(f"Filtered at {steps['filtered_at']}")
    if steps.get("preservative_added_at"):
        parts.append(f"{steps['preservative']} added at {steps['preservative_added_at']}")
    return "; ".join(parts)
