"""HTTP route for AES-128 decryption keys."""

from __future__ import annotations

from http import HTTPStatus

from aiohttp import web

from sxm.api.client import SXMClientAsync
from sxm.api.routing import BaseRequestHandler, route


class KeyRequestHandler(BaseRequestHandler):
    """
    Serves the AES-128 decryption keys playlists' `#EXT-X-KEY` lines name

    `GET /{key_id}/` serves the decryption key with that id
    """

    def __init__(self, sxm: SXMClientAsync) -> None:
        super().__init__()
        self._sxm = sxm

    @route("GET", "/{key_id}/", kind="key")
    async def _playback_key(self, _request: web.Request, key_id: str) -> web.Response:
        # segments are AES-128 encrypted with keys fetched by the id in
        # the playlist's `#EXT-X-KEY` URI
        key = await self._sxm.get_playback_key(key_id)

        if key is not None:
            return web.Response(
                status=HTTPStatus.OK,
                body=key,
                headers={"Content-Type": "text/plain"},
            )
        return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
