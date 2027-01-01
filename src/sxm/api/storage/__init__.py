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
from sxm.api.storage.paths import cache_root, configure, files_root, secrets_root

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


def get_secrets_backend() -> SecretsBackend:
    """Return the secrets backend selected by `SXM_SECRETS_BACKEND`."""
    backend = os.environ.get("SXM_SECRETS_BACKEND")
    if backend is None:
        from sxm.api.storage.keyring import (  # noqa: PLC0415
            KeyringSecretsBackend,
            is_keyring_supported,
        )

        if is_keyring_supported():
            return KeyringSecretsBackend()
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
        return FileSystemSecretsBackend(
            FileSystemClient(secrets_root(), dir_mode=0o700, file_mode=0o600)
        )
    if backend == "keyring":
        from sxm.api.storage.keyring import KeyringSecretsBackend  # noqa: PLC0415

        return KeyringSecretsBackend()
    if backend == "kubernetes":
        from sxm.api.storage.kubernetes import KubernetesSecretsBackend  # noqa: PLC0415

        namespace = os.environ.get("SXM_SECRETS_NAMESPACE", "default")
        return KubernetesSecretsBackend(namespace=namespace)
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
