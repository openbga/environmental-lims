"""The one reading of text as a record id.

Text from a query string, a form or a search box becomes an id only when it is ASCII digits and a
positive value PostgreSQL's bigint holds. `str.isdigit()` alone also accepts characters such as a
superscript two, which `int()` rejects, and a very long run of digits reaches `int()` and the
database even though no record can have that id: both are an absent id here, so no caller can end
in a server error.
"""

MAX_ID = 2**63 - 1  # the largest PostgreSQL bigint
_MAX_DIGITS = len(str(MAX_ID))


def record_id(text):
    """The positive integer id `text` names, or None (not ASCII digits, zero, or out of range)."""
    text = str(text or "")
    if not (text.isascii() and text.isdigit()) or len(text) > _MAX_DIGITS:
        return None
    value = int(text)
    return value if 0 < value <= MAX_ID else None
