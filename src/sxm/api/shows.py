"""On-demand shows and episodes: search, browse pages and episode tuning."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from sxm.utils import json_object

from .catalog import BROWSE_PAGE_SIZE, BROWSE_SUPPORTED_ENTITY_TYPES, encode_query

if TYPE_CHECKING:
    from sxm.models import XMChannel

    from .session import SXMSession

_LOGGER = logging.getLogger(__name__)

SEARCH_PATH = "/search/v1/search"
SHOW_PAGE_PATH = "/browse/v1/pages/show/{guid}"
EPISODE_PAGE_PATH = "/browse/v1/pages/episode-audio/{guid}"
CHANNEL_PAGE_PATH = "/browse/v1/pages/{channel_type}/{guid}"
CHANNEL_CONTAINER_PATH = (
    "/browse/v1/pages/{channel_type}/{guid}/containers/{container_id}"
)


def _view_input() -> dict[str, Any]:
    """Builds the browse `ViewInput` an entity page request carries"""

    return {
        "pagination": {"offset": {}},
        "deviceCapabilities": {"supportsDownloads": False},
        "containerConfiguration": {},
        "constraints": {
            "supportedEntityTypes": BROWSE_SUPPORTED_ENTITY_TYPES,
            "locale": "en-US",
        },
    }


async def search(
    session: SXMSession, query: str, *, episodes_only: bool = False
) -> dict[str, Any] | None:
    """Searches SXM's catalog, returning the raw response or None on failure"""

    body: dict[str, Any] = {
        "searchString": query,
        "preferredImageVariant": "default",
        "includeSupportedTypes": BROWSE_SUPPORTED_ENTITY_TYPES,
        "locale": "en-US",
    }
    if episodes_only:
        body["filter"] = {"one": {"filterId": "episodes"}}

    response = await session.request("POST", SEARCH_PATH, json_body=body)
    if response is None or response.is_error:
        status = "no response" if response is None else response.status_code
        _LOGGER.warning("Unable to search SXM catalog (%s)", status)
        return None

    data = json_object(response)
    if not data:
        _LOGGER.error("Error decoding search response")
        return None
    return data


async def _get_page(session: SXMSession, path: str, guid: str) -> dict[str, Any] | None:
    """Fetches one entity browse page, returning the raw response or None"""

    query = encode_query(_view_input())
    response = await session.request("GET", f"{path.format(guid=guid)}?q={query}")
    if response is None or response.is_error:
        status = "no response" if response is None else response.status_code
        _LOGGER.warning("Unable to get browse page for %s (%s)", guid, status)
        return None

    data = json_object(response)
    if not data:
        _LOGGER.error("Error decoding browse page response for %s", guid)
        return None
    return data


async def get_show_page(session: SXMSession, guid: str) -> dict[str, Any] | None:
    """Fetches a show's browse page"""

    return await _get_page(session, SHOW_PAGE_PATH, guid)


def _set_total(set_: dict[str, Any]) -> int:
    """Reads a page set's total item count from its pagination info"""

    offset = (set_.get("pagination") or {}).get("offset") or {}
    size = offset.get("size")
    return size if isinstance(size, int) else 0


async def _get_channel_page(
    session: SXMSession, channel_type: str, guid: str
) -> dict[str, Any] | None:
    """Fetches a channel's browse page, returning the raw response or None"""

    path = CHANNEL_PAGE_PATH.format(channel_type=channel_type, guid=guid)
    query = encode_query(_view_input())
    response = await session.request("GET", f"{path}?q={query}")
    if response is None or response.is_error:
        status = "no response" if response is None else response.status_code
        _LOGGER.warning("Unable to get channel page for %s (%s)", guid, status)
        return None

    data = json_object(response)
    if not data:
        _LOGGER.error("Error decoding channel page response for %s", guid)
        return None
    return data


async def _get_container_set(
    session: SXMSession,
    channel_type: str,
    guid: str,
    container_id: str,
    set_id: str,
    offset: int,
) -> list[dict[str, Any]] | None:
    """Fetches one paginated slice of a channel container's set, or None"""

    view_input = _view_input()
    view_input["sets"] = {
        set_id: {
            "pagination": {
                "offset": {
                    "setItemsOffset": offset,
                    "setItemsLimit": BROWSE_PAGE_SIZE,
                }
            }
        }
    }
    path = CHANNEL_CONTAINER_PATH.format(
        channel_type=channel_type, guid=guid, container_id=container_id
    )
    response = await session.request("GET", f"{path}?q={encode_query(view_input)}")
    if response is None or response.is_error:
        status = "no response" if response is None else response.status_code
        _LOGGER.warning("Unable to get channel container for %s (%s)", guid, status)
        return None

    data = json_object(response)
    if not data:
        _LOGGER.error("Error decoding channel container response for %s", guid)
        return None

    container = data.get("container") or {}
    for set_ in container.get("sets") or []:
        if set_.get("id") == set_id:
            return list(set_.get("items") or [])
    return []


