"""Sonos device-linking flow: register, anon session, poll link code."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Callable  # noqa: TC003
from http import HTTPStatus
from typing import Any
from urllib.parse import urlencode

import httpx  # noqa: TC002

from sxm.api.credentials import Credentials, expiry_from
from sxm.api.session import EDGE_GATEWAY_BASE
from sxm.utils import json_object

_LOGGER = logging.getLogger(__name__)

CARE_BASE = "https://care.siriusxm.com/phx-wc/onboarding/device-linking/login"
POLL_INTERVAL = 3.0
POLL_TIMEOUT = 600.0
CODE_TTL = 180.0


class LinkError(Exception):
    """Raised when device linking fails (non-200/401 poll, timeout)."""


async def _post(
    client: httpx.AsyncClient, path: str, body: dict[str, Any], token: str | None = None
) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    return await client.post(EDGE_GATEWAY_BASE + path, json=body, headers=headers)


def link_url(link_code: str) -> str:
    """Build the care-page /login URL (both params; see plan quirk)."""
    return CARE_BASE + "?" + urlencode({"activationcode": link_code, "vendor": "sonos"})


async def link_device(
    client: httpx.AsyncClient,
    *,
    on_code: Callable[[str, str], None] | None = None,
    poll_interval: float = POLL_INTERVAL,
    timeout: float = POLL_TIMEOUT,  # noqa: ASYNC109
    code_ttl: float = CODE_TTL,
) -> Credentials:
    """Run the full linking flow and return the stored credentials."""
    device = json_object(
        await _post(
            client,
            "/device/v2/devices",
            {
                "devicePlatform": "web-desktop",
                "deviceAttributes": {"browser": {}},
                "grantVersion": "v2",
                "tenant": "sxm",
            },
        )
    )
    anon = json_object(
        await _post(
            client,
            "/session/v1/sessions/anonymous",
            {},
            token=device.get("grant"),
        )
    )
    anon_token = anon.get("accessToken")
    household_id = str(uuid.uuid4())
    deadline = time.monotonic() + timeout
    while True:
        code = json_object(
            await _post(
                client,
                "/session/v1/sonos/link-codes/generate",
                {"householdId": household_id},
                token=anon_token,
            )
        )
        link_code = str(code.get("linkCode"))
        link_device_id = str(code.get("linkDeviceId"))
        if on_code is not None:
            on_code(link_url(link_code), link_code)
        code_deadline = min(deadline, time.monotonic() + code_ttl)
        while time.monotonic() < code_deadline:
            response = await _post(
                client,
                "/session/v1/sonos/sessions/create",
                {
                    "householdId": household_id,
                    "linkCode": link_code,
                    "linkDeviceId": link_device_id,
                },
                token=anon_token,
            )
            if response.status_code == HTTPStatus.OK:
                data = json_object(response)
                _LOGGER.debug("Link complete: %s", sorted(data))
                return Credentials(
                    device_grant=device.get("grant", ""),
                    device_grant_expires_at=expiry_from(
                        device, "grantExpiresAt", default_hours=720.0
                    ),
                    refresh_grant=device.get("refreshGrant", ""),
                    refresh_grant_expires_at=expiry_from(
                        device, "refreshGrantExpiresAt", default_hours=4320.0
                    ),
                    household_id=household_id,
                    link_device_id=link_device_id,
                    refresh_token=data.get("refreshToken", ""),
                    refresh_token_expires_at=expiry_from(
                        data, "refreshTokenExpiresAt", default_hours=8760.0
                    ),
                    access_token=data.get("accessToken", ""),
                    access_token_expires_at=expiry_from(
                        data, "accessTokenExpiresAt", default_hours=3.0
                    ),
                )
            if response.status_code != HTTPStatus.UNAUTHORIZED:
                raise LinkError(f"link poll returned {response.status_code}")  # noqa: TRY003, EM102
            await asyncio.sleep(poll_interval)
        if time.monotonic() >= deadline:
            raise LinkError("timed out waiting for device linking")  # noqa: TRY003, EM101
