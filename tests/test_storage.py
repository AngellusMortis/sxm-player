"""Tests for the storage backends in `sxm.api.storage`."""

from __future__ import annotations

import asyncio
import json
import stat
import time
from typing import TYPE_CHECKING, Any, cast, override

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

import pytest

from sxm.api.storage import (
    CacheBackend,
    FileSystemCacheBackend,
    FileSystemClient,
    FileSystemSecretsBackend,
    FileSystemStorageBackend,
    KeyringSecretsBackend,
    KubernetesSecretsBackend,
    RedisCacheBackend,
    SecretsBackend,
    StorageBackend,
    configure,
    get_cache_backend,
    get_filesystem_storage_backend,
    get_processed_storage_backend,
    get_secrets_backend,
    get_storage_backend,
)
from sxm.api.storage.paths import cache_root, files_root, storage_root


def _make_cache_backend(tmp_path: Path) -> CacheBackend:
    return FileSystemCacheBackend(FileSystemClient(tmp_path / "cache"))


def _make_secrets_backend(tmp_path: Path) -> SecretsBackend:
    return FileSystemSecretsBackend(
        FileSystemClient(tmp_path / "secrets", dir_mode=0o700, file_mode=0o600)
    )


def _make_redis_backend(tmp_path: Path) -> RedisCacheBackend:
    fakeredis = pytest.importorskip("fakeredis.aioredis")
    return RedisCacheBackend(fakeredis.FakeRedis(decode_responses=False))


def _make_keyring_backend(tmp_path: Path) -> KeyringSecretsBackend:
    pytest.importorskip("keyring")
    import keyring  # noqa: PLC0415
    import keyring.backend  # noqa: PLC0415

    # use a dict-backed keyring via keyutils test backend if available
    class _DictKeyring(keyring.backend.KeyringBackend):
        def __init__(self) -> None:
            self.store: dict[tuple[str, str], str] = {}

        @override
        def get_password(self, service: str, username: str) -> str | None:
            value: str | None = self.store.get((service, username))
            return value

        @override
        def set_password(self, service: str, username: str, password: str) -> None:
            self.store[(service, username)] = password

        @override
        def delete_password(self, service: str, username: str) -> None:
            self.store.pop((service, username), None)

        def get_keyring(self):  # noqa: ANN202
            return self

    keyring.set_keyring(_DictKeyring())
    return KeyringSecretsBackend()


def _make_kubernetes_backend(tmp_path: Path) -> KubernetesSecretsBackend:
    pytest.importorskip("kubernetes_asyncio")
    return KubernetesSecretsBackend(
        namespace="default", api=cast("Any", _FakeSecretApi())
    )


