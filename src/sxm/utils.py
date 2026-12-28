"""Helpers shared across the sxm package."""

from __future__ import annotations

import asyncio
import datetime as dt
import time
import urllib.parse
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import httpx


def ensure_event_loop() -> asyncio.AbstractEventLoop:
    """
    Returns this thread's event loop, creating one when it has none

    sync-wrapped calls from a thread with no running loop would otherwise
    crash on Windows and in fresh interpreter contexts
    """

    try:
        return asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        return loop


def json_object(response: httpx.Response) -> dict[str, Any]:
    """Decodes a JSON object body, treating anything else as an empty one"""

    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def parse_time(value: str) -> dt.datetime:
    """
    Parses one of SXM's ISO timestamps, reading one with no offset as UTC

    Raises
    ------
    ValueError
        If the value is not an ISO timestamp

    """

    parsed = dt.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed


def parse_timestamp(value: object) -> float | None:
    """Parses one of SXM's ISO timestamps into an epoch timestamp, if readable"""

    if not isinstance(value, str):
        return None
    try:
        return parse_time(value).timestamp()
    except ValueError:
        return None


def parse_expiry(value: str | None) -> float:
    """Parses one of SXM's ISO expiry times into an epoch timestamp"""

    expiry = parse_timestamp(value)
    if expiry is not None:
        return expiry
    # sessions last about 3h and stream urls about 24h, so a missing
    # expiry is read as a short one
    return time.time() + 7200


def format_time(timestamp: float) -> str:
    """Formats an epoch timestamp as the millisecond ISO time SXM uses"""

    parsed = dt.datetime.fromtimestamp(timestamp, tz=dt.UTC)
    return f"{parsed:%Y-%m-%dT%H:%M:%S}.{parsed.microsecond // 1000:03d}Z"


def redact_url(url: str) -> str:
    """Strips the signed part of a stream url so the rest is safe to log"""

    parsed = urllib.parse.urlparse(url)
    tail = "/".join(parsed.path.rsplit("/", 2)[-2:])
    return f"{parsed.scheme}://{parsed.netloc}/.../{tail}"
