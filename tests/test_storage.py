"""Tests for the storage backends in `sxm.api.storage`."""

from __future__ import annotations

import asyncio
import json
import stat
import time
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

import pytest

from sxm.api.storage import (
    CacheBackend,
    FileSystemCacheBackend,
    FileSystemSecretsBackend,
    SecretsBackend,
    configure,
    get_cache_backend,
    get_secrets_backend,
    storage_root,
)


def _make_cache_backend(tmp_path: Path) -> CacheBackend:
    return FileSystemCacheBackend(tmp_path / "cache")


def _make_secrets_backend(tmp_path: Path) -> SecretsBackend:
    return FileSystemSecretsBackend(tmp_path / "secrets")


@pytest.fixture(
    name="backend_factory", params=[_make_cache_backend, _make_secrets_backend]
)
def backend_factory_fixture(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Callable[[], Any]:
    """Provide one backend factory per parameter (cache and secrets)."""
    factory: Callable[[Path], CacheBackend | SecretsBackend] = cast(
        "Callable[[Path], CacheBackend | SecretsBackend]", request.param
    )

    def build() -> CacheBackend | SecretsBackend:
        return factory(tmp_path)

    return build


async def test_backend_set_get_round_trips(backend_factory: Callable[[], Any]) -> None:
    """Test a backend's set/get round-tripping bytes."""
    backend = backend_factory()
    await backend.set("k", b"\x00\xff binary")
    assert await backend.get("k") == b"\x00\xff binary"


async def test_backend_get_missing_key_returns_none(
    backend_factory: Callable[[], Any],
) -> None:
    """Test a backend returning None for a missing key."""
    assert await backend_factory().get("absent") is None


async def test_backend_set_overwrites(backend_factory: Callable[[], Any]) -> None:
    """Test a backend overwriting an existing value."""
    backend = backend_factory()
    await backend.set("k", b"first")
    await backend.set("k", b"second")
    assert await backend.get("k") == b"second"


async def test_backend_delete_removes_entry(backend_factory: Callable[[], Any]) -> None:
    """Test a backend deleting an entry."""
    backend = backend_factory()
    await backend.set("k", b"value")
    await backend.delete("k")
    assert await backend.get("k") is None


async def test_backend_delete_of_missing_key_is_a_noop(
    backend_factory: Callable[[], Any],
) -> None:
    """Test a backend deleting a missing key without error."""
    await backend_factory().delete("absent")


async def test_backend_exists_reflects_presence(
    backend_factory: Callable[[], Any],
) -> None:
    """Test a backend's exists tracking presence."""
    backend = backend_factory()
    assert await backend.exists("k") is False
    await backend.set("k", b"value")
    assert await backend.exists("k") is True
    await backend.delete("k")
    assert await backend.exists("k") is False


async def test_backend_nested_keys_are_allowed(tmp_path: Path) -> None:
    """Test a backend storing a nested key under the root."""
    backend = FileSystemCacheBackend(tmp_path / "cache")
    await backend.set("hls/key-123", b"key-bytes")
    assert await backend.get("hls/key-123") == b"key-bytes"
    assert (tmp_path / "cache" / "hls" / "key-123").is_file()


@pytest.mark.parametrize(
    "key",
    ["", "/absolute", "a/../b", "../escape", "a//b", "./dot", "a\\b", "a\x00b"],
)
async def test_filesystem_key_validation_rejects_unsafe_keys(
    tmp_path: Path, key: str
) -> None:
    """Test a filesystem backend rejecting unsafe keys."""
    backend = FileSystemCacheBackend(tmp_path / "cache")
    with pytest.raises(ValueError, match="storage key"):
        await backend.set(key, b"value")


async def test_filesystem_key_validation_rejects_meta_suffix(tmp_path: Path) -> None:
    """Test a filesystem backend rejecting a .meta key."""
    backend = FileSystemCacheBackend(tmp_path / "cache")
    with pytest.raises(ValueError, match=r"\.meta"):
        await backend.set("channels.json.meta", b"value")


async def test_filesystem_symlink_escape_is_rejected(tmp_path: Path) -> None:
    """Test a filesystem backend rejecting a symlinked parent escaping the root."""
    root = tmp_path / "cache"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    backend = FileSystemCacheBackend(root)
    with pytest.raises(ValueError, match="resolves outside"):
        await backend.set("link/value", b"data")


async def test_filesystem_atomic_replace_leaves_no_temp_files(tmp_path: Path) -> None:
    """Test a filesystem write leaving no temp file behind."""
    backend = FileSystemCacheBackend(tmp_path / "cache")
    await backend.set("k", b"value")
    assert sorted(p.name for p in (tmp_path / "cache").iterdir()) == ["k"]


async def test_filesystem_cache_applies_modes(tmp_path: Path) -> None:
    """Test the cache backend applying 0755/0644 modes."""
    backend = FileSystemCacheBackend(tmp_path / "cache")
    await backend.set("nested/k", b"value")
    assert stat.S_IMODE((tmp_path / "cache").stat().st_mode) == 0o755
    assert stat.S_IMODE((tmp_path / "cache" / "nested").stat().st_mode) == 0o755
    assert stat.S_IMODE((tmp_path / "cache" / "nested" / "k").stat().st_mode) == 0o644


async def test_filesystem_cache_existing_root_is_never_chmodded(tmp_path: Path) -> None:
    """Test the cache backend leaving an existing root's mode alone."""
    root = tmp_path / "cache"
    root.mkdir(mode=0o700)
    await FileSystemCacheBackend(root).set("k", b"value")
    assert stat.S_IMODE(root.stat().st_mode) == 0o700


async def test_cache_ttl_expires_per_entry(tmp_path: Path) -> None:
    """Test a cache entry reading as None once its TTL passes."""
    backend = FileSystemCacheBackend(tmp_path / "cache")
    await backend.set("k", b"value", ttl=0.05)
    assert await backend.get("k") == b"value"
    await asyncio.sleep(0.1)
    assert await backend.get("k") is None
    assert await backend.exists("k") is False


async def test_cache_default_ttl_applies_when_no_entry_ttl(tmp_path: Path) -> None:
    """Test a cache backend's default TTL expiring an entry."""
    backend = FileSystemCacheBackend(tmp_path / "cache", default_ttl=0.05)
    await backend.set("k", b"value")
    await asyncio.sleep(0.1)
    assert await backend.get("k") is None


async def test_cache_entry_ttl_overrides_default_ttl(tmp_path: Path) -> None:
    """Test an entry TTL winning over the backend's default TTL."""
    backend = FileSystemCacheBackend(tmp_path / "cache", default_ttl=0.05)
    await backend.set("k", b"value", ttl=10)
    await asyncio.sleep(0.1)
    assert await backend.get("k") == b"value"


async def test_cache_no_ttl_entries_persist(tmp_path: Path) -> None:
    """Test a cache entry without a TTL persisting."""
    backend = FileSystemCacheBackend(tmp_path / "cache")
    await backend.set("k", b"value")
    assert (tmp_path / "cache" / "k.meta").exists() is False
    assert await backend.get("k") == b"value"


async def test_cache_expired_entry_is_evicted(tmp_path: Path) -> None:
    """Test an expired cache entry being evicted on access."""
    backend = FileSystemCacheBackend(tmp_path / "cache")
    await backend.set("k", b"value", ttl=0.05)
    await asyncio.sleep(0.1)
    assert await backend.get("k") is None
    assert (tmp_path / "cache" / "k").exists() is False
    assert (tmp_path / "cache" / "k.meta").exists() is False


async def test_cache_lenient_on_unwritable_directory(tmp_path: Path) -> None:
    """Test the cache backend swallowing an unwritable directory."""
    backend = FileSystemCacheBackend(tmp_path / "cache")
    # a parent that is a file makes every write raise OSError
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / "blocker").write_bytes(b"")
    await backend.set("blocker/k", b"value")
    assert await backend.get("blocker/k") is None


