"""Signed server readings and browser time observations for field work."""

import json
import re
from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID

from django.core import signing

FIELD_NAME = "collection_clock_check"
_TOKEN_SALT = "commercial.field_collection_clock"
_MAX_INPUT_LENGTH = 1024
_MAX_TOKEN_LENGTH = 512
# These limits also govern the connected browser's clock estimate.
_MAX_ELAPSED_MS = 8000
_ROUNDING_ALLOWANCE_MS = 100
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MILLISECOND = timedelta(milliseconds=1)
_MIN_WALL_MS = (datetime.min.replace(tzinfo=UTC) - _EPOCH) // _MILLISECOND
_MAX_WALL_MS = (datetime.max.replace(tzinfo=UTC) - _EPOCH) // _MILLISECOND
_UTC_MILLISECONDS = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z")
_MAX_OFFSET_MINUTES = 14 * 60


def parse_browser_time(value, offset_minutes):
    """Read a browser's UTC instant if it can also be displayed at its reported offset."""
    if type(offset_minutes) is not int or abs(offset_minutes) > _MAX_OFFSET_MINUTES:
        raise ValueError("Enter a valid UTC offset in minutes.")
    invalid = "Enter a valid device time in UTC with milliseconds."
    if not isinstance(value, str) or not _UTC_MILLISECONDS.fullmatch(value):
        raise ValueError(invalid)
    try:
        instant = datetime.fromisoformat(value)
        instant.astimezone(timezone(timedelta(minutes=offset_minutes)))
    except (ValueError, OverflowError) as exc:
        raise ValueError(invalid) from exc
    return instant


def _target(scope, submission_id, sample_id, delivery_id):
    return [scope, submission_id, sample_id, str(delivery_id)]


def issue_token(*, scope, submission_id, sample_id, delivery_id, server_now):
    return signing.Signer(salt=_TOKEN_SALT).sign_object(
        [*_target(scope, submission_id, sample_id, delivery_id), server_now]
    )


def _wall_milliseconds(value):
    return type(value) is int and _MIN_WALL_MS <= value <= _MAX_WALL_MS


def checked_at(server_now):
    if _wall_milliseconds(server_now):
        return _EPOCH + timedelta(milliseconds=server_now)
    return None


def _check_readings(server_now, sent, received, elapsed):
    if (
        not all(_wall_milliseconds(value) for value in (server_now, sent, received))
        or type(elapsed) is not int
        or not 0 <= elapsed <= _MAX_ELAPSED_MS
        or received < sent
        or abs(received - sent - elapsed) > _ROUNDING_ALLOWANCE_MS
    ):
        return None
    return {
        "server_now": server_now,
        "sent_ms": sent,
        "received_ms": received,
        "elapsed_ms": elapsed,
        "low_ms": sent - server_now - _ROUNDING_ALLOWANCE_MS,
        "high_ms": received - server_now + _ROUNDING_ALLOWANCE_MS,
    }


def validated_check(clock):
    """Read stored evidence only when its bounds agree with the original readings."""
    if not isinstance(clock, dict):
        return None
    check = _check_readings(
        clock.get("server_now"),
        clock.get("sent_ms"),
        clock.get("received_ms"),
        clock.get("elapsed_ms"),
    )
    if check is None or any(
        type(clock.get(bound)) is not int or clock[bound] != check[bound]
        for bound in ("low_ms", "high_ms")
    ):
        return None
    return check


def read_check(post, *, scope, submission_id, sample_id):
    """Accept optional timing only for the authorized delivery it was issued to."""
    values = post.getlist(FIELD_NAME)
    delivery_ids = post.getlist("delivery_id")
    if len(values) != 1 or len(values[0]) > _MAX_INPUT_LENGTH or len(delivery_ids) != 1:
        return None
    try:
        delivery_id = UUID(delivery_ids[0])
        payload = json.loads(values[0])
        if not isinstance(payload, dict) or payload.keys() != {
            "token",
            "sent_ms",
            "received_ms",
            "elapsed_ms",
        }:
            return None
        token = payload["token"]
        if not isinstance(token, str) or len(token) > _MAX_TOKEN_LENGTH:
            return None
        reading = signing.Signer(salt=_TOKEN_SALT).unsign_object(token)
    except signing.BadSignature, ValueError, RecursionError:
        return None
    if (
        not isinstance(reading, list)
        or len(reading) != 5
        or reading[:4] != _target(scope, submission_id, sample_id, delivery_id)
    ):
        return None
    return _check_readings(
        reading[4], payload["sent_ms"], payload["received_ms"], payload["elapsed_ms"]
    )
