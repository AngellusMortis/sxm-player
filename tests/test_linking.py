"""Tests for the Sonos device-linking flow."""

from __future__ import annotations

import httpx

from sxm.api.linking import link_device

_handler_state: list[int] = []


def _handler(request: httpx.Request) -> httpx.Response:
    state = _handler_state
    """Fake gateway: device, anon, generate, then 401 then 200."""
    if "/device/v2/devices" in request.url.path:
        return httpx.Response(200, json={"grant": "g", "refreshGrant": "rg"})
    if "/sessions/anonymous" in request.url.path:
        return httpx.Response(200, json={"accessToken": "anon"})
    if "/link-codes/generate" in request.url.path:
        return httpx.Response(200, json={"linkCode": "CODE-1", "linkDeviceId": "dev-1"})
    if "/sessions/create" in request.url.path:
        state.append(1)
        if len(state) == 1:
            return httpx.Response(401)
        return httpx.Response(200, json={"refreshToken": "rt", "accessToken": "at"})
    return httpx.Response(404)


async def test_link_device_polls_until_authorized() -> None:
    """Test link_device returns credentials after a pending poll."""
    _handler_state.clear()
    seen: list[tuple[str, str]] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        creds = await link_device(
            client,
            on_code=lambda url, code: seen.append((url, code)),
            poll_interval=0.01,
            timeout=10.0,
        )
    assert creds.refresh_token == "rt"
    assert seen
    assert seen[0][1] == "CODE-1"
    assert "activationcode=CODE-1" in seen[0][0]
    assert "vendor=sonos" in seen[0][0]
