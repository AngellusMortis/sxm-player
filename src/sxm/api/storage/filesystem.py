"""
Filesystem implementations of the storage backends.

`FileSystemStorageBackend` maps a logical key to a file under a root and
does safe atomic I/O. `FileSystemCacheBackend` adds TTL expiry and a
lenient contract; `FileSystemSecretsBackend` adds strict errors and
restrictive permissions.

Every method is `async` and no blocking I/O runs on the event loop:
reads and writes go through `aiofiles`, and the remaining `pathlib`
metadata calls (`is_file`, `mkdir`, `chmod`, `unlink`, `stat`) run in a
thread via `asyncio.to_thread`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import cast, override

import aiofiles

from sxm.api.storage.base import CacheBackend, SecretsBackend

_LOGGER = logging.getLogger(__name__)

_META_SUFFIX = ".meta"


def _validate_key(key: str) -> tuple[str, ...]:
    """Split a logical key into segments, rejecting anything unsafe."""
    if not key:
        msg = "storage key must not be empty"
        raise ValueError(msg)
    if "\x00" in key or "\\" in key:
        msg = f"storage key {key!r} must not contain NUL or backslash characters"
        raise ValueError(msg)
    if key.startswith("/"):
        msg = f"storage key {key!r} must be relative, not absolute"
        raise ValueError(msg)
    segments = key.split("/")
    for segment in segments:
        if not segment or segment in (".", ".."):
            msg = f"storage key {key!r} contains an empty, '.', or '..' segment"
            raise ValueError(msg)
    if segments[-1].endswith(_META_SUFFIX):
        msg = f"storage key {key!r} must not end in {_META_SUFFIX!r}"
        raise ValueError(msg)
    return tuple(segments)


class FileSystemStorageBackend:
    """
    A key-to-file store rooted at a directory.

    Knows nothing about cache-vs-secrets semantics. `write` is atomic:
    a temp file in the same directory (created with `tempfile.mkstemp`,
    so never wider than 0600), chmod to the configured file mode, then
    `os.replace`.
    """

    def __init__(
        self,
        root: Path | str,
        *,
        dir_mode: int = 0o755,
        file_mode: int = 0o644,
    ) -> None:
        self.root = Path(root).resolve()
        self.dir_mode = dir_mode
        self.file_mode = file_mode

    def path_for(self, key: str) -> Path:
        """Resolve `key` to a file inside the root, validating it first."""
        segments = _validate_key(key)
        resolved = self.root.joinpath(*segments).resolve()
        if not resolved.is_relative_to(self.root):
            msg = f"storage key {key!r} resolves outside the storage root"
            raise ValueError(msg)
        return resolved

    async def get_file(self, key: str) -> Path | None:
        """Return the existing file for `key`, or None."""
        path = self.path_for(key)
        return path if await asyncio.to_thread(path.is_file) else None

    async def read(self, key: str) -> bytes | None:
        """Read the file for `key`, or None when missing."""
        path = await self.get_file(key)
        if path is None:
            return None
        async with aiofiles.open(path, "rb") as file:
            return cast("bytes", await file.read())

    async def write(self, key: str, data: bytes) -> None:
        """Atomically write `data` to the file for `key`."""
        path = self.path_for(key)
        await self._mkdir_parents(path.parent)
        await self._atomic_write(path, data)

    async def delete(self, key: str) -> None:
        """Remove the file for `key`; a missing file is a no-op."""
        await asyncio.to_thread(self.path_for(key).unlink, missing_ok=True)

    async def exists(self, key: str) -> bool:
        """Return whether a file for `key` exists."""
        return await self.get_file(key) is not None

    async def modified_at(self, key: str) -> float | None:
        """Return the file's modification time, or None when missing."""
        path = await self.get_file(key)
        if path is None:
            return None
        return await asyncio.to_thread(lambda: path.stat().st_mtime)

    async def _mkdir_parents(self, directory: Path) -> None:
        """
        Create `directory` (and missing parents) under the root.

        Only directories this call creates get `dir_mode` explicitly;
        an existing root is never chmodded.
        """
        missing: list[Path] = []
        cursor = directory
        while cursor.is_relative_to(self.root):
            if await asyncio.to_thread(cursor.exists):
                break
            missing.append(cursor)
            if cursor == self.root:
                break
            cursor = cursor.parent
        await asyncio.to_thread(directory.mkdir, parents=True, exist_ok=True)
        for path in reversed(missing):
            await asyncio.to_thread(path.chmod, self.dir_mode)

    async def _atomic_write(self, path: Path, data: bytes) -> None:
        _fd, temp_name = await asyncio.to_thread(
            tempfile.mkstemp,
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        await asyncio.to_thread(os.close, _fd)
        temp_path = Path(cast("str", temp_name))
        try:
            async with aiofiles.open(temp_path, "wb") as temp_file:
                await temp_file.write(data)
            await asyncio.to_thread(temp_path.chmod, self.file_mode)
            await asyncio.to_thread(temp_path.replace, path)
        except BaseException:
            await asyncio.to_thread(temp_path.unlink, missing_ok=True)
            raise


class FileSystemCacheBackend(FileSystemStorageBackend, CacheBackend):
    """
    Cache entries under `<storage-root>/cache` with TTL expiry.

    Best-effort: write/delete/read `OSError`s are logged at DEBUG and
    swallowed, so an unwritable cache degrades to a miss. Expiry is
    enforced on `get` from a `<key>.meta` sidecar JSON holding the expiry
    epoch; absent when there is no TTL.
    """

    def __init__(
        self,
        root: Path | str,
        *,
        default_ttl: float | None = None,
        dir_mode: int = 0o755,
        file_mode: int = 0o644,
    ) -> None:
        super().__init__(root, dir_mode=dir_mode, file_mode=file_mode)
        self.default_ttl = default_ttl

    @override
    async def get(self, key: str) -> bytes | None:
        """Return the live value for `key`, or None when missing/expired."""
        try:
            expiry = await self._expiry(key)
            if expiry is not None and time.time() >= expiry:
                await self._evict(key)
                return None
            return await self.read(key)
        except OSError:
            _LOGGER.debug("cache read failed for %r", key, exc_info=True)
            return None

    @override
    async def set(self, key: str, value: bytes, ttl: float | None = None) -> None:
        """Store `value`, expiring `ttl` seconds after the write."""
        effective_ttl = ttl if ttl is not None else self.default_ttl
        try:
            await self.write(key, value)
            await self._write_meta(key, effective_ttl)
        except OSError:
            _LOGGER.debug("cache write failed for %r", key, exc_info=True)

    @override
    async def delete(self, key: str) -> None:
        """Remove the value and its expiry metadata for `key`."""
        try:
            await super().delete(key)
            await self._delete_meta(key)
        except OSError:
            _LOGGER.debug("cache delete failed for %r", key, exc_info=True)

    def _meta_path(self, key: str) -> Path:
        path = self.path_for(key)
        return path.with_name(path.name + _META_SUFFIX)

    async def _write_meta(self, key: str, ttl: float | None) -> None:
        if ttl is None:
            # no TTL: drop any stale sidecar so the entry never expires
            await self._delete_meta(key)
            return
        payload = json.dumps({"expires": time.time() + ttl}).encode()
        meta_path = self._meta_path(key)
        await self._mkdir_parents(meta_path.parent)
        await self._atomic_write(meta_path, payload)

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
            await super().delete(key)
            await self._delete_meta(key)
        except OSError:
            _LOGGER.debug("cache eviction failed for %r", key, exc_info=True)


class FileSystemSecretsBackend(FileSystemStorageBackend, SecretsBackend):
    """Secrets under `<storage-root>/secrets`, strict and 0600/0700."""

    def __init__(self, root: Path | str) -> None:
        super().__init__(root, dir_mode=0o700, file_mode=0o600)

    @override
    async def get(self, key: str) -> bytes | None:
        """Return the stored value, or None only when the file is missing."""
        path = await self.get_file(key)
        if path is None:
            return None
        async with aiofiles.open(path, "rb") as file:
            return cast("bytes", await file.read())

    @override
    async def set(self, key: str, value: bytes) -> None:
        """Persist `value`; I/O errors raise."""
        await self.write(key, value)

    @override
    async def delete(self, key: str) -> None:
        """Remove the file for `key`; a missing file is a no-op."""
        await super().delete(key)
