"""Typed reading values and the one outcome the server and the offline form must both give.

Each row is (typed text, parameter key, outcome):
- "saved": the reading is saved with the text after preparation, exactly as typed (see
  `expected_text`).
- "none": nothing was entered, so no reading is saved.
- a kind (format, length, too_large, decimal_places, negative): an inline error on the value.

Preparation is the same on both sides: remove leading and trailing spaces and tabs (U+0020,
U+0009) and nothing else. The outcome is for the value control with the rest of its reading
empty ("none") or filled in with a unit and a time (every other outcome), so a reading with only
a value is judged by the value alone.

The table is run through the validators, through the real bound server form and the service in
`commercial/tests/test_field_readings.py`, and through the real offline form (typing the value,
marking the collection ready, reading what is saved) in `e2e/test_field_readings.py`.
"""


def expected_text(typed):
    """The text a saved reading keeps: the typed text without leading or trailing space or tab."""
    return typed.strip(" \t")


LONGEST_ALLOWED = "7." + "0" * 38  # 40 characters, the value 7 with trailing zeros kept as typed
OVER_LONGEST = "7." + "0" * 39  # 41 characters

READING_VALUE_CASES = [
    # Accepted: an optional sign, ASCII digits and an optional fraction.
    ("7.25", "ph", "saved"),
    ("7", "ph", "saved"),
    ("+7.25", "ph", "saved"),
    ("-2.5", "temperature", "saved"),
    ("007.5", "ph", "saved"),
    ("0", "conductivity", "saved"),
    ("0.0", "conductivity", "saved"),
    ("-0.0", "conductivity", "saved"),
    ("-0", "residual_chlorine", "saved"),
    ("0.0000000001", "ph", "saved"),
    ("7.10000000000", "ph", "saved"),
    ("12345678901234", "ph", "saved"),
    ("99999999999999.9999999999", "ph", "saved"),
    ("0000000000000000000000000012.5", "ph", "saved"),
    (LONGEST_ALLOWED, "ph", "saved"),
    # Preparation: only spaces and tabs around the text are removed, then every limit applies.
    (" 7.25 ", "ph", "saved"),
    ("     7.25     ", "ph", "saved"),
    ("\t7.25\t", "ph", "saved"),
    (" \t 7.25 \t ", "ph", "saved"),
    ("   ", "ph", "none"),
    (" ", "conductivity", "none"),
    ("\t", "ph", "none"),
    (" \t \t", "ph", "none"),
    ("", "ph", "none"),
    (" " + LONGEST_ALLOWED + " ", "ph", "saved"),  # 42 characters typed, 40 after preparation
    ("     " + LONGEST_ALLOWED + "     ", "ph", "saved"),
    ("\t" + LONGEST_ALLOWED + "\t", "ph", "saved"),
    (" " + OVER_LONGEST + " ", "ph", "length"),  # 41 after preparation
    ("     " + OVER_LONGEST, "ph", "length"),
    (" " * 41, "ph", "none"),  # blanks alone never count against the prepared length
    # Padding of any length around a value is removed before anything is checked, so it is never
    # an error of its own and never part of what is kept. Only the prepared text meets a limit.
    (" " * 77 + "7.25", "ph", "saved"),
    ("7.25" + " " * 77, "ph", "saved"),
    (" " * 500 + "7.25" + " " * 500, "ph", "saved"),
    ("\t" * 300 + "7.25" + "\t" * 300, "ph", "saved"),
    (" \t" * 250 + "-2.5" + "\t " * 250, "temperature", "saved"),
    (" " * 500 + LONGEST_ALLOWED + " " * 500, "ph", "saved"),
    (" " * 500 + OVER_LONGEST + " " * 500, "ph", "length"),  # 41 after preparation
    (" " * 500, "ph", "none"),
    ("\t" * 500, "ph", "none"),
    ("7.25" + "\u00a0" * 30, "ph", "format"),  # a no-break space is never padding
    (" " * 500 + "7.25\u200b" + " " * 500, "ph", "format"),  # an invisible character stays
    # Nothing else is trimmed or ignored: these are format errors, never "no reading".
    ("\u00a0", "ph", "format"),  # no-break space only
    ("\u202f", "ph", "format"),  # narrow no-break space only
    ("\ufeff", "ph", "format"),  # byte-order mark only
    ("\u200b", "ph", "format"),  # zero-width space only
    ("\u2003", "ph", "format"),  # em space only
    ("\u3000", "ph", "format"),  # ideographic space only
    ("\n", "ph", "format"),
    ("\r", "ph", "format"),
    ("\x1f", "ph", "format"),
    (" \u00a0 ", "ph", "format"),  # a no-break space between ordinary blanks
    ("\u00a07.25", "ph", "format"),
    ("7.25\u00a0", "ph", "format"),
    (" \u00a07.25 ", "ph", "format"),
    ("7\u00a0.25", "ph", "format"),  # no-break space inside the value
    ("7.\u00a025", "ph", "format"),
    ("7\u202f25", "ph", "format"),
    ("\ufeff7.25", "ph", "format"),
    ("7.25\ufeff", "ph", "format"),
    ("7\u200b.25", "ph", "format"),
    ("\n7.25", "ph", "format"),
    ("7.25\n", "ph", "format"),
    ("7. 25", "ph", "format"),  # an ordinary blank inside the value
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
    (OVER_LONGEST, "ph", "length"),
    ("1" * 41, "ph", "length"),
    # Refused: some readings cannot be negative.
    ("-1", "conductivity", "negative"),
    ("-0.0000000001", "residual_chlorine", "negative"),
    ("-5", "dissolved_oxygen", "negative"),
]
