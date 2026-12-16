"""HTTP Server module for sxm"""

import contextlib
import json
import logging
import sys
from asyncio import Task, get_event_loop, sleep
from http import HTTPStatus
from time import monotonic
from typing import Any, Callable, Coroutine, Dict, List, Optional

# ty's stubs miss asyncio's CancelledError re-export; import it from the
# exceptions submodule instead (py3.8+), falling back to where py3.7 keeps it
try:
    from asyncio.exceptions import CancelledError
except ImportError:
    from concurrent.futures import CancelledError

from aiohttp import web

from sxm.client import HLS_AES_KEY, SegmentRetrievalException, SXMClient, SXMClientAsync
from sxm.models import XMLiveChannel, XMSong

__all__ = ["make_http_handler", "run_http_server"]


def make_http_handler(
    sxm: SXMClientAsync, precache: bool = True
) -> Callable[[web.Request], Coroutine[Any, Any, web.Response]]:
    """
    Creates and returns a configured `aiohttp` request handler ready to be used
    by a `aiohttp.web.run_app` instance with your
    `SXMClientAsync`.

    Really useful if you want to create your own HTTP server as part
    of another application.

    The returned handler also carries a `cleanup` coroutine attribute
    that stops the precache loop and drops the cached data.

    Parameters
    ----------
    sxm : SXMClientAsync
        SXM client to use

    """

    aac_cache: Dict[str, bytes] = {}
    playlist_cache: Dict[str, str] = {}
    active_channel_id: Optional[str] = None
    cache_task: Optional[Task[None]] = None

    async def stop_cache_task():
        # full shutdown: no active channel, no loop, no cached data
        nonlocal active_channel_id, cache_task
        active_channel_id = None

        if cache_task is not None:
            cache_task.cancel()
            with contextlib.suppress(CancelledError):
                await cache_task
            cache_task = None

        aac_cache.clear()
        playlist_cache.clear()

    def set_active(channel_id: Optional[str], initial_playlist: Optional[str] = None):
        # cancel the previous channel's precache loop before starting a new one
        nonlocal active_channel_id, cache_task
        active_channel_id = channel_id

        if cache_task is not None:
            cache_task.cancel()
            cache_task = None

        if precache and channel_id is not None and initial_playlist is not None:
            cache_task = get_event_loop().create_task(
                cache_playlist(channel_id, initial_playlist.split("\n"))
            )

    async def get_segment(path: str):
        try:
            data = await sxm.get_segment(path)
        except SegmentRetrievalException:
            await sxm.close_session()
            sxm.reset_session()
            await sxm.authenticate()
            data = await sxm.get_segment(path)

        return data

    async def cache_playlist_chunks(end: float, playlist: List[str]):
        for item in playlist:
            if monotonic() >= end:
                return

            while len(aac_cache) > 10:
                await sleep(1)

            if not item.startswith(("AAC_Data", "xtra/")):
                continue

            data = await get_segment(item)
            if data is not None:
                aac_cache[item] = data
            await sleep(1)

    async def cache_playlist(channel_id: str, playlist: List[str]):
        start = monotonic() - 3

        while active_channel_id == channel_id:
            await cache_playlist_chunks(start + 5, playlist)

            new_playlist: Optional[str] = None
            while new_playlist is None and active_channel_id == channel_id:
                new_playlist = await sxm.get_playlist(channel_id)
                if new_playlist is None:
                    # throttle while the live playlist is not resolving
                    await sleep(1)

            if new_playlist is None or active_channel_id != channel_id:
                return

            playlist_cache[channel_id] = new_playlist
            playlist = new_playlist.split("\n")
            start = monotonic()

    async def get_playlist_chunk(segment_path: str):
        if segment_path in aac_cache:
            data = aac_cache[segment_path]
            del aac_cache[segment_path]
        else:
            data = await get_segment(segment_path)

        return data

    async def get_playlist(channel_id: str):
        if channel_id in playlist_cache:
            playlist: Optional[str] = playlist_cache[channel_id]
            del playlist_cache[channel_id]
        else:
            playlist = await sxm.get_playlist(channel_id)

        if playlist is None:
            # a channel that no longer resolves stops all precaching
            set_active(None)
        elif active_channel_id != channel_id:
            set_active(channel_id, playlist)

        return playlist

    async def sxm_handler(request: web.Request):
        """SXM Response handler"""

        response = web.Response(status=HTTPStatus.NOT_FOUND)
        if request.path == "/now-playing":
            channel_q = request.query.get("channel")
            if not channel_q:
                return web.Response(status=HTTPStatus.BAD_REQUEST)

            channel = await sxm.get_channel(channel_q)
            if channel is None:
                return web.Response(status=HTTPStatus.NOT_FOUND)

            data = await sxm.get_now_playing(channel)
            try:
                if data is None or data["messages"][0]["code"] != 100:
                    # SXM declines the lookup (auth lapse, bad channel, etc.)
                    return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
                live = XMLiveChannel.from_dict(data["moduleList"]["modules"][0])
            except (KeyError, IndexError):
                # a malformed payload is an SXM-side problem, not a bad request
                return web.Response(status=HTTPStatus.INTERNAL_SERVER_ERROR)

            latest = live.get_latest_cut()
            if latest is None:
                return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)

            cut = latest.cut
            album = None
            if isinstance(cut, XMSong) and cut.album is not None:
                album = cut.album.title

            payload = {
                "channel_id": channel.id,
                "title": cut.title,
                "artist": cut.artists[0].name if cut.artists else None,
                "album": album,
                "played_at_ms": latest.time_seconds * 1000,
            }
            response = web.Response(
                status=HTTPStatus.OK,
                body=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json; charset=utf-8"},
            )
        elif request.path.endswith(".m3u8"):
            channel_id = request.path.rsplit("/", 1)[1][:-5]

            if await sxm.get_channel(channel_id) is None:
                # an unknown channel is a permanent miss, not a service failure
                return web.Response(status=HTTPStatus.NOT_FOUND)

            playlist = await get_playlist(channel_id)

            if playlist:
                response = web.Response(
                    status=HTTPStatus.OK,
                    body=bytes(playlist, "utf-8"),
                    headers={"Content-Type": "application/x-mpegURL"},
                )
            else:
                set_active(None)
                response = web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        elif request.path.endswith(".aac"):
            segment_path = request.path[1:]
            data = await get_playlist_chunk(segment_path)

            if data:
                response = web.Response(
                    status=HTTPStatus.OK,
                    body=data,
                    headers={"Content-Type": "audio/x-aac"},
                )
            else:
                response = web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        elif request.path.endswith("/key/1"):
            response = web.Response(
                status=HTTPStatus.OK,
                body=HLS_AES_KEY,
                headers={"Content-Type": "text/plain"},
            )
        elif "/key/" in request.path:
            # XTRA clip segments carry per-key AES keys fetched by id from
            # the playlist's #EXT-X-KEY URI
            key_id = request.path.rstrip("/").rsplit("/", 1)[-1]
            key = await sxm.get_playback_key(key_id)

            if key is not None:
                response = web.Response(
                    status=HTTPStatus.OK,
                    body=key,
                    headers={"Content-Type": "text/plain"},
                )
            else:
                response = web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        elif request.path.endswith("/channels/"):
            try:
                raw_channels = await sxm.get_channels(xtra_channels=True)
            except Exception:
                raw_channels = []

            if len(raw_channels) > 0:
                response = web.Response(
                    status=HTTPStatus.OK,
                    body=json.dumps(raw_channels).encode("utf-8"),
                    headers={"Content-Type": "application/json; charset=utf-8"},
                )
            else:
                # an empty list means the SXM session is broken, not that the
                # requester lacks permission
                response = web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)

        return response

    async def cleanup():
        await stop_cache_task()

    sxm_handler.cleanup = cleanup  # type: ignore[ty:missing-attribute]

    return sxm_handler