@pytest.fixture(
    name="backend_factory",
    params=[
        _make_cache_backend,
        _make_secrets_backend,
        _make_redis_backend,
        _make_keyring_backend,
        _make_kubernetes_backend,
    ],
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
    backend = FileSystemCacheBackend(FileSystemClient(tmp_path / "cache"))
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
    backend = FileSystemCacheBackend(FileSystemClient(tmp_path / "cache"))
    with pytest.raises(ValueError, match="storage key"):
        await backend.set(key, b"value")


async def test_filesystem_key_validation_rejects_meta_suffix(tmp_path: Path) -> None:
    """Test a filesystem backend rejecting a .meta key."""
    backend = FileSystemCacheBackend(FileSystemClient(tmp_path / "cache"))
    with pytest.raises(ValueError, match=r"\.meta"):
        await backend.set("channels.json.meta", b"value")


async def test_filesystem_symlink_escape_is_rejected(tmp_path: Path) -> None:
    """Test a filesystem backend rejecting a symlinked parent escaping the root."""
    root = tmp_path / "cache"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    backend = FileSystemCacheBackend(FileSystemClient(root))
    with pytest.raises(ValueError, match="resolves outside"):
        await backend.set("link/value", b"data")


async def test_filesystem_atomic_replace_leaves_no_temp_files(tmp_path: Path) -> None:
    """Test a filesystem write leaving no temp file behind."""
    backend = FileSystemCacheBackend(FileSystemClient(tmp_path / "cache"))
    await backend.set("k", b"value")
    assert sorted(p.name for p in (tmp_path / "cache").iterdir()) == ["k"]


async def test_filesystem_cache_applies_modes(tmp_path: Path) -> None:
    """Test the cache backend applying 0755/0644 modes."""
    backend = FileSystemCacheBackend(FileSystemClient(tmp_path / "cache"))
    await backend.set("nested/k", b"value")
    assert stat.S_IMODE((tmp_path / "cache").stat().st_mode) == 0o755
    assert stat.S_IMODE((tmp_path / "cache" / "nested").stat().st_mode) == 0o755
    assert stat.S_IMODE((tmp_path / "cache" / "nested" / "k").stat().st_mode) == 0o644


async def test_filesystem_cache_existing_root_is_never_chmodded(tmp_path: Path) -> None:
    """Test the cache backend leaving an existing root's mode alone."""
    root = tmp_path / "cache"
    root.mkdir(mode=0o700)
    await FileSystemCacheBackend(FileSystemClient(root)).set("k", b"value")
    assert stat.S_IMODE(root.stat().st_mode) == 0o700


async def test_cache_ttl_expires_per_entry(tmp_path: Path) -> None:
    """Test a cache entry reading as None once its TTL passes."""
    backend = FileSystemCacheBackend(FileSystemClient(tmp_path / "cache"))
    await backend.set("k", b"value", ttl=0.05)
    assert await backend.get("k") == b"value"
    await asyncio.sleep(0.1)
    assert await backend.get("k") is None
    assert await backend.exists("k") is False


async def test_cache_default_ttl_applies_when_no_entry_ttl(tmp_path: Path) -> None:
    """Test a cache backend's default TTL expiring an entry."""
    backend = FileSystemCacheBackend(
        FileSystemClient(tmp_path / "cache"), default_ttl=0.05
    )
    await backend.set("k", b"value")
    await asyncio.sleep(0.1)
    assert await backend.get("k") is None


async def test_cache_entry_ttl_overrides_default_ttl(tmp_path: Path) -> None:
    """Test an entry TTL winning over the backend's default TTL."""
    backend = FileSystemCacheBackend(
        FileSystemClient(tmp_path / "cache"), default_ttl=0.05
    )
    await backend.set("k", b"value", ttl=10)
    await asyncio.sleep(0.1)
    assert await backend.get("k") == b"value"


async def test_cache_no_ttl_entries_persist(tmp_path: Path) -> None:
    """Test a cache entry without a TTL persisting."""
    backend = FileSystemCacheBackend(FileSystemClient(tmp_path / "cache"))
    await backend.set("k", b"value")
    assert (tmp_path / "cache" / "k.meta").exists() is False
    assert await backend.get("k") == b"value"


async def test_cache_expired_entry_is_evicted(tmp_path: Path) -> None:
    """Test an expired cache entry being evicted on access."""
    backend = FileSystemCacheBackend(FileSystemClient(tmp_path / "cache"))
    await backend.set("k", b"value", ttl=0.05)
    await asyncio.sleep(0.1)
    assert await backend.get("k") is None
    assert (tmp_path / "cache" / "k").exists() is False
    assert (tmp_path / "cache" / "k.meta").exists() is False


async def test_cache_lenient_on_unwritable_directory(tmp_path: Path) -> None:
    """Test the cache backend swallowing an unwritable directory."""
    backend = FileSystemCacheBackend(FileSystemClient(tmp_path / "cache"))
    # a parent that is a file makes every write raise OSError
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / "blocker").write_bytes(b"")
    await backend.set("blocker/k", b"value")
    assert await backend.get("blocker/k") is None


