"""Reading value texts and the outcome both implementations must give.

The server (`commercial.field_readings.value_problem`) and the offline form's script
(`window.vrFieldReadings.valueProblem`, run by `e2e/test_field_readings.py`) are checked against
this one table: (text, parameter key, refusal kind). An empty kind means accepted.
"""

LONGEST_ALLOWED = "7." + "0" * 38  # 40 characters, the value 7 with trailing zeros kept as typed

READING_VALUE_CASES = [
    # Accepted: an optional sign, ASCII digits and an optional fraction.
    ("7.25", "ph", ""),
    ("7", "ph", ""),
    ("+7.25", "ph", ""),
    ("-2.5", "temperature", ""),
    ("007.5", "ph", ""),
    ("0", "conductivity", ""),
    ("0.0", "conductivity", ""),
    ("-0.0", "conductivity", ""),
    ("-0", "residual_chlorine", ""),
    ("0.0000000001", "ph", ""),
    ("7.10000000000", "ph", ""),
    ("12345678901234", "ph", ""),
    ("99999999999999.9999999999", "ph", ""),
    ("0000000000000000000000000012.5", "ph", ""),
    (LONGEST_ALLOWED, "ph", ""),
    # Refused: no exponent notation, in any spelling.
    ("0e-9", "ph", "format"),
    ("1e3", "ph", "format"),
    ("1E3", "ph", "format"),
    ("7.5e0", "ph", "format"),
    ("1e-400", "conductivity", "format"),
    ("0e-999999999999999999999999999999999999", "ph", "format"),
    ("1e9999999999999999999999999999999999999", "ph", "format"),
    # Refused: ASCII digits only.
    ("٧.٢٥", "ph", "format"),
    ("٧.٢٥٠٠", "ph", "format"),
    ("５.５", "ph", "format"),
    ("७.५", "ph", "format"),
    # Refused: shapes outside the grammar.
    ("7.", "ph", "format"),
    (".5", "ph", "format"),
    ("+", "ph", "format"),
    ("-", "ph", "format"),
    ("+-1", "ph", "format"),
    ("--1", "ph", "format"),
    ("−5", "temperature", "format"),  # U+2212 minus sign
    ("7,5", "ph", "format"),
    ("7 5", "ph", "format"),
    ("<5", "ph", "format"),
    ("NaN", "ph", "format"),
    ("Infinity", "ph", "format"),
    ("1_000", "ph", "format"),
    ("0x10", "ph", "format"),
    ("7.5 pH", "ph", "format"),
    # Refused by the stored limits.
    ("7.12345678901", "ph", "decimal_places"),
    ("0.00000000001", "ph", "decimal_places"),
    ("123456789012345", "ph", "too_large"),
    ("+99999999999999999999", "ph", "too_large"),
    ("7." + "0" * 39, "ph", "length"),  # 41 characters
    ("1" * 41, "ph", "length"),
    # Refused: some readings cannot be negative.
    ("-1", "conductivity", "negative"),
    ("-0.0000000001", "residual_chlorine", "negative"),
    ("-5", "dissolved_oxygen", "negative"),
]
