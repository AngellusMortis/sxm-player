"""Redis/Valkey cache backend."""

from __future__ import annotations

import logging
import math
from typing import TYPE_CHECKING, override

from sxm.api.storage.base import CacheBackend

if TYPE_CHECKING:
    import redis.asyncio

_LOGGER = logging.getLogger(__name__)


class RedisCacheBackend(CacheBackend):
    """Cache entries in Redis/Valkey, keyed `prefix:<key>`."""

    def __init__(
        self,
        client: redis.asyncio.Redis,
        *,
        prefix: str = "sxm-player",
        default_ttl: float | None = None,
    ) -> None:
        self.client = client
        self.prefix = prefix
        self.default_ttl = default_ttl

    def _name(self, key: str) -> str:
        return f"{self.prefix}:{key}"

    @override
    async def get(self, key: str) -> bytes | None:
        try:
            value = await self.client.get(self._name(key))
        except Exception:
            _LOGGER.debug("redis cache read failed for %r", key, exc_info=True)
            return None
        return value if isinstance(value, bytes) else None

    @override
    async def set(self, key: str, value: bytes, ttl: float | None = None) -> None:
        effective_ttl = ttl if ttl is not None else self.default_ttl
        try:
            if effective_ttl is None:
                await self.client.set(self._name(key), value)
            else:
                await self.client.set(
                    self._name(key), value, ex=math.ceil(effective_ttl)
                )
        except Exception:
            _LOGGER.debug("redis cache write failed for %r", key, exc_info=True)

    @override
    async def delete(self, key: str) -> None:
        try:
            await self.client.delete(self._name(key))
        except Exception:
            _LOGGER.debug("redis cache delete failed for %r", key, exc_info=True)