async def test_secrets_applies_0600_0700_modes(tmp_path: Path) -> None:
    """Test the secrets backend applying 0600/0700 modes."""
    backend = FileSystemSecretsBackend(tmp_path / "secrets")
    await backend.set("credentials.json", b"{}")
    assert stat.S_IMODE((tmp_path / "secrets").stat().st_mode) == 0o700
    assert (
        stat.S_IMODE((tmp_path / "secrets" / "credentials.json").stat().st_mode)
        == 0o600
    )


async def test_secrets_strict_on_unwritable_directory(tmp_path: Path) -> None:
    """Test the secrets backend raising on an unwritable directory."""
    backend = FileSystemSecretsBackend(tmp_path / "secrets")
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "blocker").write_bytes(b"")
    with pytest.raises(OSError, match="File exists"):
        await backend.set("blocker/k", b"value")


async def test_secrets_get_raises_on_unreadable_file(tmp_path: Path) -> None:
    """Test the secrets backend raising on a permission error."""
    backend = FileSystemSecretsBackend(tmp_path / "secrets")
    await backend.set("k", b"value")
    (tmp_path / "secrets" / "k").chmod(0o000)
    try:
        with pytest.raises(PermissionError):
            await backend.get("k")
    finally:
        (tmp_path / "secrets" / "k").chmod(0o600)


