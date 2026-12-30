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
