"""System keyring secrets backend."""

from __future__ import annotations

import asyncio
import base64
import contextlib
from typing import override

import keyring
import keyring.backends.fail
from keyring.errors import KeyringError, PasswordDeleteError

from sxm.api.storage.base import SecretsBackend

DEFAULT_SERVICE = "sxm-player"


class KeyringSecretsBackend(SecretsBackend):
    """Secrets in the OS keyring, base64-encoded under `service`."""

    def __init__(self, *, service: str = DEFAULT_SERVICE) -> None:
        self.service = service

    @override
    async def get(self, key: str) -> bytes | None:
        value = await asyncio.to_thread(keyring.get_password, self.service, key)
        return None if value is None else base64.b64decode(value)

    @override
    async def set(self, key: str, value: bytes) -> None:
        await asyncio.to_thread(
            keyring.set_password,
            self.service,
            key,
            base64.b64encode(value).decode("ascii"),
        )

    @override
    async def delete(self, key: str) -> None:
        with contextlib.suppress(PasswordDeleteError):
            await asyncio.to_thread(keyring.delete_password, self.service, key)


def is_keyring_supported(*, service: str = DEFAULT_SERVICE) -> bool:
    """Return whether the OS keyring can round-trip a sentinel entry."""
    try:
        backend = keyring.get_keyring()
        if isinstance(backend, keyring.backends.fail.Keyring):
            return False
        keyring.set_password(service, "__sxm-player-probe__", "1")
        value = keyring.get_password(service, "__sxm-player-probe__")
        keyring.delete_password(service, "__sxm-player-probe__")
    except KeyringError:
        return False
    else:
        return value == "1"
