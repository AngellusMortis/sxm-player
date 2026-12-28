"""Requests linear and XTRA playback share: tuning a channel and fetching keys."""

from __future__ import annotations

import base64
import logging
from typing import TYPE_CHECKING, Any

from sxm.utils import json_object

if TYPE_CHECKING:
    from sxm.models import XMChannel

    from .session import SXMSession


_LOGGER = logging.getLogger(__name__)

# AES-128 keys are 16 bytes long
KEY_LENGTH = 16


async def tune_source(session: SXMSession, channel: XMChannel) -> dict[str, Any] | None:
    """Tunes a channel and returns the raw `tuneSource` response"""

    if channel.is_xtra:
        # the WEB variant points at a phantom manifest for XTRA, where the
        # web player sends FULL with track resume support
        source = {
            "type": "channel-xtra",
            "manifestVariant": "FULL",
            "trackResumeSupported": True,
        }
    else:
        source = {
            "type": "channel-linear",
            "manifestVariant": "WEB",
            "trackResumeSupported": False,
        }

    response = await session.request(
        "POST",
        "/playback/play/v1/tuneSource",
        json_body={
            "id": channel.guid,
            **source,
            "hlsVersion": "V3",
            "mtcVersion": "V2",
        },
    )
    if response is None or response.is_error:
        status = "no response" if response is None else response.status_code
        body = "" if response is None else f", body: {response.text[:500]}"
        _LOGGER.warning(
            "Unable to tune channel %s (%s%s)", channel.pretty_name, status, body
        )
        return None

    data = json_object(response)
    if not data:
        _LOGGER.error("Error decoding tune response for %s", channel.pretty_name)
        return None
    return data


async def get_key(session: SXMSession, key_id: str) -> bytes | None:
    """Fetches the AES-128 key a stream's segments are encrypted with"""

    response = await session.request("GET", f"/playback/key/v1/{key_id}")
    if response is None or response.is_error:
        _LOGGER.warning("Unable to get playback key %s", key_id)
        return None

    try:
        key = base64.b64decode(response.json()["key"])
    except (KeyError, TypeError, ValueError):
        _LOGGER.exception("Malformed playback key response for %s", key_id)
        return None

    if len(key) != KEY_LENGTH:
        _LOGGER.error("Playback key %s is not %s bytes", key_id, KEY_LENGTH)
        return None

    return key
