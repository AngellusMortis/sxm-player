"""
Storage backend interfaces.

Two ABCs, one per storage kind. Keys are logical relative strings and
values are opaque bytes; no filesystem types leak into either interface.
Every method is `async`: backends do I/O (files, sockets, keyring calls)
and must never block the event loop.

Encoding (JSON, utf-8) and TTL policy stay with the callers and the
backends respectively.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any


class CacheBackend(ABC):
    """
    A key/value store whose entries carry a TTL.

    Expired entries read as missing, and a backend should degrade to a
    miss rather than fail the caller when storage is unreadable.
    """

    @abstractmethod
    async def get(self, key: str) -> bytes | None:
        """Return the value, or None when missing, unreadable, or expired."""

    @abstractmethod
    async def set(self, key: str, value: bytes, ttl: float | None = None) -> None:
        """
        Store a value.

        It expires `ttl` seconds after the write, or uses the backend's
        default TTL. None (and no default) means no expiry.
        """

    @abstractmethod
    async def delete(self, key: str) -> None:
        """Remove the entry for `key`; deleting a missing entry is a no-op."""

    async def exists(self, key: str) -> bool:
        """Return whether `key` currently holds a live value."""
        return await self.get(key) is not None


class SecretsBackend(ABC):
    """
    A key/value store whose values persist until deleted.

    Failures surface to the caller: `get` returns None only for a missing
    entry, and `set`/`delete` raise on I/O errors.
    """

    @abstractmethod
    async def get(self, key: str) -> bytes | None:
        """Return the stored value, or None when absent."""

    @abstractmethod
    async def set(self, key: str, value: bytes) -> None:
        """Persist a value; failures raise."""

    @abstractmethod
    async def delete(self, key: str) -> None:
        """Remove the entry for `key`; deleting a missing entry is a no-op."""

    async def exists(self, key: str) -> bool:
        """Return whether `key` currently holds a value."""
        return await self.get(key) is not None


@dataclass(frozen=True)
class FileStat:
    """Metadata for a file (or directory) key, without `os.stat_result`."""

    size: int
    mtime: float
    is_dir: bool


class StorageBackend(ABC):
    """
    A file store.

    Whole-file reads/writes, filesystem-style actions, and an `open`
    context manager for streaming one file at a time.

    Strict like `SecretsBackend`: reads return `None` only for a missing
    key, and writes raise on I/O errors. `ls` is dirs-only, `stat` is
    files-only; `open` yields an `aiofiles` handle.
    """

    @abstractmethod
    async def read_bytes(self, key: str) -> bytes | None:
        """Return the file's bytes, or None when missing."""

    @abstractmethod
    async def read_text(self, key: str, *, encoding: str = "utf-8") -> str | None:
        """Return the file's text, or None when missing."""

    @abstractmethod
    async def write_bytes(self, key: str, data: bytes) -> None:
        """Atomically write `data`; failures raise."""

    @abstractmethod
    async def write_text(self, key: str, data: str, *, encoding: str = "utf-8") -> None:
        """Atomically write `data` as text; failures raise."""

    @abstractmethod
    async def ls(self, key: str) -> list[str]:
        """Return the sorted entry names in the dir `key`."""

    @abstractmethod
    async def stat(self, key: str) -> FileStat:
        """Return metadata for the file (or dir) `key`."""

    @abstractmethod
    async def copy(self, source_key: str, dest_key: str) -> None:
        """Copy `source_key` to `dest_key`, keeping the source."""

    @abstractmethod
    async def move(self, source_key: str, dest_key: str) -> None:
        """Move `source_key` to `dest_key`, removing the source."""

    @abstractmethod
    async def delete(self, key: str) -> None:
        """Remove the entry for `key`; deleting a missing entry is a no-op."""

    @abstractmethod
    @asynccontextmanager
    async def open(self, key: str, mode: str = "rb") -> AsyncGenerator[Any]:
        """Open `key` in `mode` and yield the async file handle."""
        yield

    async def exists(self, key: str) -> bool:
        """Return whether `key` currently holds a value."""
        try:
            await self.stat(key)
        except FileNotFoundError:
            return False
        return True