async def test_storage_root_prefers_process_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test storage_root preferring the process override."""
    monkeypatch.setenv("SXM_CACHE_DIR", str(tmp_path / "env"))
    configure(tmp_path / "override")
    try:
        assert storage_root() == (tmp_path / "override").resolve()
    finally:
        configure(None)


async def test_storage_root_uses_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test storage_root using SXM_CACHE_DIR."""
    monkeypatch.setenv("SXM_CACHE_DIR", str(tmp_path / "env"))
    assert storage_root() == (tmp_path / "env").resolve()


async def test_storage_root_expands_tilde(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test storage_root expanding a ~-prefixed SXM_CACHE_DIR."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SXM_CACHE_DIR", "~/storage")
    assert storage_root() == (tmp_path / "storage").resolve()


async def test_storage_root_rejects_relative_env_var(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test storage_root rejecting a relative SXM_CACHE_DIR."""
    monkeypatch.setenv("SXM_CACHE_DIR", "relative/path")
    with pytest.raises(ValueError, match="absolute"):
        storage_root()


async def test_storage_root_defaults_to_platformdirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test storage_root falling back to platformdirs."""
    monkeypatch.delenv("SXM_CACHE_DIR", raising=False)
    monkeypatch.setattr(
        "sxm.api.storage.paths.platformdirs.user_cache_dir",
        lambda app_name: str(tmp_path / "platform" / app_name),
    )
    assert storage_root() == (tmp_path / "platform" / "sxm-player").resolve()


async def test_factories_return_filesystem_backends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test the factories returning filesystem backends at the resolved root."""
    monkeypatch.setenv("SXM_CACHE_DIR", str(tmp_path / "root"))
    cache = get_cache_backend()
    secrets = get_secrets_backend()
    assert isinstance(cache, FileSystemCacheBackend)
    assert isinstance(secrets, FileSystemSecretsBackend)
    assert cache.root == (tmp_path / "root" / "cache").resolve()
    assert secrets.root == (tmp_path / "root" / "secrets").resolve()


async def test_cache_meta_sidecar_persists_expiry(tmp_path: Path) -> None:
    """Test the cache backend writing a .meta sidecar with the expiry."""
    backend = FileSystemCacheBackend(tmp_path / "cache")
    await backend.set("k", b"value", ttl=60)
    payload = json.loads((tmp_path / "cache" / "k.meta").read_text())
    assert payload["expires"] > time.time()
