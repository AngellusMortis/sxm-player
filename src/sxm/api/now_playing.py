"""Live channel data for linear channels: the show on air and the cuts played."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any

import httpx

from sxm.utils import format_time, json_object, parse_timestamp

if TYPE_CHECKING:
    from sxm.models import XMChannel

    from .session import SXMSession


_LOGGER = logging.getLogger(__name__)

# seconds past now a liveUpdate window reaches (SXM wants a window, then
# answers with its whole timeline whatever the window is)
LIVE_UPDATE_LOOKAHEAD = 100
# public feed of the cut airing right now on every linear channel
LOOKAROUND_URL = "https://lookaround-cache-prod.streaming.siriusxm.com/playbackservices/v1/live/lookAround"


async def get_live_update(
    session: SXMSession, channel: XMChannel
) -> dict[str, Any] | None:
    """
    Asks SXM for a linear channel's live timeline.

    returns None when there is nothing on it
    """
    now = time.time()

    response = await session.request(
        "POST",
        "/playback/play/v1/liveUpdate",
        json_body={
            "channelId": channel.guid,
            "startTimestamp": format_time(now),
            "endTimestamp": format_time(now + LIVE_UPDATE_LOOKAHEAD),
        },
    )

    live: dict[str, Any] = {}
    if response is None or response.is_error:
        status = "no response" if response is None else response.status_code
        _LOGGER.warning(
            "Unable to get live update for channel %s (%s)",
            channel.pretty_name,
            status,
        )
    else:
        live = json_object(response)

    return await complete_timeline(session, channel, live)


async def complete_timeline(
    session: SXMSession, channel: XMChannel, live: dict[str, Any]
) -> dict[str, Any] | None:
    """
    Completes a linear channel's live timeline, or returns None when there.

    is nothing on it.

    the timeline that rides along with a tune leaves the channel's id and
    type out, and play-by-play and some talk channels have an empty one,
    in which case the cut on air comes from the lookAround feed
    """
    data = {"id": channel.guid, "type": "channel-linear", **live}

    if not data.get("items"):  # ty: ignore[truthiness-test-of-none-union]  # empty items also mean "fetch the lookaround feed"
        data["items"] = await _get_lookaround_items(session, channel)

    if not data["items"] and not data.get("episodes"):  # ty: ignore[truthiness-test-of-none-union]  # empty episodes also mean nothing on air
        return None
    return data


async def _get_lookaround_items(
    session: SXMSession, channel: XMChannel
) -> list[dict[str, Any]]:
    """Get a channel's cuts from the lookAround feed as timeline items."""
    try:
        response = await session.get(LOOKAROUND_URL, params={"delta": ""})
    except httpx.RequestError:
        _LOGGER.exception("Error getting lookAround feed")
        return []

    if response.is_error:
        _LOGGER.warning(
            "Received status code %s on lookAround feed", response.status_code
        )
        return []

    try:
        cuts = response.json()["channels"][channel.guid]["cuts"]
    except (KeyError, TypeError, ValueError):
        return []

    items = []
    for cut in cuts or []:
        timestamp = parse_timestamp(cut.get("validFrom"))
        if timestamp is None:
            continue
        items.append(
            {
                # the feed has no cut ids, and this one stays the same
                # from one poll to the next
                "id": f"{channel.guid}-{round(timestamp * 1000)}",
                "name": cut.get("name"),
                "artistName": cut.get("artistName"),
                "timestamp": cut["validFrom"],
            }
        )
    return items
