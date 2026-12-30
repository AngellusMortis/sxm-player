"""Tests for the on-disk channel lineup cache in `sxm.api.cache`."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from pathlib import Path

from sxm.api.cache import (
    CHANNEL_CACHE_TTL_CLI,
    CHANNEL_CACHE_TTL_HTTP,
    CHANNEL_CACHE_VERSION,
    load_channels_cache,
    store_channels_cache,
)
from sxm.api.storage import FileSystemCacheBackend, FileSystemClient


@pytest.fixture(name="cache_backend")
def cache_backend_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> FileSystemCacheBackend:
    """Provide a cache backend at tmp_path and point storage at it."""
    backend = FileSystemCacheBackend(
        FileSystemClient(tmp_path / "sxm-player" / "cache")
    )
    monkeypatch.setattr("sxm.api.cache.get_cache_backend", lambda: backend)
    return backend


async def test_load_channels_cache_returns_none_for_non_list(
    cache_backend: FileSystemCacheBackend,
) -> None:
    """Test load_channels_cache returning None for a non-list payload."""
    await cache_backend.set(
        "channels/cli.json",
        json.dumps({"version": CHANNEL_CACHE_VERSION, "channels": {"a": 1}}).encode(),
    )
    assert await load_channels_cache("cli") is None


async def test_load_channels_cache_returns_none_for_empty_list(
    cache_backend: FileSystemCacheBackend,
) -> None:
    """Test load_channels_cache returning None for an empty payload."""
    await cache_backend.set(
        "channels/cli.json",
        json.dumps({"version": CHANNEL_CACHE_VERSION, "channels": []}).encode(),
    )
    assert await load_channels_cache("cli") is None


async def test_store_channels_cache_logs_on_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test store_channels_cache logging instead of raising on OSError."""
    # the cache is best-effort: an unwritable directory degrades to a
    # debug log, never to a failed command
    backend = FileSystemCacheBackend(
        FileSystemClient(tmp_path / "sxm-player" / "cache")
    )
    monkeypatch.setattr("sxm.api.cache.get_cache_backend", lambda: backend)
    (tmp_path / "sxm-player").mkdir()
    (tmp_path / "sxm-player" / "cache").write_bytes(b"")
    await store_channels_cache("cli", [{"a": 1}])
    assert await backend.get("channels/cli.json") is None


async def test_store_and_load_channels_cache_round_trip(
    cache_backend: FileSystemCacheBackend,
) -> None:
    """Test store_channels_cache and load_channels_cache round-tripping."""
    channels: list[dict[str, Any]] = [{"entity": {"id": "a"}}]
    await store_channels_cache("cli", channels)
    assert await load_channels_cache("cli") == channels


async def test_load_channels_cache_returns_none_when_stale(
    cache_backend: FileSystemCacheBackend,
) -> None:
    """Test load_channels_cache returning None for a stale payload."""
    # the CLI scope's 24h TTL is enforced by the backend's expiry sidecar
    await cache_backend.set(
        "channels/cli.json",
        json.dumps({"version": CHANNEL_CACHE_VERSION, "channels": [{"a": 1}]}).encode(),
        ttl=0.05,
    )
    await asyncio.sleep(0.1)
    assert await load_channels_cache("cli") is None


async def test_store_channels_cache_writes_cli_ttl_sidecar(
    cache_backend: FileSystemCacheBackend,
) -> None:
    """Test store_channels_cache writing the CLI scope's TTL sidecar."""
    await store_channels_cache("cli", [{"a": 1}])
    meta = json.loads(
        (cache_backend.client.root / "channels" / "cli.json.meta").read_text()
    )
    assert meta["expires"] > 0
    assert CHANNEL_CACHE_TTL_CLI == 24 * 60 * 60


async def test_store_channels_cache_never_stores_an_empty_catalog(
    cache_backend: FileSystemCacheBackend,
) -> None:
    """Test store_channels_cache never writing an empty catalog."""
    await store_channels_cache("cli", [])
    assert await cache_backend.get("channels/cli.json") is None


async def test_scopes_do_not_collide(
    cache_backend: FileSystemCacheBackend,
) -> None:
    """Test two scopes writing distinct files."""
    await store_channels_cache("cli", [{"a": 1}])
    await store_channels_cache("http", [{"b": 2}])
    assert await load_channels_cache("cli") == [{"a": 1}]
    assert await load_channels_cache("http") == [{"b": 2}]
    assert (cache_backend.client.root / "channels" / "cli.json").is_file()
    assert (cache_backend.client.root / "channels" / "http.json").is_file()


async def test_scopes_have_independent_ttls(
    cache_backend: FileSystemCacheBackend,
) -> None:
    """Test a short-TTL scope expiring while a long-TTL scope persists."""
    await cache_backend.set(
        "channels/cli.json",
        json.dumps({"version": CHANNEL_CACHE_VERSION, "channels": [{"a": 1}]}).encode(),
        ttl=0.05,
    )
    await cache_backend.set(
        "channels/http.json",
        json.dumps({"version": CHANNEL_CACHE_VERSION, "channels": [{"b": 2}]}).encode(),
        ttl=60,
    )
    await asyncio.sleep(0.1)
    assert await load_channels_cache("cli") is None
    assert await load_channels_cache("http") == [{"b": 2}]


async def test_default_scope_is_cli(
    cache_backend: FileSystemCacheBackend,
) -> None:
    """Test load_channels_cache defaulting to the CLI scope."""
    await store_channels_cache("cli", [{"a": 1}])
    assert await load_channels_cache() == [{"a": 1}]


async def test_store_channels_cache_writes_http_ttl_sidecar(
    cache_backend: FileSystemCacheBackend,
) -> None:
    """Test store_channels_cache writing the HTTP scope's TTL sidecar."""
    await store_channels_cache("http", [{"a": 1}])
    meta = json.loads(
        (cache_backend.client.root / "channels" / "http.json.meta").read_text()
    )
    assert meta["expires"] > 0
    assert CHANNEL_CACHE_TTL_HTTP == 1 * 60 * 60


async def test_http_scope_expires_before_cli_scope(
    cache_backend: FileSystemCacheBackend,
) -> None:
    """Test an http entry expiring while the same-aged cli entry persists."""
    for scope in ("http", "cli"):
        await store_channels_cache(scope, [{"a": 1}])
    # age the http entry past its TTL by shrinking its sidecar expiry
    meta_path = cache_backend.client.root / "channels" / "http.json.meta"
    meta = json.loads(meta_path.read_text())
    meta["expires"] = 0
    meta_path.write_text(json.dumps(meta))
    assert await load_channels_cache("http") is None
    assert await load_channels_cache("cli") == [{"a": 1}]