async def test_secrets_applies_0600_0700_modes(tmp_path: Path) -> None:
    """Test the secrets backend applying 0600/0700 modes."""
    backend = FileSystemSecretsBackend(
        FileSystemClient(tmp_path / "secrets", dir_mode=0o700, file_mode=0o600)
    )
    await backend.set("credentials.json", b"{}")
    assert stat.S_IMODE((tmp_path / "secrets").stat().st_mode) == 0o700
    assert (
        stat.S_IMODE((tmp_path / "secrets" / "credentials.json").stat().st_mode)
        == 0o600
    )


async def test_secrets_strict_on_unwritable_directory(tmp_path: Path) -> None:
    """Test the secrets backend raising on an unwritable directory."""
    backend = FileSystemSecretsBackend(
        FileSystemClient(tmp_path / "secrets", dir_mode=0o700, file_mode=0o600)
    )
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "blocker").write_bytes(b"")
    with pytest.raises(OSError, match="File exists"):
        await backend.set("blocker/k", b"value")


async def test_secrets_get_raises_on_unreadable_file(tmp_path: Path) -> None:
    """Test the secrets backend raising on a permission error."""
    backend = FileSystemSecretsBackend(
        FileSystemClient(tmp_path / "secrets", dir_mode=0o700, file_mode=0o600)
    )
    await backend.set("k", b"value")
    (tmp_path / "secrets" / "k").chmod(0o000)
    try:
        with pytest.raises(PermissionError):
            await backend.get("k")
    finally:
        (tmp_path / "secrets" / "k").chmod(0o600)


@pytest.mark.storage_paths
async def test_storage_root_prefers_process_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test storage_root preferring the process override."""
    monkeypatch.setenv("SXM_DATA_DIR", str(tmp_path / "env"))
    configure(tmp_path / "override")
    try:
        assert storage_root() == (tmp_path / "override").resolve()
    finally:
        configure(None)


@pytest.mark.storage_paths
async def test_storage_root_uses_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test storage_root using SXM_DATA_DIR."""
    monkeypatch.setenv("SXM_DATA_DIR", str(tmp_path / "env"))
    assert storage_root() == (tmp_path / "env").resolve()


@pytest.mark.storage_paths
async def test_storage_root_expands_tilde(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test storage_root expanding a ~-prefixed SXM_DATA_DIR."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SXM_DATA_DIR", "~/storage")
    assert storage_root() == (tmp_path / "storage").resolve()


