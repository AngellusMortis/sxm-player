"""Tests for the on-disk channel lineup cache in `sxm.api.cache`."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from sxm.api import cache
from sxm.api.cache import (
    CHANNEL_CACHE_VERSION,
    load_channels_cache,
    store_channels_cache,
)

if TYPE_CHECKING:
    import pytest


def test_cache_root_falls_back_for_relative_xdg_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test _cache_root falling back for a relative XDG_CACHE_HOME."""
    # a relative XDG_CACHE_HOME is not absolute, so the cache lives under
    # ~/.cache instead
    monkeypatch.setenv("XDG_CACHE_HOME", "relative/cache")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert cache._cache_root() == tmp_path / ".cache" / "sxm"


def test_cache_root_uses_absolute_xdg_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test _cache_root using an absolute XDG_CACHE_HOME."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    assert cache._cache_root() == tmp_path / "sxm"


def test_load_channels_cache_returns_none_for_non_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test load_channels_cache returning None for a non-list payload."""
    path = tmp_path / "channels.json"
    path.write_text(
        json.dumps({"version": CHANNEL_CACHE_VERSION, "channels": {"a": 1}})
    )
    monkeypatch.setattr(cache, "channels_cache_path", lambda: path)
    assert load_channels_cache() is None


def test_load_channels_cache_returns_none_for_empty_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test load_channels_cache returning None for an empty payload."""
    path = tmp_path / "channels.json"
    path.write_text(json.dumps({"version": CHANNEL_CACHE_VERSION, "channels": []}))
    monkeypatch.setattr(cache, "channels_cache_path", lambda: path)
    assert load_channels_cache() is None


def test_store_channels_cache_logs_on_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test store_channels_cache logging instead of raising on OSError."""
    # the cache is best-effort: an unwritable directory degrades to a
    # debug log, never to a failed command
    path = tmp_path / "channels.json"
    monkeypatch.setattr(cache, "channels_cache_path", lambda: path)
    with (
        patch.object(Path, "mkdir", side_effect=OSError("readonly")),
        patch.object(cache._LOGGER, "debug") as debug,
    ):
        store_channels_cache([{"a": 1}])
        assert debug.call_count == 1


def test_store_and_load_channels_cache_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test store_channels_cache and load_channels_cache round-tripping."""
    path = tmp_path / "channels.json"
    monkeypatch.setattr(cache, "channels_cache_path", lambda: path)
    channels: list[dict[str, Any]] = [{"entity": {"id": "a"}}]
    store_channels_cache(channels)
    assert load_channels_cache() == channels


def test_load_channels_cache_returns_none_when_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test load_channels_cache returning None for a stale payload."""
    path = tmp_path / "channels.json"
    path.write_text(
        json.dumps({"version": CHANNEL_CACHE_VERSION, "channels": [{"a": 1}]})
    )
    stale = time.time() - cache.CHANNEL_CACHE_TTL - 1
    os.utime(path, (stale, stale))
    monkeypatch.setattr(cache, "channels_cache_path", lambda: path)
    assert load_channels_cache() is None
