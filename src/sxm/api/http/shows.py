"""HTTP routes for on-demand show search and detail."""

from __future__ import annotations

import logging
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from aiohttp import web

from sxm.api.payloads import show_detail_payload, show_payload
from sxm.api.routing import BaseRequestHandler, route
from sxm.api.shows import filter_items_by_channel

if TYPE_CHECKING:
    from sxm.api.client import SXMClientAsync

log = logging.getLogger(__name__)


class ShowsRequestHandler(BaseRequestHandler):
    """
    Serves on-demand show search and detail.

    `GET /` searches SXM's catalog for shows, or lists one channel's shows,
    supported filters:
        `q=<query>` text to search show titles and descriptions for
        `channel_id=<channel>` only shows on one channel (name, number, id, or
            GUID); on its own, lists the channel's shows
    `GET /{show_id}/` describes one show along with its latest episodes
    """

    def __init__(self, sxm: SXMClientAsync) -> None:
        super().__init__()
        self._sxm = sxm

    @route("GET", "/", kind="shows")
    async def _shows(self, request: web.Request) -> web.Response:
        query = request.query.get("q")
        channel_id = request.query.get("channel_id")
        if query is None and channel_id is None:
            return web.json_response(
                {
                    "error": (
                        "either the 'q' or 'channel_id' query parameter is required"
                    )
                },
                status=HTTPStatus.BAD_REQUEST,
            )

        channel = None
        if channel_id is not None:
            try:
                channel = await self._sxm.get_channel(channel_id)
            except Exception:  # noqa: BLE001
                return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
            if channel is None:
                return web.json_response(
                    {"error": f"No channel found for '{channel_id}'"},
                    status=HTTPStatus.BAD_REQUEST,
                )

        items: list[dict[str, Any]] | None = None
        try:
            if query is not None:
                items = await self._sxm.search_shows(query)
            elif channel is not None:
                items = await self._sxm.get_channel_shows(channel)
        except Exception:  # noqa: BLE001
            items = None
        if items is None:
            # SXM is unreachable or its catalog answered unusably
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        if query is not None and channel is not None:
            items = filter_items_by_channel(items, channel)
        return web.json_response([show_payload(item) for item in items])

    @route("GET", "/{show_id}/", kind="show")
    async def _show(self, _request: web.Request, show_id: str) -> web.Response:
        try:
            entity = await self._sxm.get_show(show_id)
        except Exception:  # noqa: BLE001
            entity = None
        if entity is None:
            # an unknown show is a permanent miss, not a service failure
            return web.Response(status=HTTPStatus.NOT_FOUND)

        try:
            episodes = await self._sxm.get_show_episodes(show_id)
        except Exception:  # noqa: BLE001
            episodes = None
        if episodes is None:
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        return web.json_response(show_detail_payload(entity, episodes))
