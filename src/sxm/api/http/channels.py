"""HTTP routes for linear channels: lineup, live metadata and streams."""

from __future__ import annotations

import contextlib
import json
import logging
from asyncio import Task, get_event_loop, sleep
from asyncio.exceptions import CancelledError
from collections import deque
from http import HTTPStatus
from time import monotonic
from typing import TYPE_CHECKING

from aiohttp import web
from typing_extensions import override  # noqa: UP035  # typing.override is 3.12+, floor is 3.11

from sxm.api.client import SegmentRetrievalException, SXMClientAsync
from sxm.api.hls import decrypt_segment, parse_stream_playlist
from sxm.api.payloads import channel_payload, channels_payload, now_playing_payload
from sxm.api.routing import BaseRequestHandler, route

from .streaming import (
    STREAM_JOIN_SEGMENTS,
    STREAM_REMEMBERED_SEGMENTS,
    StreamingMixin,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from sxm.models import XMChannel

# how many segments the precache holds at once, so a busy cache does not
# grow without bound while the loop waits out its poll
_AAC_CACHE_MAX = 10

log = logging.getLogger(__name__)


class ChannelsRequestHandler(BaseRequestHandler, StreamingMixin):
    """
    Serves the channel lineup, live metadata and audio streams.

    `GET /` lists the channel lineup, supported filters:
        `channel_type=<filter>` filter by type or genre filter id (e.g. `music--rock`)
        `sort=<order>` sort order (e.g. `ALPHABETICAL_ASC` or `RECENTLY_PLAYED`)
    `GET /{channel_id}/` returns one channel's catalog entry
    `GET /{channel_id}/now-playing/` returns live now-playing data
    `GET /{channel_id}/live.m3u8` serves the channel's HLS playlist
    `GET /{channel_id}/live.aac` streams decrypted AAC audio
    `GET /{channel_id}/live.m4a` streams remuxed M4A audio (ffmpeg required)
    `GET /{channel_id}/live.mp3` streams transcoded MP3 audio (ffmpeg required)
    `GET /{channel_id}/{tail}` proxies a raw upstream segment
    """

    def __init__(
        self,
        sxm: SXMClientAsync,
        *,
        precache: bool = True,
        on_segment: Callable[[str, float, str], None] | None = None,
    ) -> None:
        super().__init__()

        self._sxm = sxm
        self._precache = precache
        self._on_segment = on_segment

        self._aac_cache: dict[str, bytes] = {}
        self._playlist_cache: dict[str, str] = {}
        self._active_channel_id: str | None = None
        self._cache_task: Task[None] | None = None
        # last fetched ICY title per channel: monotonic stamp + title
        self._icy_titles: dict[str, tuple[float, str]] = {}

    @override
    async def cleanup(self) -> None:
        """Stop the precache loop and drops the cached data."""
        # full shutdown: no active channel, no loop, no cached data
        self._active_channel_id = None

        if self._cache_task is not None:
            self._cache_task.cancel()
            with contextlib.suppress(CancelledError):
                await self._cache_task
            self._cache_task = None

        self._aac_cache.clear()
        self._playlist_cache.clear()

        await super().cleanup()

    # ------------------------------------------------------------------
    # precache machinery
    # ------------------------------------------------------------------

    def _set_active(
        self, channel_id: str | None, initial_playlist: str | None = None
    ) -> None:
        # cancel the previous channel's precache loop before starting a new one
        self._active_channel_id = channel_id

        if self._cache_task is not None:
            self._cache_task.cancel()
            self._cache_task = None

        if self._precache and channel_id is not None and initial_playlist is not None:
            self._cache_task = get_event_loop().create_task(
                self._cache_playlist(channel_id, initial_playlist.split("\n"))
            )

    async def _cache_playlist_chunks(
        self, channel_id: str, end: float, playlist: list[str]
    ) -> None:
        for item in playlist:
            if monotonic() >= end:
                return

            while len(self._aac_cache) > _AAC_CACHE_MAX:  # noqa: ASYNC110
                await sleep(1)

            if not item.startswith(("live/", "xtra/")):
                continue

            data = await self._fetch_segment(item, channel_id)
            if data is not None:
                self._aac_cache[item] = data
            await sleep(1)

    async def _cache_playlist(self, channel_id: str, playlist: list[str]) -> None:
        start = monotonic() - 3

        while self._active_channel_id == channel_id:
            await self._cache_playlist_chunks(channel_id, start + 5, playlist)

            new_playlist: str | None = None
            while new_playlist is None and self._active_channel_id == channel_id:
                new_playlist = await self._sxm.get_playlist(channel_id)
                if new_playlist is None:
                    # throttle while the live playlist is not resolving
                    await sleep(1)

            if new_playlist is None or self._active_channel_id != channel_id:
                return

            self._playlist_cache[channel_id] = new_playlist
            playlist = new_playlist.split("\n")
            start = monotonic()

    async def _fetch_segment(self, segment_path: str, channel_id: str) -> bytes | None:
        """Fetch a segment, treating lapsed stream urls as a missing one."""
        try:
            return await self._sxm.get_segment(segment_path, channel=channel_id)
        except SegmentRetrievalException:
            # the channel's next playlist tunes fresh urls, so the listener
            # skips this segment like any other missing one
            return None

    async def _get_playlist_chunk(
        self, segment_path: str, channel_id: str
    ) -> bytes | None:
        if segment_path in self._aac_cache:
            data = self._aac_cache[segment_path]
            del self._aac_cache[segment_path]
        else:
            data = await self._fetch_segment(segment_path, channel_id)

        return data

    async def _get_playlist(self, channel_id: str) -> str | None:
        if channel_id in self._playlist_cache:
            playlist: str | None = self._playlist_cache[channel_id]
            del self._playlist_cache[channel_id]
        else:
            playlist = await self._sxm.get_playlist(channel_id)

        if playlist is None:
            # a channel that no longer resolves stops all precaching
            self._set_active(None)
        elif self._active_channel_id != channel_id:
            self._set_active(channel_id, playlist)

        return playlist

    # ------------------------------------------------------------------
    # routes
    #
    # definition order is load-bearing: the named routes come first and
    # the segment catch-alls last so the greedy `{tail}` cannot swallow a
    # legitimate route above it
    # ------------------------------------------------------------------

    @route("GET", "/", kind="channels")
    async def _channels(self, request: web.Request) -> web.Response:
        channel_type = request.query.get("channel_type")
        sort = request.query.get("sort")
        try:
            raw_channels = await self._sxm.get_channels(
                xtra_channels=True, channel_type=channel_type, sort=sort
            )
        except Exception:  # noqa: BLE001
            raw_channels = []

        if len(raw_channels) > 0:
            return web.Response(
                status=HTTPStatus.OK,
                body=json.dumps(channels_payload(raw_channels)).encode("utf-8"),
                headers={"Content-Type": "application/json; charset=utf-8"},
            )
        # an empty list means the SXM session is broken, not that the
        # requester lacks permission
        return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)

    @route("GET", "/{channel_id}/", kind="channel")
    async def _channel(self, _request: web.Request, channel_id: str) -> web.Response:
        channel = await self._sxm.get_channel(channel_id)

        if channel is None:
            # an unknown channel is a permanent miss, not a service failure
            return web.Response(status=HTTPStatus.NOT_FOUND)
        return web.json_response(channel_payload(channel))

    @route("GET", "/{channel_id}/now-playing/", kind="now-playing")
    async def _now_playing(
        self, _request: web.Request, channel_id: str
    ) -> web.Response:
        channel = await self._sxm.get_channel(channel_id)
        if channel is None:
            return web.Response(status=HTTPStatus.NOT_FOUND)
        if channel.is_xtra:
            # XTRA content is streamed on demand; live now-playing data
            # never exists for it, so say so instead of a generic 503
            return web.json_response(
                {
                    "error": (
                        f"'{channel_id}' is an XTRA channel (curated clips "
                        "streamed on demand), so it has no live "
                        "now-playing data"
                    )
                },
                status=HTTPStatus.UNPROCESSABLE_ENTITY,
            )

        data = await self._sxm.get_now_playing(channel)
        if data is None:
            # SXM has no live data for the channel, or cannot be reached
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        try:
            payload = now_playing_payload(channel, data)
        except (KeyError, ValueError):
            # a malformed payload is an SXM-side problem, not a bad request
            return web.Response(status=HTTPStatus.INTERNAL_SERVER_ERROR)

        if payload is None:
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)

        return web.Response(
            status=HTTPStatus.OK,
            body=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
        )

    @route("GET", "/{channel_id}/live.m3u8", kind="playlist")
    async def _playlist(self, _request: web.Request, channel_id: str) -> web.Response:
        if await self._sxm.get_channel(channel_id) is None:
            # an unknown channel is a permanent miss, not a service failure
            return web.Response(status=HTTPStatus.NOT_FOUND)

        playlist = await self._get_playlist(channel_id)

        if playlist is not None:
            # served byte-identical: HLS clients resolve the relative
            # segment urls against the playlist's own directory, which is
            # what keeps the segment proxy reachable without rewriting
            return web.Response(
                status=HTTPStatus.OK,
                body=bytes(playlist, "utf-8"),
                headers={"Content-Type": "application/x-mpegURL"},
            )
        self._set_active(None)
        return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)

    # ------------------------------------------------------------------
    # continuous audio streams
    # ------------------------------------------------------------------

    async def _fetch_title(self, channel: XMChannel) -> str:
        """
        Latest ICY title for a channel: `Artist - Title` from the shared.

        now-playing payload, or an empty string when none is available.
        """
        data = await self._sxm.get_now_playing(channel)

        if data is None:
            return ""
        payload = now_playing_payload(channel, data)
        if payload is None:
            return ""
        artist = payload.get("artist") or ""
        cut_title = payload.get("title") or ""
        return f"{artist} - {cut_title}".strip(" -")

    async def _iter_audio(self, channel_id: str) -> AsyncIterator[bytes]:
        """
        Yield a channel's decrypted audio, segment by segment.

        Joins the live edge `STREAM_JOIN_SEGMENTS` behind what the playlist
        offers and follows it from there, remembering recently sent
        segments so an overlapping window or a rewound sequence number does
        not replay audio.
        """
        stream_keys: dict[str, bytes] = {}

        sent: deque[str] = deque(maxlen=STREAM_REMEMBERED_SEGMENTS)
        last_seq: int | None = None

        while True:
            playlist = await self._get_playlist(channel_id)
            if playlist is None:
                await sleep(0.5)
                continue

            try:
                segments = parse_stream_playlist(playlist)
            except ValueError:
                # a malformed line is treated like an empty window
                # and retried on the next poll
                segments = []
            if last_seq is None and segments:
                # the backlog ahead of the join point counts as played,
                # or the next poll streams it as unheard audio
                for skipped in segments[:-STREAM_JOIN_SEGMENTS]:
                    sent.append(skipped.uri)
                segments = segments[-STREAM_JOIN_SEGMENTS:]

            wrote = False
            for segment in segments:
                stale = last_seq is not None and segment.seq <= last_seq
                if stale and segment.uri in sent:
                    # the sliding window overlapped what the stream
                    # already delivered
                    continue
                if not segment.uri.startswith(("live/", "xtra/")):
                    # upstream passthrough urls (ads) are not the
                    # proxy's segments to decrypt
                    continue
                if segment.key_id is None:
                    continue

                data = await self._get_playlist_chunk(segment.uri, channel_id)
                if data is None:
                    # a dead segment is remembered so it cannot
                    # stall every later poll
                    sent.append(segment.uri)
                    continue

                key = stream_keys.get(segment.key_id)
                if key is None:
                    key = await self._sxm.get_playback_key(segment.key_id)
                    if key is None:
                        continue
                    stream_keys[segment.key_id] = key

                try:
                    audio = decrypt_segment(segment, data, key)
                except ValueError:
                    # an unaligned segment cannot be decrypted and
                    # will not become decryptable; drop it
                    sent.append(segment.uri)
                    continue

                yield audio
                sent.append(segment.uri)
                if last_seq is None or segment.seq > last_seq:
                    last_seq = int(segment.seq)
                wrote = True

            # poll slowly at the live edge and quickly while catching up
            await sleep(0.5 if wrote else 8.0)

    @route("GET", "/{channel_id}/live.aac", kind="aac")
    async def _aac_stream(
        self, request: web.Request, channel_id: str
    ) -> web.StreamResponse:
        channel = await self._sxm.get_channel(channel_id)
        if channel is None:
            # an unknown channel is a permanent miss, not a service failure
            return web.Response(status=HTTPStatus.NOT_FOUND)

        return await self._serve_aac(
            request,
            name=channel.name,
            genre=channel.genre,
            title_key=channel.id,
            fetch_title=lambda: self._fetch_title(channel),
            fallback_title=channel.name,
            audio_factory=lambda: self._iter_audio(channel_id),
        )

    @route("GET", "/{channel_id}/live.mp3", kind="mp3")
    async def _mp3_stream(
        self, request: web.Request, channel_id: str
    ) -> web.StreamResponse:
        channel = await self._sxm.get_channel(channel_id)
        if channel is None:
            # an unknown channel is a permanent miss, not a service failure
            return web.Response(status=HTTPStatus.NOT_FOUND)

        return await self._serve_mp3(
            request,
            name=channel.name,
            genre=channel.genre,
            title_key=channel.id,
            fetch_title=lambda: self._fetch_title(channel),
            fallback_title=channel.name,
            audio_factory=lambda: self._iter_audio(channel_id),
        )

    @route("GET", "/{channel_id}/live.m4a", kind="m4a")
    async def _m4a_stream(
        self, request: web.Request, channel_id: str
    ) -> web.StreamResponse:
        channel = await self._sxm.get_channel(channel_id)
        if channel is None:
            # an unknown channel is a permanent miss, not a service failure
            return web.Response(status=HTTPStatus.NOT_FOUND)

        return await self._serve_m4a(
            request,
            name=channel.name,
            genre=channel.genre,
            audio_factory=lambda: self._iter_audio(channel_id),
        )

    # the route table's catch-all: defined last so the greedy `{tail}`
    # cannot swallow the named routes above it. The tail must not end in a
    # slash, so a slashed file URL is a plain miss rather than a match

    @route("GET", "/{channel_id}/{tail:.+[^/]}", kind="segment")
    async def _segment(
        self, _request: web.Request, channel_id: str, tail: str
    ) -> web.Response:
        # the channel id in the URL names the channel requesting the
        # segment; the tail is the raw SXM segment path. XTRA paths are
        # shared across channels, so the channel id disambiguates them
        data = await self._get_playlist_chunk(tail, channel_id)

        if data is None:
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)

        if self._on_segment is not None:
            air = self._sxm.segment_air_time(tail, channel=channel_id)
            if air is not None:
                self._on_segment(tail, air, channel_id)

        return web.Response(
            status=HTTPStatus.OK,
            body=data,
            headers={"Content-Type": "audio/x-aac"},
        )