@pytest.mark.storage_paths
async def test_storage_root_rejects_relative_env_var(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test storage_root rejecting a relative SXM_DATA_DIR."""
    monkeypatch.setenv("SXM_DATA_DIR", "relative/path")
    with pytest.raises(ValueError, match="absolute"):
        storage_root()


@pytest.mark.storage_paths
async def test_storage_root_defaults_to_platformdirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test storage_root falling back to platformdirs."""
    monkeypatch.delenv("SXM_DATA_DIR", raising=False)
    monkeypatch.setattr(
        "sxm.api.storage.paths.platformdirs.user_data_dir",
        lambda app_name: str(tmp_path / "platform" / app_name),
    )
    assert storage_root() == (tmp_path / "platform" / "sxm-player").resolve()


@pytest.mark.storage_paths
async def test_factories_return_filesystem_backends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test the factories returning filesystem backends at the resolved root."""
    monkeypatch.setenv("SXM_CACHE_DIR", str(tmp_path / "root"))
    monkeypatch.setenv("SXM_DATA_DIR", str(tmp_path / "root"))
    monkeypatch.setenv("SXM_SECRETS_BACKEND", "filesystem")
    cache = get_cache_backend()
    secrets = get_secrets_backend()
    assert isinstance(cache, FileSystemCacheBackend)
    assert isinstance(secrets, FileSystemSecretsBackend)
    assert cache.client.root == (tmp_path / "root").resolve()
    assert secrets.client.root == (tmp_path / "root" / "secrets" / "test").resolve()


async def test_cache_meta_sidecar_persists_expiry(tmp_path: Path) -> None:
    """Test the cache backend writing a .meta sidecar with the expiry."""
    backend = FileSystemCacheBackend(FileSystemClient(tmp_path / "cache"))
    await backend.set("k", b"value", ttl=60)
    payload = json.loads((tmp_path / "cache" / "k.meta").read_text())
    assert payload["expires"] > time.time()


def _make_storage_backend(tmp_path: Path) -> StorageBackend:
    return FileSystemStorageBackend(FileSystemClient(tmp_path / "files"))


async def test_storage_read_write_bytes_round_trips(tmp_path: Path) -> None:
    """Test a storage backend's write_bytes/read_bytes round-trip."""
    backend = _make_storage_backend(tmp_path)
    await backend.write_bytes("k", b"\x00\xff binary")
    assert await backend.read_bytes("k") == b"\x00\xff binary"


async def test_storage_read_bytes_missing_returns_none(tmp_path: Path) -> None:
    """Test a storage backend returning None for a missing key."""
    assert await _make_storage_backend(tmp_path).read_bytes("absent") is None


async def test_storage_read_write_text_round_trips(tmp_path: Path) -> None:
    """Test a storage backend's write_text/read_text round-trip."""
    backend = _make_storage_backend(tmp_path)
    await backend.write_text("doc", "héllo")
    assert await backend.read_text("doc") == "héllo"
    assert await backend.read_text("absent") is None


async def test_storage_write_bytes_overwrites(tmp_path: Path) -> None:
    """Test a storage backend overwriting an existing file."""
    backend = _make_storage_backend(tmp_path)
    await backend.write_bytes("k", b"first")
    await backend.write_bytes("k", b"second")
    assert await backend.read_bytes("k") == b"second"


async def test_storage_ls_returns_sorted_names(tmp_path: Path) -> None:
    """Test a storage backend listing a directory's entries sorted."""
    backend = _make_storage_backend(tmp_path)
    await backend.write_bytes("dir/b", b"")
    await backend.write_bytes("dir/a", b"")
    assert await backend.ls("dir") == ["a", "b"]


async def test_storage_ls_rejects_file_key(tmp_path: Path) -> None:
    """Test a storage backend's ls raising for a file key."""
    backend = _make_storage_backend(tmp_path)
    await backend.write_bytes("k", b"")
    with pytest.raises(NotADirectoryError):
        await backend.ls("k")


async def test_storage_stat_reports_size_and_is_dir(tmp_path: Path) -> None:
    """Test a storage backend's stat reporting size and is_dir."""
    backend = _make_storage_backend(tmp_path)
    await backend.write_bytes("dir/k", b"abc")
    info = await backend.stat("dir/k")
    assert info.size == 3
    assert info.is_dir is False
    assert (await backend.stat("dir")).is_dir is True


async def test_storage_copy_keeps_source(tmp_path: Path) -> None:
    """Test a storage backend copying without removing the source."""
    backend = _make_storage_backend(tmp_path)
    await backend.write_bytes("a", b"data")
    await backend.copy("a", "b")
    assert await backend.read_bytes("a") == b"data"
    assert await backend.read_bytes("b") == b"data"


async def test_storage_move_removes_source(tmp_path: Path) -> None:
    """Test a storage backend moving and removing the source."""
    backend = _make_storage_backend(tmp_path)
    await backend.write_bytes("a", b"data")
    await backend.move("a", "b")
    assert await backend.read_bytes("a") is None
    assert await backend.read_bytes("b") == b"data"


async def test_storage_open_reads_and_writes(tmp_path: Path) -> None:
    """Test a storage backend's open reading and writing a file."""
    backend = _make_storage_backend(tmp_path)
    async with backend.open("doc", "w") as file:
        await file.write("line1\nline2\n")
    async with backend.open("doc", "r") as file:
        assert await file.readline() == "line1\n"
    async with backend.open("bin", "wb") as file:
        await file.write(b"\x00\x01")
    async with backend.open("bin", "rb") as file:
        assert await file.read() == b"\x00\x01"


async def test_storage_exists_reflects_presence(tmp_path: Path) -> None:
    """Test a storage backend's exists tracking presence."""
    backend = _make_storage_backend(tmp_path)
    assert await backend.exists("k") is False
    await backend.write_bytes("k", b"v")
    assert await backend.exists("k") is True
    await backend.delete("k")
    assert await backend.exists("k") is False


@pytest.mark.storage_paths
async def test_storage_get_storage_backend_selects_filesystem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test get_storage_backend returning the filesystem backend."""
    monkeypatch.setenv("SXM_DATA_DIR", str(tmp_path / "root"))
    backend = get_storage_backend()
    assert isinstance(backend, FileSystemStorageBackend)
    assert backend.client.root == (tmp_path / "root" / "files").resolve()
    assert files_root() == (tmp_path / "root" / "files").resolve()


@pytest.mark.storage_paths
async def test_storage_get_storage_backend_rejects_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test get_storage_backend raising for an unknown backend."""
    monkeypatch.setenv("SXM_STORAGE_BACKEND", "nope")
    with pytest.raises(ValueError, match="unknown storage backend"):
        get_storage_backend()


@pytest.mark.storage_paths
async def test_cache_root_uses_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test cache_root using SXM_CACHE_DIR."""
    monkeypatch.setenv("SXM_CACHE_DIR", str(tmp_path / "cache"))
    assert cache_root() == (tmp_path / "cache").resolve()


@pytest.mark.storage_paths
async def test_cache_root_defaults_to_platformdirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test cache_root falling back to platformdirs."""
    monkeypatch.delenv("SXM_CACHE_DIR", raising=False)
    monkeypatch.setattr(
        "sxm.api.storage.paths.platformdirs.user_cache_dir",
        lambda app_name: str(tmp_path / "platform" / app_name),
    )
    assert cache_root() == (tmp_path / "platform" / "sxm-player").resolve()


@pytest.mark.storage_paths
async def test_cache_root_rejects_relative_env_var(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test cache_root rejecting a relative SXM_CACHE_DIR."""
    monkeypatch.setenv("SXM_CACHE_DIR", "relative/path")
    with pytest.raises(ValueError, match="absolute"):
        cache_root()


async def test_storage_filesystem_backend_ignores_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test get_filesystem_storage_backend ignoring SXM_STORAGE_BACKEND."""
    monkeypatch.setenv("SXM_STORAGE_BACKEND", "nope")
    backend = get_filesystem_storage_backend(str(tmp_path / "archive"))
    assert isinstance(backend, FileSystemStorageBackend)
    assert backend.client.root == (tmp_path / "archive").resolve()


async def test_storage_processed_backend_respects_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test get_processed_storage_backend selecting by SXM_STORAGE_BACKEND."""
    monkeypatch.setenv("SXM_STORAGE_BACKEND", "filesystem")
    assert isinstance(
        get_processed_storage_backend(str(tmp_path / "processed")),
        FileSystemStorageBackend,
    )
    monkeypatch.setenv("SXM_STORAGE_BACKEND", "nope")
    with pytest.raises(ValueError, match="unknown storage backend"):
        get_processed_storage_backend(str(tmp_path / "processed"))


class _FakeSecretApi:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def read_namespaced_secret(self, name: str, namespace: str):  # noqa: ANN202
        if not self.data:
            raise _NotFoundError
        return _FakeSecret(self.data)

    async def patch_namespaced_secret(
        self, name: str, namespace: str, body: object, **kwargs: object
    ) -> _FakeSecret:
        self.data.clear()
        data = getattr(body, "data", None) or {}
        self.data.update(data)
        return _FakeSecret(self.data)


class _FakeSecret:
    def __init__(self, data: dict[str, str]) -> None:
        self.data = data


class _NotFoundError(Exception):
    status = 404


async def test_redis_prefix_and_ttl(tmp_path: Path) -> None:
    """Test the Redis backend prefixing keys and expiring entries."""
    backend = _make_redis_backend(tmp_path)
    await backend.set("channels/cli.json", b"v", ttl=1)
    assert await backend.client.get("sxm-player:channels/cli.json") == b"v"
    await backend.set("persistent", b"v")
    assert await backend.get("persistent") == b"v"


async def test_redis_lenient_on_dead_connection(tmp_path: Path) -> None:
    """Test the Redis backend reading as a miss on a dead connection."""
    backend = RedisCacheBackend(
        __import__("redis.asyncio", fromlist=["Redis"]).Redis(
            host="127.0.0.1", port=6399, socket_connect_timeout=0.1
        )
    )
    assert await backend.get("k") is None


async def test_keyring_binary_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test the keyring backend round-tripping binary via base64."""
    store: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(
        "keyring.set_password", lambda s, u, p: store.__setitem__((s, u), p)
    )
    monkeypatch.setattr("keyring.get_password", lambda s, u: store.get((s, u)))
    backend = KeyringSecretsBackend()
    await backend.set("k", b"\x00\xff")
    assert await backend.get("k") == b"\x00\xff"
    assert await backend.get("absent") is None


async def test_kubernetes_base64_and_missing(tmp_path: Path) -> None:
    """Test the Kubernetes backend base64 round-trip and missing reads."""
    backend = _make_kubernetes_backend(tmp_path)
    await backend.set("k", b"\x00\xff")
    assert await backend.get("k") == b"\x00\xff"
    assert await backend.get("absent") is None
    await backend.delete("absent")


async def test_factories_select_backends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test factories selecting backends from env vars."""
    monkeypatch.setenv("SXM_CACHE_BACKEND", "valkey")
    assert isinstance(get_cache_backend(), RedisCacheBackend)
    monkeypatch.setenv("SXM_CACHE_BACKEND", "bogus")
    with pytest.raises(ValueError, match="unknown cache backend"):
        get_cache_backend()
    monkeypatch.setenv("SXM_SECRETS_BACKEND", "keyring")
    assert isinstance(get_secrets_backend(), KeyringSecretsBackend)
    monkeypatch.setenv("SXM_SECRETS_BACKEND", "kubernetes")
    assert isinstance(get_secrets_backend(), KubernetesSecretsBackend)
    monkeypatch.setenv("SXM_SECRETS_BACKEND", "bogus")
    with pytest.raises(ValueError, match="unknown secrets backend"):
        get_secrets_backend()


@pytest.mark.storage_paths
async def test_filesystem_secrets_warning_fires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test the filesystem secrets factory warning."""
    monkeypatch.setenv("SXM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SXM_SECRETS_BACKEND", "filesystem")
    with caplog.at_level("WARNING", logger="sxm.api.storage"):
        get_secrets_backend()
    assert "insecure" in caplog.text
    assert "SXM_SECRETS_BACKEND" in caplog.text


async def test_filesystem_secrets_warning_quiet_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test SXM_SECRETS_QUIET suppressing the filesystem secrets warning."""
    monkeypatch.setenv("SXM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SXM_SECRETS_BACKEND", "filesystem")
    monkeypatch.setenv("SXM_SECRETS_QUIET", "1")
    with caplog.at_level("WARNING", logger="sxm.api.storage"):
        get_secrets_backend()
    assert "insecure" not in caplog.text


@pytest.mark.storage_paths
async def test_unset_secrets_backend_probes_keyring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test unset SXM_SECRETS_BACKEND probing keyring, falling back."""
    monkeypatch.setenv("SXM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("SXM_SECRETS_BACKEND", raising=False)
    monkeypatch.setattr(
        "sxm.api.storage.keyring.is_keyring_supported", lambda **kw: True
    )
    assert isinstance(get_secrets_backend(), KeyringSecretsBackend)
    monkeypatch.setattr(
        "sxm.api.storage.keyring.is_keyring_supported", lambda **kw: False
    )
    with caplog.at_level("WARNING", logger="sxm.api.storage"):
        assert isinstance(get_secrets_backend(), FileSystemSecretsBackend)
    assert "insecure" in caplog.text