async def get_channel_catalog(
    session: SXMSession, channel_type: str, guid: str, entity_type: str
) -> list[dict[str, Any]] | None:
    """
    Lists the `entity_type` items a channel's browse page carries

    Returns the `show` or `episode-audio` item dicts in page order,
    deduplicated by entity id, or None when SXM did not serve the page.
    """

    page = await _get_channel_page(session, channel_type, guid)
    if page is None:
        return None

    containers = (page.get("page") or {}).get("containers") or []
    items: list[dict[str, Any]] = []
    seen = set()
    for container in containers:
        sets = container.get("sets") or []
        initial = [item for set_ in sets for item in set_.get("items") or []]
        if not any(
            (item.get("entity") or {}).get("type") == entity_type for item in initial
        ):
            continue

        container_id = container.get("id")
        container_items: list[dict[str, Any]] = []
        for set_ in sets:
            set_items = list(set_.get("items") or [])
            set_id = set_.get("id")
            offset = len(set_items)
            total = _set_total(set_)
            while container_id and set_id and offset < total:
                batch = await _get_container_set(
                    session, channel_type, guid, container_id, set_id, offset
                )
                if batch is None:
                    return None
                if not batch:
                    break
                set_items.extend(batch)
                offset += len(batch)
            container_items.extend(set_items)

        for item in container_items:
            entity = item.get("entity") or {}
            if entity.get("type") != entity_type:
                continue
            entity_id = entity.get("id")
            if entity_id in seen:
                continue
            seen.add(entity_id)
            items.append(item)
    return items


async def get_episode_page(session: SXMSession, guid: str) -> dict[str, Any] | None:
    """Fetches an episode's browse page"""

    return await _get_page(session, EPISODE_PAGE_PATH, guid)


async def tune_episode(session: SXMSession, guid: str) -> dict[str, Any] | None:
    """Tunes an on-demand episode and returns the raw `tuneSource` response"""

    response = await session.request(
        "POST",
        "/playback/play/v1/tuneSource",
        json_body={
            "id": guid,
            "type": "episode-audio",
            "manifestVariant": "FULL",
            "trackResumeSupported": False,
            "hlsVersion": "V3",
            "mtcVersion": "V2",
        },
    )
    if response is None or response.is_error:
        status = "no response" if response is None else response.status_code
        body = "" if response is None else f", body: {response.text[:500]}"
        _LOGGER.warning("Unable to tune episode %s (%s%s)", guid, status, body)
        return None

    data = json_object(response)
    if not data:
        _LOGGER.error("Error decoding tune response for episode %s", guid)
        return None
    return data


def search_entities(
    response: dict[str, Any] | None, entity_type: str
) -> list[dict[str, Any]]:
    """
    Extracts one entity type's items from a search response

    Returns item dicts (`{"entity", "decorations"}`, etc.) in set order,
    deduplicated by entity id, filtered to `entity.type == entity_type`.
    """

    if response is None:
        return []

    container = response.get("container") or {}
    entities: list[dict[str, Any]] = []
    seen = set()
    for set_ in container.get("sets") or []:
        for item in set_.get("items") or []:
            entity = item.get("entity") or {}
            if entity.get("type") != entity_type:
                continue
            guid = entity.get("id")
            if guid in seen:
                continue
            seen.add(guid)
            entities.append(item)
    return entities


def page_entities(
    response: dict[str, Any] | None, entity_type: str
) -> list[dict[str, Any]]:
    """
    Extracts one entity type's items from a browse page response

    Same item-dict shape and dedupe as `search_entities`, walking
    `page.containers[].sets[].items[]`.
    """

    if response is None:
        return []

    page = response.get("page") or {}
    entities: list[dict[str, Any]] = []
    seen = set()
    for container in page.get("containers") or []:
        for set_ in container.get("sets") or []:
            for item in set_.get("items") or []:
                entity = item.get("entity") or {}
                if entity.get("type") != entity_type:
                    continue
                guid = entity.get("id")
                if guid in seen:
                    continue
                seen.add(guid)
                entities.append(item)
    return entities


def page_entity(response: dict[str, Any] | None) -> dict[str, Any] | None:
    """Returns a browse page's primary entity, or None when there is none"""

    if response is None:
        return None
    page = response.get("page") or {}
    entity = page.get("entity")
    return entity if isinstance(entity, dict) else None


def _item_channel_matches(item: dict[str, Any], channel: XMChannel) -> bool:
    """Checks whether a catalog item belongs to the given channel"""

    entity = item.get("entity")
    if not isinstance(entity, dict):
        entity = item
    texts = entity.get("texts") or {}
    related = texts.get("related") or {}
    channel_info = related.get("channel") or {}
    titles = channel_info.get("title") or {}

    known = set(channel.normalized_names)
    for value in titles.values():
        if isinstance(value, str) and value.strip().lower() in known:
            return True

    decorations = item.get("decorations") or {}
    for key in ("channelNumber", "channelNumberCanonical"):
        value = decorations.get(key)
        if value is not None and str(value) == str(channel.channel_number):
            return True
    return False


def filter_items_by_channel(
    items: list[dict[str, Any]], channel: XMChannel
) -> list[dict[str, Any]]:
    """
    Filters catalog items to those belonging to one channel

    Upstream items identify their channel by the related channel title or,
    for search episodes, the `channelNumber` decoration. Both are matched
    against the channel's normalized lookups and number, so any standard
    channel lookup (`octane`, `37`, `Octane`, or the GUID) resolves to the
    same upstream items.
    """

    return [item for item in items if _item_channel_matches(item, channel)]
