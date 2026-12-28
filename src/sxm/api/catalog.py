"""The unified channel catalog behind the SXM web player's channel browser."""

from __future__ import annotations

import base64
import json
import logging
from enum import Enum
from typing import TYPE_CHECKING, Any

from sxm.models import (
    ChannelSort,
    ChannelType,
    MusicChannelType,
    SportsChannelType,
    TalkChannelType,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from .session import SXMSession


_LOGGER = logging.getLogger(__name__)

# the "all channels" curated grouping page the web player browses
BROWSE_ALL_CHANNELS_PAGE_ID = "403ab6a5-d3c9-4c2a-a722-a94a6a5fd056"
BROWSE_ALL_CHANNELS_CONTAINER_ID = "3JoBfOCIwo6FmTpzM1S2H7"
BROWSE_ALL_CHANNELS_SET_ID = "5mqCLZ21qAwnufKT8puUiM"
BROWSE_PAGE_SIZE = 100
BROWSE_SUPPORTED_ENTITY_TYPES = [
    "interactive-free-form",
    "interactive-poll",
    "artist-station",
    "brand",
    "channel-linear",
    "channel-xtra",
    "container",
    "curated-grouping",
    "episode-audio",
    "episode-linear",
    "episode-podcast",
    "episode-video",
    "event",
    "experience",
    "genre",
    "league",
    "show",
    "show-podcast",
    "tag-topic",
    "talent",
    "team",
    "user-signal",
]

# any of the filter enums, or a raw browse filter id string
ChannelTypeFilter = (
    ChannelType | MusicChannelType | TalkChannelType | SportsChannelType | str
)
ChannelSortFilter = ChannelSort | str


def is_xtra(channel: dict[str, Any]) -> bool:
    """Whether a raw channel dictionary is an XTRA (shuffle) channel"""

    return bool(channel["entity"].get("type") == "channel-xtra")


def _enum_value(value: Enum | str | None) -> str | None:
    """Accepts a filter enum or a raw string id and returns the raw id"""

    if value is None:
        return None
    if isinstance(value, Enum):
        return str(value.value)
    return str(value)


def encode_query(view_input: dict[str, Any]) -> str:
    """Encodes a browse ViewInput payload into the `q` url parameter"""

    encoded = base64.urlsafe_b64encode(
        json.dumps(view_input, separators=(",", ":")).encode()
    )
    return "1." + encoded.rstrip(b"=").decode()


async def _fetch_page(
    session: SXMSession,
    offset: int,
    limit: int,
    channel_type: ChannelTypeFilter | None,
    sort: ChannelSortFilter | None,
    attempts_left: int,
) -> tuple[list[dict[str, Any]], int] | None:
    """
    Fetches one page of the catalog and returns `(items, total_lineup_size)`,
    or None when SXM did not serve it; `attempts_left` is the retry budget
    the caller still holds, reported in the failure warning
    """

    # pagination and sort only take effect inside the per-set input, and
    # SXM silently ignores the top-level offset
    set_input: dict[str, Any] = {
        "pagination": {"offset": {"setItemsOffset": offset, "setItemsLimit": limit}}
    }
    sort_id = _enum_value(sort)
    if sort_id is not None:
        set_input["sort"] = {"sortId": sort_id}

    view_input: dict[str, Any] = {
        "pagination": {"offset": {"setItemsLimit": limit}},
        "deviceCapabilities": {"supportsDownloads": False},
        "sets": {BROWSE_ALL_CHANNELS_SET_ID: set_input},
        "constraints": {
            "supportedEntityTypes": BROWSE_SUPPORTED_ENTITY_TYPES,
            "locale": "en-US",
        },
    }
    filter_id = _enum_value(channel_type)
    if filter_id is not None:
        view_input["filter"] = {"one": {"filterId": filter_id}}

    path = (
        f"/browse/v1/pages/curated-grouping/{BROWSE_ALL_CHANNELS_PAGE_ID}"
        f"/containers/{BROWSE_ALL_CHANNELS_CONTAINER_ID}?q={encode_query(view_input)}"
    )

    response = await session.request("GET", path)
    if response is None or response.is_error:
        _LOGGER.warning(
            "Unable to get channel catalog page (%s attempts left)", attempts_left
        )
        return None

    try:
        sets = response.json()["container"]["sets"]
        if not sets:
            return [], 0
        set_data = next(
            (s for s in sets if s.get("id") == BROWSE_ALL_CHANNELS_SET_ID),
            sets[0],
        )
        items = set_data["items"]
        total = set_data["pagination"]["offset"]["size"]
    except (KeyError, IndexError, ValueError):
        _LOGGER.exception("Error parsing channel catalog response")
        return None

    return items, total


async def iter_channels(
    session: SXMSession,
    max_attempts: int,
    channel_type: ChannelTypeFilter | None,
    sort: ChannelSortFilter | None,
) -> AsyncGenerator[dict[str, Any]]:
    """
    Walks the catalog page by page, yielding its raw channel dictionaries

    a page SXM does not serve is asked for again up to `max_attempts`
    times over the whole walk
    """

    attempts_left = max_attempts
    offset = 0
    while True:
        page = await _fetch_page(
            session, offset, BROWSE_PAGE_SIZE, channel_type, sort, attempts_left
        )

        if page is None:
            if attempts_left > 0:
                attempts_left -= 1
                continue
            _LOGGER.warning("Giving up on the channel catalog")
            return

        items, total = page
        for item in items:
            yield item

        offset += len(items)
        # an empty page ends the walk, as an empty library is one
        if not items or (total and offset >= total):
            return
