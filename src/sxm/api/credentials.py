"""Stored passwordless credentials: device grants and Sonos refresh token."""

from __future__ import annotations

import os
import pathlib
import time
from typing import Any, override

from pydantic import BaseModel, ConfigDict

from sxm.api.storage import SecretsBackend, get_secrets_backend

# Logical key under the SecretsBackend; no filesystem types here.
KEY = "credentials.json"


class Credentials(BaseModel):
    """Device/session tokens stored by `sxm auth login` (no username/password)."""

    model_config = ConfigDict(extra="ignore")

    device_grant: str = ""
    device_grant_expires_at: float = 0.0
    refresh_grant: str = ""
    refresh_grant_expires_at: float = 0.0
    household_id: str = ""
    link_device_id: str = ""
    refresh_token: str = ""
    refresh_token_expires_at: float = 0.0
    access_token: str = ""
    access_token_expires_at: float = 0.0

    @override
    def __repr__(self) -> str:
        return f"Credentials(household_id={self.household_id!r})"

    @classmethod
    async def load(cls, backend: SecretsBackend | None = None) -> Credentials | None:
        """Load stored credentials, or None when missing/corrupt."""
        try:
            raw = await (backend or get_secrets_backend()).get(KEY)
        except OSError:
            return None
        if raw is None:
            return None
        try:
            return cls.model_validate_json(raw)
        except ValueError:
            return None

    async def save(self, backend: SecretsBackend | None = None) -> None:
        """Persist this model through the secrets backend."""
        await (backend or get_secrets_backend()).set(
            KEY, self.model_dump_json().encode()
        )

    @classmethod
    async def delete(cls, backend: SecretsBackend | None = None) -> None:
        """Delete the stored credentials, ignoring a missing entry."""
        await (backend or get_secrets_backend()).delete(KEY)

    @classmethod
    async def export(
        cls, path: pathlib.Path, backend: SecretsBackend | None = None
    ) -> bool:
        """Write stored credentials to `path` (0600) and delete them from the store."""
        creds = await cls.load(backend)
        if creds is None:
            return False
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as file:
            file.write(creds.model_dump_json())
        pathlib.Path(path).chmod(0o600)  # noqa: ASYNC240
        await cls.delete(backend)
        return True

    @classmethod
    async def import_from(
        cls, path: pathlib.Path, backend: SecretsBackend | None = None
    ) -> Credentials:
        """Validate `path` and store its credentials; raise ValueError if bad."""
        creds = cls.model_validate_json(path.read_text())  # noqa: ASYNC240
        await creds.save(backend)
        return creds

    def describe(self) -> dict[str, Any]:
        """Return log-safe facts about this model (never the token values)."""
        return {
            "household_id": self.household_id,
            "link_device_id": self.link_device_id,
            "has_device_grant": bool(self.device_grant),
            "has_refresh_grant": bool(self.refresh_grant),
            "has_refresh_token": bool(self.refresh_token),
            "has_access_token": bool(self.access_token),
            "device_grant_expires_at": self.device_grant_expires_at,
            "refresh_grant_expires_at": self.refresh_grant_expires_at,
            "refresh_token_expires_at": self.refresh_token_expires_at,
            "access_token_expires_at": self.access_token_expires_at,
        }

    @classmethod
    async def verify(cls) -> bool:
        """Return whether stored credentials still refresh against SXM."""
        from sxm.api.session import SXMSession  # noqa: PLC0415

        creds = await cls.load()
        if creds is None or not creds.refresh_token:
            return False
        session = SXMSession(credentials=creds, metronome=False)
        try:
            return await session.login()
        finally:
            await session.close()

    def is_expired(self, field: str) -> bool:
        """Return whether a `*_expires_at` field is past, or has no value."""
        return float(getattr(self, field, 0.0) or 0.0) <= time.time()


def expiry_from(data: dict[str, Any], key: str, default_hours: float = 1.0) -> float:
    """Parse an ISO expiry from a gateway response into an epoch."""
    from sxm.utils import parse_expiry  # noqa: PLC0415

    value = data.get(key)
    return parse_expiry(value) if value else time.time() + default_hours * 3600
