"""Storage backends: cache, secrets, and files, filesystem by default."""

from __future__ import annotations

import os

from sxm.api.clients.filesystem import FileSystemClient
from sxm.api.storage.base import CacheBackend, SecretsBackend, StorageBackend
from sxm.api.storage.file import (
    FileSystemCacheBackend,
    FileSystemSecretsBackend,
    FileSystemStorageBackend,
)
from sxm.api.storage.paths import cache_root, configure, files_root, secrets_root

__all__ = [
    "CacheBackend",
    "FileSystemCacheBackend",
    "FileSystemClient",
    "FileSystemSecretsBackend",
    "FileSystemStorageBackend",
    "SecretsBackend",
    "StorageBackend",
    "configure",
    "get_cache_backend",
    "get_secrets_backend",
    "get_storage_backend",
]


def get_cache_backend() -> CacheBackend:
    """Return the filesystem cache backend at the resolved cache root."""
    return FileSystemCacheBackend(FileSystemClient(cache_root()))


def get_secrets_backend() -> SecretsBackend:
    """Return the filesystem secrets backend at the resolved secrets root."""
    return FileSystemSecretsBackend(
        FileSystemClient(secrets_root(), dir_mode=0o700, file_mode=0o600)
    )


def get_storage_backend() -> StorageBackend:
    """Return the storage backend selected by `SXM_STORAGE_BACKEND`."""
    backend = os.environ.get("SXM_STORAGE_BACKEND", "filesystem")
    if backend == "filesystem":
        return FileSystemStorageBackend(FileSystemClient(files_root()))
    msg = f"unknown storage backend {backend!r}"
    raise ValueError(msg)
