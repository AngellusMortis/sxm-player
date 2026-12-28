"""HTTP routes for on-demand episode browsing and playback."""

from __future__ import annotations

import asyncio
import bisect
import contextlib
import logging
from asyncio.exceptions import CancelledError
from http import HTTPStatus
from typing import (
    TYPE_CHECKING,
    Any,
    NamedTuple,
)

from aiohttp import web

from sxm.api.audio import (
    episode_filename,
    estimate_m4a_size,
    estimate_mp3_size,
    mp3_bitrate,
)
from sxm.api.hls import (
    StreamSegment,
    decrypt_segment,
    parse_stream_playlist,
    segment_audio_length,
)
from sxm.api.payloads import episode_payload
from sxm.api.routing import BaseRequestHandler, route
from sxm.api.shows import filter_items_by_channel

from .streaming import (
    StreamingMixin,
    _content_disposition,
    _wants_icy,
    parse_byte_range,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator

    from sxm.api.client import SXMClientAsync

log = logging.getLogger(__name__)

# how many segment sizing probes run at once
EPISODE_PROBE_CONCURRENCY = 50
# how much of a segment's start is fetched to find its ADTS offset; an
# ADTS frame is at most 8191 bytes so this always covers the first one
SEGMENT_PROBE_PREFIX = 16 * 1024
# how much of a segment's end is fetched to read its last CBC block
SEGMENT_PROBE_SUFFIX = 64


async def _format_title(show: str | None, title: str) -> str:
    """Builds an episode's ICY title: `Show - Episode`, or just the episode"""

    return f"{show} - {title}" if show is not None else title


class _EpisodeMediaUnavailableError(Exception):
    """Raised when an episode's audio cannot be planned or fetched"""


class _EpisodeMediaPlan(NamedTuple):
    # segments in play order and the decrypted byte length each contributes
    segments: list[StreamSegment]
    lengths: list[int]
    # decrypted byte offset each segment starts at
    starts: list[int]
    # total decrypted byte length of the episode
    total: int


class EpisodesRequestHandler(BaseRequestHandler, StreamingMixin):
    """
    Serves on-demand episode browsing and playback

    `GET /` searches episodes or lists a show's or channel's episodes,
    supported filters:
        `q=<query>` text to search episode titles and descriptions for
        `show_id=<id>` list the episodes belonging to one show
        `channel_id=<channel>` only episodes on one channel (name, number, id,
            or GUID); on its own, lists the channel's episodes
    `GET /{episode_id}/` describes one episode
    `GET /{episode_id}/stream.m3u8` serves the episode's HLS playlist
    `GET /{episode_id}/stream.aac` serves the episode's decrypted AAC audio as
        a finite file with `Content-Length` and byte-range support, streamed
        from upstream one segment at a time
    `GET /{episode_id}/stream.m4a` serves the episode's AAC audio remuxed
        losslessly into an M4A (MP4) container (ffmpeg required), with an
        estimated `Content-Length` so downloads show progress
    `GET /{episode_id}/stream.mp3` serves the episode's MP3 audio as a
        progressive transcoded stream (ffmpeg required), also with an
        estimated `Content-Length` for downloads
    `GET /{episode_id}/{tail}` proxies a raw episode segment
    """

    def __init__(self, sxm: SXMClientAsync) -> None:
        super().__init__()
        self._sxm = sxm
        self._icy_titles: dict[str, tuple[float, str]] = {}
        self._media_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._plans: dict[tuple[str, str], _EpisodeMediaPlan] = {}

    @route("GET", "/", kind="episodes")
    async def _episodes(self, request: web.Request) -> web.Response:
        query = request.query.get("q")
        show_id = request.query.get("show_id")
        channel_id = request.query.get("channel_id")

        if query is None and show_id is None and channel_id is None:
            return web.json_response(
                {
                    "error": (
                        "one of the 'q', 'show_id' or 'channel_id' query "
                        "parameters is required"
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
                items = await self._sxm.search_episodes(query)
            elif show_id is not None:
                items = await self._sxm.get_show_episodes(show_id)
            elif channel is not None:
                items = await self._sxm.get_channel_episodes(channel)
        except Exception:  # noqa: BLE001
            items = None

        if items is None:
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        if (query is not None or show_id is not None) and channel is not None:
            items = filter_items_by_channel(items, channel)
        return web.json_response([episode_payload(item) for item in items])

    @route("GET", "/{episode_id}/", kind="episode")
    async def _episode(self, _request: web.Request, episode_id: str) -> web.Response:
        try:
            data = await self._sxm.get_episode(episode_id)
        except Exception:  # noqa: BLE001
            data = None
        if data is None:
            # an unknown episode is a permanent miss, not a service failure
            return web.Response(status=HTTPStatus.NOT_FOUND)
        return web.json_response(episode_payload(data))

    @route("GET", "/{episode_id}/stream.m3u8", kind="episode-playlist")
    async def _episode_playlist(
        self, _request: web.Request, episode_id: str
    ) -> web.Response:
        try:
            playlist = await self._sxm.get_episode_playlist(episode_id)
        except Exception:  # noqa: BLE001
            playlist = None
        if playlist is not None:
            return web.Response(
                status=HTTPStatus.OK,
                body=bytes(playlist, "utf-8"),
                headers={"Content-Type": "application/x-mpegURL"},
            )

        # distinguish an episode SXM does not know from a playback failure
        episode = await self._get_episode_data(episode_id)
        if episode is None:
            return web.Response(status=HTTPStatus.NOT_FOUND)
        return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)

    @route("GET", "/{episode_id}/stream.aac", kind="episode-aac")
    async def _episode_aac(
        self, request: web.Request, episode_id: str
    ) -> web.StreamResponse:
        info = await self._episode_info(episode_id)
        if info is None:
            return web.Response(status=HTTPStatus.NOT_FOUND)

        title = info.get("title") or episode_id
        show = info.get("show")
        if _wants_icy(request):
            return await self._serve_aac(
                request,
                name=title,
                genre=show,
                title_key=episode_id,
                fetch_title=lambda: _format_title(show, title),
                fallback_title=title,
                audio_factory=lambda: self._iter_episode_audio(episode_id),
            )

        try:
            plan = await self._episode_plan(episode_id)
        except _EpisodeMediaUnavailableError:
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        return await self._serve_episode_aac(
            request,
            episode_id,
            plan,
            name=title,
            genre=show,
            filename=episode_filename(info, episode_id, ".aac"),
        )

    @route("GET", "/{episode_id}/stream.m4a", kind="episode-m4a")
    async def _episode_m4a(
        self, request: web.Request, episode_id: str
    ) -> web.StreamResponse:
        info = await self._episode_info(episode_id)
        if info is None:
            return web.Response(status=HTTPStatus.NOT_FOUND)

        title = info.get("title") or episode_id
        show = info.get("show")
        # the remuxed M4A is about the size of the decrypted AAC audio; the
        # plan is best-effort here because streaming works without it
        estimate: int | None = None
        try:
            plan = await self._episode_plan(episode_id)
        except _EpisodeMediaUnavailableError:
            plan = None
        if plan is not None:
            estimate = estimate_m4a_size(plan.total)
        return await self._serve_m4a(
            request,
            name=title,
            genre=show,
            audio_factory=lambda: self._iter_episode_audio(episode_id),
            filename=episode_filename(info, episode_id, ".m4a"),
            content_length=estimate,
        )

    @route("GET", "/{episode_id}/stream.mp3", kind="episode-mp3")
    async def _episode_mp3(
        self, request: web.Request, episode_id: str
    ) -> web.StreamResponse:
        info = await self._episode_info(episode_id)
        if info is None:
            return web.Response(status=HTTPStatus.NOT_FOUND)

        title = info.get("title") or episode_id
        show = info.get("show")
        estimate = estimate_mp3_size(
            info.get("duration_ms"),
            mp3_bitrate(getattr(self._sxm, "stream_quality", None)),
        )
        return await self._serve_mp3(
            request,
            name=title,
            genre=show,
            title_key=episode_id,
            fetch_title=lambda: _format_title(show, title),
            fallback_title=title,
            audio_factory=lambda: self._iter_episode_audio(episode_id),
            filename=episode_filename(info, episode_id, ".mp3"),
            content_length=estimate,
        )

    # the route table's catch-all: defined last so the greedy `{tail}`
    # cannot swallow the named routes above it. The tail must not end in a
    # slash, so a slashed file URL is a plain miss rather than a match

    @route("GET", "/{episode_id}/{tail:.+[^/]}", kind="episode-segment")
    async def _episode_segment(
        self, _request: web.Request, episode_id: str, tail: str
    ) -> web.Response:
        try:
            data = await self._sxm.get_episode_segment(episode_id, tail)
        except Exception:  # noqa: BLE001
            data = None
        if data is None:
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        return web.Response(
            status=HTTPStatus.OK,
            body=data,
            headers={"Content-Type": "audio/x-aac"},
        )

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------

    async def _get_episode_data(self, episode_id: str) -> dict[str, Any] | None:
        try:
            return await self._sxm.get_episode(episode_id)
        except Exception:  # noqa: BLE001
            return None

    async def _episode_info(self, episode_id: str) -> dict[str, Any] | None:
        """Builds an episode's payload, or None when SXM does not know it"""

        data = await self._get_episode_data(episode_id)
        if data is None:
            return None
        return episode_payload(data)

    def _plan_lock(self, key: tuple[str, str]) -> asyncio.Lock:
        lock = self._media_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._media_locks[key] = lock
        return lock

    async def _episode_plan(self, episode_id: str) -> _EpisodeMediaPlan:
        """
        Returns the cached byte layout for an episode, computing it on a miss

        Concurrent listeners for the same episode share one sizing pass
        through a per-episode lock.
        """

        key = (episode_id, str(getattr(self._sxm, "stream_quality", None)))
        plan = self._plans.get(key)
        if plan is not None:
            return plan
        lock = self._plan_lock(key)
        async with lock:
            plan = self._plans.get(key)
            if plan is None:
                plan = await self._build_plan(episode_id)
                self._plans[key] = plan
        return plan

    async def _build_plan(self, episode_id: str) -> _EpisodeMediaPlan:  # noqa: C901, PLR0915
        """
        Computes an episode's playable byte layout without downloading it

        Probes each segment's first and last bytes to work out the exact
        decrypted size it contributes. The sizes add up to the episode's
        total length, which lets the response advertise `Content-Length`
        and serve any byte range while audio streams from upstream one
        segment at a time.
        """

        try:
            playlist = await self._sxm.get_episode_playlist(episode_id)
        except Exception:  # noqa: BLE001
            playlist = None
        if playlist is None:
            msg = "episode playlist unavailable"
            raise _EpisodeMediaUnavailableError(msg)

        try:
            segments = parse_stream_playlist(playlist)
        except ValueError:
            msg = "episode playlist is malformed"
            raise _EpisodeMediaUnavailableError(msg) from None
        if not segments:
            msg = "episode playlist has no segments"
            raise _EpisodeMediaUnavailableError(msg)

        keys: dict[str, bytes] = {}
        for segment in segments:
            if segment.key_id is None:
                msg = "episode segment has no key"
                raise _EpisodeMediaUnavailableError(msg)
            if segment.key_id in keys:
                continue
            try:
                key = await self._sxm.get_playback_key(segment.key_id)
            except Exception:  # noqa: BLE001
                key = None
            if key is None:
                msg = "episode playback key unavailable"
                raise _EpisodeMediaUnavailableError(msg)
            keys[segment.key_id] = key

        semaphore = asyncio.Semaphore(EPISODE_PROBE_CONCURRENCY)

        async def probe(segment: StreamSegment) -> int:
            async with semaphore:
                try:
                    prefix_result, suffix_result = await asyncio.gather(
                        self._sxm.get_episode_segment_range(
                            episode_id,
                            segment.uri,
                            f"bytes=0-{SEGMENT_PROBE_PREFIX - 1}",
                        ),
                        self._sxm.get_episode_segment_range(
                            episode_id,
                            segment.uri,
                            f"bytes=-{SEGMENT_PROBE_SUFFIX}",
                        ),
                    )
                except Exception:  # noqa: BLE001
                    msg = "episode segment unavailable"
                    raise _EpisodeMediaUnavailableError(msg) from None
            if prefix_result is None or suffix_result is None:
                msg = "episode segment unavailable"
                raise _EpisodeMediaUnavailableError(msg)
            if segment.key_id is None:
                msg = "episode segment has no key"
                raise _EpisodeMediaUnavailableError(msg)

            prefix, total_size = prefix_result
            suffix, _suffix_total = suffix_result
            if segment.iv is not None:
                iv = segment.iv
            else:
                # the hls spec derives the iv from the media sequence number
                iv = segment.seq.to_bytes(16, "big")
            length = segment_audio_length(
                prefix, suffix, total_size, keys[segment.key_id], iv
            )
            if length is None:
                msg = "episode segment could not be decrypted"
                raise _EpisodeMediaUnavailableError(msg)
            return length

        results = await asyncio.gather(
            *(probe(segment) for segment in segments), return_exceptions=True
        )
        lengths: list[int] = []
        for result in results:
            if isinstance(result, BaseException):
                if isinstance(result, _EpisodeMediaUnavailableError):
                    raise result
                msg = "episode segment probe failed"
                raise _EpisodeMediaUnavailableError(msg) from result
            lengths.append(result)

        starts: list[int] = []
        total = 0
        for length in lengths:
            starts.append(total)
            total += length
        if total <= 0:
            msg = "episode contained no audio"
            raise _EpisodeMediaUnavailableError(msg)
        return _EpisodeMediaPlan(
            segments=segments, lengths=lengths, starts=starts, total=total
        )

    async def _serve_episode_aac(
        self,
        request: web.Request,
        episode_id: str,
        plan: _EpisodeMediaPlan,
        *,
        name: str,
        genre: str | None,
        filename: str,
    ) -> web.StreamResponse:
        """
        Streams an episode's decrypted AAC audio with a known length

        The plan gives the exact byte layout, so the response announces
        `Content-Length`, accepts single byte ranges, and streams only the
        segments covering the requested span.
        """

        size = plan.total
        headers = self._stream_headers(request, name, genre, "audio/aac")
        headers["Accept-Ranges"] = "bytes"
        headers["Content-Disposition"] = _content_disposition(filename)

        range_header = None
        request_headers = getattr(request, "headers", None)
        if request_headers is not None:
            range_header = request_headers.get("Range")

        start, end = 0, size - 1
        status = HTTPStatus.OK
        if range_header:
            try:
                parsed = parse_byte_range(range_header, size)
            except ValueError:
                return web.Response(
                    status=HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE,
                    headers={
                        "Content-Range": f"bytes */{size}",
                        "Accept-Ranges": "bytes",
                    },
                )
            if parsed is not None:
                start, end = parsed
                status = HTTPStatus.PARTIAL_CONTENT
                headers["Content-Range"] = f"bytes {start}-{end}/{size}"

        length = end - start + 1
        headers["Content-Length"] = str(length)

        first_index = max(bisect.bisect_right(plan.starts, start) - 1, 0)
        last_index = bisect.bisect_right(plan.starts, end) - 1
        chunks = self._iter_episode_slice(
            episode_id, plan, first_index, last_index, start, end
        )

        # pull the first slice before committing to a response, so a
        # segment that cannot be fetched still answers 503 cleanly
        try:
            first_chunk = await chunks.__anext__()
        except StopAsyncIteration:
            first_chunk = b""
        except _EpisodeMediaUnavailableError:
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)

        response = web.StreamResponse(status=status, headers=headers)
        try:
            await response.prepare(request)
            if first_chunk:
                await response.write(first_chunk)
            async for chunk in chunks:
                await response.write(chunk)
        except (ConnectionError, CancelledError):
            # the listener hung up or the server is shutting down
            pass
        except _EpisodeMediaUnavailableError:
            log.warning(
                "Episode %s stream ended early: an upstream segment was unavailable",
                episode_id,
            )
        finally:
            with contextlib.suppress(Exception):
                await chunks.aclose()

        return response

    async def _iter_episode_slice(
        self,
        episode_id: str,
        plan: _EpisodeMediaPlan,
        first_index: int,
        last_index: int,
        start: int,
        end: int,
    ) -> AsyncGenerator[bytes]:
        """Yields the decrypted audio for one global byte span of an episode"""

        for index in range(first_index, last_index + 1):
            segment = plan.segments[index]
            if segment.key_id is None:
                msg = "episode segment has no key"
                raise _EpisodeMediaUnavailableError(msg)

            try:
                data = await self._sxm.get_episode_segment(episode_id, segment.uri)
            except Exception:  # noqa: BLE001
                data = None
            if data is None:
                msg = "episode segment unavailable"
                raise _EpisodeMediaUnavailableError(msg)

            try:
                key = await self._sxm.get_playback_key(segment.key_id)
            except Exception:  # noqa: BLE001
                key = None
            if key is None:
                msg = "episode playback key unavailable"
                raise _EpisodeMediaUnavailableError(msg)

            try:
                audio = decrypt_segment(segment, data, key)
            except ValueError:
                msg = "episode segment could not be decrypted"
                raise _EpisodeMediaUnavailableError(msg) from None

            segment_start = plan.starts[index]
            local_start = max(start - segment_start, 0)
            local_end = min(end - segment_start + 1, len(audio))
            if local_end > local_start:
                yield audio[local_start:local_end]

    async def _iter_episode_audio(self, episode_id: str) -> AsyncIterator[bytes]:
        """
        Yields an episode's decrypted audio, segment by segment

        A VOD episode is a fixed stream: every segment the playlist lists is
        fetched once, decrypted and passed on in order. Used for progressive
        ICY, M4A and MP3 streaming, where listeners should hear audio before
        the whole episode has been fetched.
        """

        try:
            playlist = await self._sxm.get_episode_playlist(episode_id)
        except Exception:  # noqa: BLE001
            playlist = None
        if playlist is None:
            return

        try:
            segments = parse_stream_playlist(playlist)
        except ValueError:
            return

        for segment in segments:
            if segment.key_id is None:
                continue

            data = await self._sxm.get_episode_segment(episode_id, segment.uri)
            if data is None:
                continue

            key = await self._sxm.get_playback_key(segment.key_id)
            if key is None:
                continue

            try:
                audio = decrypt_segment(segment, data, key)
            except ValueError:
                continue

            yield audio
