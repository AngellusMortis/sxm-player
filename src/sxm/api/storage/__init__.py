"""Storage backends: cache, secrets, and files, filesystem by default."""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING

from sxm.api.clients.filesystem import FileSystemClient
from sxm.api.storage.base import CacheBackend, SecretsBackend, StorageBackend
from sxm.api.storage.file import (
    FileSystemCacheBackend,
    FileSystemSecretsBackend,
    FileSystemStorageBackend,
)
from sxm.api.storage.paths import (
    cache_root,
    configure,
    configure_profile,
    current_profile,
    files_root,
    secrets_root,
)

if TYPE_CHECKING:
    from sxm.api.storage.keyring import KeyringSecretsBackend
    from sxm.api.storage.kubernetes import KubernetesSecretsBackend
    from sxm.api.storage.redis import RedisCacheBackend

__all__ = [
    "CacheBackend",
    "FileSystemCacheBackend",
    "FileSystemClient",
    "FileSystemSecretsBackend",
    "FileSystemStorageBackend",
    "KeyringSecretsBackend",
    "KubernetesSecretsBackend",
    "RedisCacheBackend",
    "SecretsBackend",
    "StorageBackend",
    "configure",
    "configure_profile",
    "current_profile",
    "get_cache_backend",
    "get_filesystem_storage_backend",
    "get_processed_storage_backend",
    "get_secrets_backend",
    "get_storage_backend",
]

_LOGGER = logging.getLogger(__name__)


def get_cache_backend() -> CacheBackend:
    """Return the cache backend selected by `SXM_CACHE_BACKEND`."""
    backend = os.environ.get("SXM_CACHE_BACKEND", "filesystem")
    if backend == "filesystem":
        return FileSystemCacheBackend(FileSystemClient(cache_root()))
    if backend in ("redis", "valkey"):
        import redis.asyncio  # noqa: PLC0415

        from sxm.api.storage.redis import RedisCacheBackend  # noqa: PLC0415

        url = os.environ.get("SXM_CACHE_URL", "redis://localhost:6379/0")
        return RedisCacheBackend(redis.asyncio.from_url(url, decode_responses=False))
    msg = f"unknown cache backend {backend!r} (valid: filesystem, redis, valkey)"
    raise ValueError(msg)


def _keyring_service(profile: str) -> str:
    """Return the keyring service name for `profile`."""
    from sxm.api.storage.keyring import DEFAULT_SERVICE  # noqa: PLC0415

    if profile == "default":
        return DEFAULT_SERVICE
    return f"{DEFAULT_SERVICE}:{profile}"


def get_secrets_backend(profile: str | None = None) -> SecretsBackend:
    """
    Return the secrets backend selected by `SXM_SECRETS_BACKEND`.

    `profile` (or the process/env profile when None) isolates the auth
    store: filesystem secrets live under `<secrets_root>/<profile>/` and
    keyring secrets under the `sxm-player:<profile>` service; the default
    profile keeps the historical layout (`<secrets_root>/`, service
    `sxm-player`).
    """
    from sxm.api.storage.paths import validate_profile  # noqa: PLC0415

    name = validate_profile(profile if profile is not None else current_profile())
    backend = os.environ.get("SXM_SECRETS_BACKEND")
    if backend is None:
        from sxm.api.storage.keyring import (  # noqa: PLC0415
            KeyringSecretsBackend,
            is_keyring_supported,
        )

        service = _keyring_service(name)
        if is_keyring_supported(service=service):
            return KeyringSecretsBackend(service=service)
        backend = "filesystem"
    if backend == "filesystem":
        if "SXM_SECRETS_QUIET" not in os.environ:
            _LOGGER.warning(
                "filesystem secrets backend is insecure: secrets are stored as "
                "plaintext files. Set SXM_SECRETS_BACKEND=keyring (or another "
                "backend) or resolve the issues with KeyringSecretsBackend "
                "(see https://angellusmortis.github.io/sxm-player/storage/secrets/keyring/) "  # noqa: E501
                "so secrets use the system keyring instead"
            )
        root = secrets_root() if name == "default" else secrets_root() / name
        return FileSystemSecretsBackend(
            FileSystemClient(root, dir_mode=0o700, file_mode=0o600)
        )
    if backend == "keyring":
        from sxm.api.storage.keyring import KeyringSecretsBackend  # noqa: PLC0415

        return KeyringSecretsBackend(service=_keyring_service(name))
    if backend == "kubernetes":
        from sxm.api.storage.kubernetes import KubernetesSecretsBackend  # noqa: PLC0415

        namespace = os.environ.get("SXM_SECRETS_NAMESPACE", "default")
        secret_name = "sxm-player" if name == "default" else f"sxm-player-{name}"
        return KubernetesSecretsBackend(namespace=namespace, name=secret_name)
    msg = (
        f"unknown secrets backend {backend!r} (valid: filesystem, keyring, kubernetes)"
    )
    raise ValueError(msg)


def get_filesystem_storage_backend(folder: str) -> FileSystemStorageBackend:
    """
    Return a filesystem storage backend rooted at `folder`.

    Always filesystem: used for `archive`/`streams`, which ignore
    `SXM_STORAGE_BACKEND` by design.
    """
    return FileSystemStorageBackend(FileSystemClient(folder))


def _select_storage_backend(folder: str) -> StorageBackend:
    """Select a storage backend for `folder` from `SXM_STORAGE_BACKEND`."""
    backend = os.environ.get("SXM_STORAGE_BACKEND", "filesystem")
    if backend == "filesystem":
        return FileSystemStorageBackend(FileSystemClient(folder))
    msg = f"unknown storage backend {backend!r}"
    raise ValueError(msg)


def get_processed_storage_backend(processed_folder: str) -> StorageBackend:
    """Return the `SXM_STORAGE_BACKEND` backend rooted at `processed_folder`."""
    return _select_storage_backend(processed_folder)


def get_storage_backend() -> StorageBackend:
    """Return the storage backend selected by `SXM_STORAGE_BACKEND`."""
    return _select_storage_backend(str(files_root()))


def __getattr__(name: str) -> object:
    if name == "RedisCacheBackend":
        from sxm.api.storage.redis import RedisCacheBackend  # noqa: PLC0415

        return RedisCacheBackend
    if name == "KeyringSecretsBackend":
        from sxm.api.storage.keyring import KeyringSecretsBackend  # noqa: PLC0415

        return KeyringSecretsBackend
    if name == "KubernetesSecretsBackend":
        from sxm.api.storage.kubernetes import KubernetesSecretsBackend  # noqa: PLC0415

        return KubernetesSecretsBackend
    raise AttributeError(name)
