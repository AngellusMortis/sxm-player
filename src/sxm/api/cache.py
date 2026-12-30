"""
On-disk cache of the channel lineup for quick CLI lookups.

`SXMClient(..., channel_cache=True)` keeps a copy of the raw catalog
under the storage root's cache subtree (see `sxm.api.storage`) and
serves it back until the scope's TTL has passed, so `get_channels` (and
everything built on it, like `.channels` and `get_channel`) does not
have to walk the whole paged catalog each run. The cache is scoped per
consumer: the CLI's lineup lives under `channels/cli.json` with a 24h
TTL, and the HTTP server gets its own scope (`channels/http.json`,
1h TTL). The backend stores bytes; this module owns the JSON payload.
"""

from __future__ import annotations

import json
from typing import Any

from sxm.api.storage import get_cache_backend

# bumped whenever the file format changes, so an older cache reads as a miss
CHANNEL_CACHE_VERSION = 1
# seconds a cached lineup stays fresh before the next call refetches it;
# the CLI scope keeps the historical one-day freshness
CHANNEL_CACHE_TTL_CLI = 24 * 60 * 60
# the HTTP server scope trades freshness for a long-lived, low-latency proxy
CHANNEL_CACHE_TTL_HTTP = 1 * 60 * 60
# per-scope TTLs (seconds) keyed by scope name
CHANNEL_CACHE_TTLS: dict[str, float] = {
    "cli": CHANNEL_CACHE_TTL_CLI,
    "http": CHANNEL_CACHE_TTL_HTTP,
}


async def load_channels_cache(scope: str = "cli") -> list[dict[str, Any]] | None:
    """
    Read a fresh cached lineup from disk for `scope`.

    Returns None when the entry is missing, past the scope's TTL,
    unreadable, or in a format this version does not understand — every
    cache miss means the caller should fall back to fetching the catalog.
    Async, so the backend's I/O never blocks the event loop.
    """
    raw = await get_cache_backend().get(f"channels/{scope}.json")
    if raw is None:
        return None
    try:
        data = json.loads(raw)
        if data["version"] != CHANNEL_CACHE_VERSION:
            return None
        channels = data["channels"]
    except (ValueError, KeyError, TypeError):
        return None

    if not isinstance(channels, list) or len(channels) == 0:
        return None
    return channels


async def store_channels_cache(scope: str, channels: list[dict[str, Any]]) -> None:
    """Write the lineup to the scope's cache entry, replacing any older copy."""
    if not channels:
        return
    body = {"version": CHANNEL_CACHE_VERSION, "channels": channels}
    await get_cache_backend().set(
        f"channels/{scope}.json",
        json.dumps(body).encode(),
        ttl=CHANNEL_CACHE_TTLS.get(scope),
    )
