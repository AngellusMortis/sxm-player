"""Key/value storage backends: cache and secrets, filesystem by default."""

from __future__ import annotations

from sxm.api.storage.base import CacheBackend, SecretsBackend
from sxm.api.storage.filesystem import (
    FileSystemCacheBackend,
    FileSystemSecretsBackend,
    FileSystemStorageBackend,
)
from sxm.api.storage.paths import (
    cache_root,
    configure,
    secrets_root,
    storage_root,
)

__all__ = [
    "CacheBackend",
    "FileSystemCacheBackend",
    "FileSystemSecretsBackend",
    "FileSystemStorageBackend",
    "SecretsBackend",
    "cache_root",
    "configure",
    "get_cache_backend",
    "get_secrets_backend",
    "secrets_root",
    "storage_root",
]


def get_cache_backend() -> CacheBackend:
    """Return the filesystem cache backend at the resolved cache root."""
    return FileSystemCacheBackend(cache_root())


def get_secrets_backend() -> SecretsBackend:
    """Return the filesystem secrets backend at the resolved secrets root."""
    return FileSystemSecretsBackend(secrets_root())
