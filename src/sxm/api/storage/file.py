"""Filesystem storage backends: cache, secrets, and files."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, override

import aiofiles

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from pathlib import Path

from sxm.api.clients.filesystem import FileSystemClient  # noqa: TC001
from sxm.api.storage.base import CacheBackend, FileStat, SecretsBackend, StorageBackend

_LOGGER = logging.getLogger(__name__)

_META_SUFFIX = ".meta"


class FileSystemStorageBackend(StorageBackend):
    """A `StorageBackend` backed by a `FileSystemClient`."""

    def __init__(self, client: FileSystemClient) -> None:
        self.client = client

    @override
    async def read_bytes(self, key: str) -> bytes | None:
        return await self.client.read(key)

    @override
    async def read_text(self, key: str, *, encoding: str = "utf-8") -> str | None:
        return await self.client.read_text(key, encoding=encoding)

    @override
    async def write_bytes(self, key: str, data: bytes) -> None:
        await self.client.write(key, data)

    @override
    async def write_text(self, key: str, data: str, *, encoding: str = "utf-8") -> None:
        await self.client.write_text(key, data, encoding=encoding)

    @override
    async def ls(self, key: str) -> list[str]:
        return await self.client.ls(key)

    @override
    async def stat(self, key: str) -> FileStat:
        return await self.client.stat(key)

    @override
    async def copy(self, source_key: str, dest_key: str) -> None:
        await self.client.copy(source_key, dest_key)

    @override
    async def move(self, source_key: str, dest_key: str) -> None:
        await self.client.move(source_key, dest_key)

    @override
    async def delete(self, key: str) -> None:
        await self.client.delete(key)

    @override
    @asynccontextmanager
    async def open(self, key: str, mode: str = "rb") -> AsyncGenerator[Any]:
        async with self.client.open(key, mode) as file:
            yield file


class FileSystemCacheBackend(CacheBackend):
    """
    Cache entries with TTL expiry.

    Best-effort: write/delete/read `OSError`s are logged at DEBUG and
    swallowed, so an unwritable cache degrades to a miss. Expiry is
    enforced on `get` from a `<key>.meta` sidecar JSON holding the expiry
    epoch; absent when there is no TTL.
    """

    def __init__(
        self, client: FileSystemClient, *, default_ttl: float | None = None
    ) -> None:
        self.client = client
        self.default_ttl = default_ttl

    @override
    async def get(self, key: str) -> bytes | None:
        """Return the live value for `key`, or None when missing/expired."""
        try:
            expiry = await self._expiry(key)
            if expiry is not None and time.time() >= expiry:
                await self._evict(key)
                return None
            return await self.client.read(key)
        except OSError:
            _LOGGER.debug("cache read failed for %r", key, exc_info=True)
            return None

    @override
    async def set(self, key: str, value: bytes, ttl: float | None = None) -> None:
        """Store `value`, expiring `ttl` seconds after the write."""
        effective_ttl = ttl if ttl is not None else self.default_ttl
        try:
            await self.client.write(key, value)
            await self._write_meta(key, effective_ttl)
        except OSError:
            _LOGGER.debug("cache write failed for %r", key, exc_info=True)

    @override
    async def delete(self, key: str) -> None:
        """Remove the value and its expiry metadata for `key`."""
        try:
            await self.client.delete(key)
            await self._delete_meta(key)
        except OSError:
            _LOGGER.debug("cache delete failed for %r", key, exc_info=True)

    def _meta_path(self, key: str) -> Path:
        path = self.client.path_for(key)
        return path.with_name(path.name + _META_SUFFIX)

    async def _write_meta(self, key: str, ttl: float | None) -> None:
        if ttl is None:
            # no TTL: drop any stale sidecar so the entry never expires
            await self._delete_meta(key)
            return
        payload = json.dumps({"expires": time.time() + ttl}).encode()
        meta_path = self._meta_path(key)
        await self.client._mkdir_parents(meta_path.parent)  # noqa: SLF001
        await self.client._atomic_write(meta_path, payload)  # noqa: SLF001

    async def _delete_meta(self, key: str) -> None:
        await asyncio.to_thread(self._meta_path(key).unlink, missing_ok=True)

    async def _expiry(self, key: str) -> float | None:
        try:
            async with aiofiles.open(self._meta_path(key), "rb") as file:
                raw = await file.read()
            return float(json.loads(raw)["expires"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    async def _evict(self, key: str) -> None:
        try:
            await self.client.delete(key)
            await self._delete_meta(key)
        except OSError:
            _LOGGER.debug("cache eviction failed for %r", key, exc_info=True)


class FileSystemSecretsBackend(SecretsBackend):
    """Secrets, strict and 0600/0700."""

    def __init__(self, client: FileSystemClient) -> None:
        self.client = client

    @override
    async def get(self, key: str) -> bytes | None:
        """Return the stored value, or None only when the file is missing."""
        return await self.client.read(key)

    @override
    async def set(self, key: str, value: bytes) -> None:
        """Persist `value`; I/O errors raise."""
        await self.client.write(key, value)

    @override
    async def delete(self, key: str) -> None:
        """Remove the file for `key`; a missing file is a no-op."""
        await self.client.delete(key)
