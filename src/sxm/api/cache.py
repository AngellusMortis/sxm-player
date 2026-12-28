"""
On-disk cache of the channel lineup for quick CLI lookups.

`SXMClient(..., channel_cache=True)` keeps a copy of the raw catalog under
`$XDG_CACHE_HOME/sxm/channels.json` and serves it back until it is a day
old, so `get_channels` (and everything built on it, like `.channels` and
`get_channel`) does not have to walk the whole paged catalog each run.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

_LOGGER = logging.getLogger(__name__)

# bumped whenever the file format changes, so an older cache reads as a miss
CHANNEL_CACHE_VERSION = 1
# seconds a cached lineup stays fresh before the next call refetches it
CHANNEL_CACHE_TTL = 24 * 60 * 60


def _cache_root() -> Path:
    """Resolve the package's cache folder, following the XDG cache spec."""
    xdg_cache_home = os.environ.get("XDG_CACHE_HOME", "")
    if xdg_cache_home and Path(xdg_cache_home).is_absolute():
        base = Path(xdg_cache_home)
    else:
        base = Path.home() / ".cache"
    return base / "sxm"


def channels_cache_path() -> Path:
    """Where the cached channel lineup lives, following the XDG cache spec."""
    return _cache_root() / "channels.json"


def load_channels_cache() -> list[dict[str, Any]] | None:
    """
    Read a fresh cached lineup from disk.

    Returns None when the file is missing, older than `CHANNEL_CACHE_TTL`,
    unreadable, or in a format this version does not understand — every
    cache miss means the caller should fall back to fetching the catalog
    """
    path = channels_cache_path()

    try:
        if time.time() - path.stat().st_mtime > CHANNEL_CACHE_TTL:
            return None
        data = json.loads(path.read_text())
        if data["version"] != CHANNEL_CACHE_VERSION:
            return None
        channels = data["channels"]
    except (OSError, ValueError, KeyError, TypeError):
        return None

    if not isinstance(channels, list) or len(channels) == 0:
        return None
    return channels


def store_channels_cache(channels: list[dict[str, Any]]) -> None:
    """Write the lineup to the cache file, replacing any older copy."""
    path = channels_cache_path()
    body = {"version": CHANNEL_CACHE_VERSION, "channels": channels}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # write to a sibling temp file and swap it in, so a crash mid-write
        # or two concurrent CLI runs cannot leave a half-written lineup
        temp_path = path.with_name(path.name + ".tmp")
        temp_path.write_text(json.dumps(body))
        Path(temp_path).replace(path)
    except OSError:
        # the cache is best-effort: an unwritable cache directory degrades
        # to fetching the lineup, never to a failed command
        _LOGGER.debug("Unable to write the channel cache", exc_info=True)