def run_http_server(
    sxm: SXMClient,
    port: int,
    ip="0.0.0.0",  # nosec
    logger: Optional[logging.Logger] = None,
    precache: bool = True,
) -> None:
    """
    Creates and runs an `aiohttp` web application that proxies SXM
    HLS requests without authentication.

    You still need a valid SXM account with streaming rights,
    via the `SXMClient`.

    Parameters
    ----------
    port : int
        Port number to bind SXM Proxy server on
    ip : str
        IP address to bind SXM Proxy server on

    """

    if logger is None:
        logger = logging.getLogger(__name__)

    if not sxm.authenticate():
        logging.fatal("Could not log into SXM")
        sys.exit(1)

    if not sxm.configuration:
        logging.fatal("Could not get SXM configuration")
        sys.exit(1)

    app = web.Application()
    handler = make_http_handler(sxm.async_client, precache=precache)
    app.router.add_get("/{_:.*}", handler)

    # shut the precache loop and the session down cleanly on exit
    cleanup = getattr(handler, "cleanup", None)

    async def on_cleanup(_app: web.Application):
        if cleanup is not None:
            await cleanup()
        await sxm.async_client.close_session()

    app.on_cleanup.append(on_cleanup)
    try:
        logger.info("running SXM proxy server on http://%s:%s", ip, port)
        web.run_app(
            app,
            host=ip,
            port=port,
            access_log=logger,
            print=None,
        )
    except KeyboardInterrupt:
        pass
