"""HTTP Server module for sxm"""

import contextlib
import json
import logging
import re
import shutil
import sys
from asyncio import (
    StreamReader,
    StreamWriter,
    Task,
    create_subprocess_exec,
    get_event_loop,
    sleep,
    wait_for,
)
from asyncio import subprocess as async_subprocess
from collections import deque
from http import HTTPStatus
from time import monotonic
from typing import (
    AsyncIterator,
    Callable,
    Deque,
    Dict,
    List,
    NamedTuple,
    Optional,
    Tuple,
    cast,
)

# ty's stubs miss asyncio's CancelledError re-export; import it from the
# exceptions submodule instead (py3.8+), falling back to where py3.7 keeps it
try:
    from asyncio.exceptions import CancelledError
except ImportError:
    from concurrent.futures import CancelledError

# ty's stubs miss asyncio's TimeoutError re-export; concurrent.futures is
# where asyncio aliased it from on every supported python
from concurrent.futures import TimeoutError as AsyncTimeoutError

from aiohttp import web
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from sxm.models import QualitySize, XMChannel

from .client import SXMClient, SXMClientAsync
from .openapi import DOCS_URL, OPENAPI_URL, SWAGGER_UI_HTML, build_openapi_spec
from .payloads import channel_payload, channels_payload, now_playing_payload
from .routing import (
    BaseRequestHandler,
    ProxyMatch,
    route,
    trailing_slash_middleware,
)

__all__ = [
    "SXMRequestHandler",
    "make_http_handler",
    "proxy_match",
    "run_http_server",
]

log = logging.getLogger(__name__)

# a joined stream starts this many segments behind the live edge instead
# of replaying the whole rewind window
STREAM_JOIN_SEGMENTS = 3
# how many recently sent segment paths stay remembered, so overlapping
# windows are not replayed even when the playlist's sequence numbers rewind
STREAM_REMEMBERED_SEGMENTS = 60

# how far into a decrypted segment to look for the first adts frame
ADTS_SYNC_SCAN_LIMIT = 1024

# bytes of audio between two ICY metadata blocks; icecast clients read
# this back from the `icy-metaint` response header
ICY_METAINT = 16000
# how long a fetched now-playing title stays fresh, so every metadata
# block does not cost another SXM request
ICY_TITLE_TTL = 30.0

# how long a finished transcoder has to exit gracefully before it is killed
TRANSCODER_STOP_TIMEOUT = 5.0
# how much transcoder output to move per read
TRANSCODER_CHUNK = 4096

# libmp3lame bitrate for each stream quality the proxy can serve
MP3_BITRATES: Dict[QualitySize, str] = {
    QualitySize.SMALL_64k: "64k",
    QualitySize.MEDIUM_128k: "128k",
    QualitySize.LARGE_256k: "256k",
}

KEY_ID_RE = re.compile(r'URI="/key/([^"]+)"')
KEY_IV_RE = re.compile(r"IV=0x([0-9A-Fa-f]+)")


def _wants_icy(request: web.Request) -> bool:
    """Tells whether the listener asked for ICY metadata (``Icy-MetaData: 1``)"""

    headers = getattr(request, "headers", None)
    return headers is not None and bool(headers.get("Icy-MetaData"))


async def _spawn_transcoder(*args: str) -> async_subprocess.Process:
    """
    Starts one ffmpeg transcoder, isolated here so tests can fake it

    The transcoder reads decrypted ADTS audio on stdin and writes MP3 on
    stdout; stderr is piped so a failed startup can be diagnosed.
    """

    return await create_subprocess_exec(
        *args,
        stdin=async_subprocess.PIPE,
        stdout=async_subprocess.PIPE,
        stderr=async_subprocess.PIPE,
    )


class _StreamSegment(NamedTuple):
    # one media segment of a served playlist, carrying the key line above it
    seq: int
    uri: str
    key_id: Optional[str]
    iv: Optional[bytes]


def _hls_decrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    """Decrypts an AES-128-CBC media segment and strips PKCS7 padding"""

    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    plain = decryptor.update(data) + decryptor.finalize()

    # padding is only stripped when it validates, so a segment that was not
    # padded keeps every byte
    pad = plain[-1] if plain else 0
    if 0 < pad <= 16 and plain[-pad:] == bytes([pad]) * pad:
        plain = plain[:-pad]
    return plain


def _find_adts(data: bytes) -> int:
    """
    Finds where a decrypted segment's audio starts

    The first ADTS frame is only accepted once the frame it claims to have
    also carries a sync word, so ID3 tags and other lead-in bytes drop off.
    Returns 0 when nothing validates, which stands for "keep everything".
    """

    limit = min(len(data) - 7, ADTS_SYNC_SCAN_LIMIT)
    for i in range(limit):
        if data[i] != 0xFF or (data[i + 1] & 0xF6) != 0xF0:
            continue
        frame_len = (
            (data[i + 3] & 0x03) << 11 | data[i + 4] << 3 | (data[i + 5] & 0xE0) >> 5
        )
        next_frame = i + frame_len
        if frame_len < 7 or next_frame + 2 > len(data):
            continue
        if data[next_frame] == 0xFF and (data[next_frame + 1] & 0xF6) == 0xF0:
            return i
    return 0


def _parse_stream_playlist(text: str) -> List[_StreamSegment]:
    """
    Collects a served playlist's segments in play order

    Each segment carries the `#EXT-X-KEY` line above it; a key line without
    an `IV` leaves it to the caller, which then derives it from the segment's
    media sequence number the way the HLS spec tells players to
    """

    seq = 0
    key_id: Optional[str] = None
    iv: Optional[bytes] = None
    segments: List[_StreamSegment] = []

    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            seq = int(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-KEY:"):
            match = KEY_ID_RE.search(line)
            key_id = match.group(1) if match else None
            match = KEY_IV_RE.search(line)
            if match is None:
                iv = None
            else:
                iv = bytes.fromhex(f"{int(match.group(1), 16):032x}")
        elif not line.startswith("#"):
            segments.append(_StreamSegment(seq, line, key_id, iv))
            seq += 1

    return segments


class SXMRequestHandler(BaseRequestHandler):
    """
    Serves the proxy's unified `/api/channels/` HTTP API

    Every stream, metadata and segment route lives under
    `/api/channels/{channel}/`: the lineup at `/api/channels/`, one
    channel's catalog entry at `/api/channels/{id}/`, live data at
    `/api/channels/{id}/now-playing/`, the HLS playlist at
    `/api/channels/{id}/live.m3u8`, continuous decrypted audio at
    `/api/channels/{id}/live.aac`, a transcoded copy of it at
    `/api/channels/{id}/live.mp3` (ffmpeg required), and any raw segment
    path under `/api/channels/{id}/{segment}`. AES-128 keys stay
    unprefixed at `/key/{id}/` because generated playlists embed that
    absolute URI in their `#EXT-X-KEY` lines. The API also describes
    itself: its OpenAPI spec is served at `/api/docs/openapi.json` with a
    Swagger UI page at `/api/docs/` (see `sxm.api.openapi`).

    Directories and documents keep a trailing slash; audio files do not.
    The trailing slash rule is enforced by `trailing_slash_middleware`,
    which every app serving this handler installs.

    The routing machinery (route collection, path matching, dispatch and
    app registration) lives on `BaseRequestHandler`; this class only
    declares the SXM routes and what their handlers need.
    """

    def __init__(
        self,
        sxm: SXMClientAsync,
        precache: bool = True,
        on_segment: Optional[Callable[[str, float], None]] = None,
    ):
        super().__init__()

        self._sxm = sxm
        self._precache = precache
        self._on_segment = on_segment

        self._aac_cache: Dict[str, bytes] = {}
        self._playlist_cache: Dict[str, str] = {}
        self._active_channel_id: Optional[str] = None
        self._cache_task: Optional[Task[None]] = None
        # last fetched ICY title per channel: monotonic stamp + title
        self._icy_titles: Dict[str, Tuple[float, str]] = {}

    async def cleanup(self) -> None:
        """Stops the precache loop and drops the cached data"""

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
        self, channel_id: Optional[str], initial_playlist: Optional[str] = None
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

    async def _cache_playlist_chunks(self, end: float, playlist: List[str]) -> None:
        for item in playlist:
            if monotonic() >= end:
                return

            while len(self._aac_cache) > 10:
                await sleep(1)

            if not item.startswith(("live/", "xtra/")):
                continue

            data = await self._sxm.get_segment(item)
            if data is not None:
                self._aac_cache[item] = data
            await sleep(1)

    async def _cache_playlist(self, channel_id: str, playlist: List[str]) -> None:
        start = monotonic() - 3

        while self._active_channel_id == channel_id:
            await self._cache_playlist_chunks(start + 5, playlist)

            new_playlist: Optional[str] = None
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

    async def _get_playlist_chunk(self, segment_path: str) -> Optional[bytes]:
        if segment_path in self._aac_cache:
            data = self._aac_cache[segment_path]
            del self._aac_cache[segment_path]
        else:
            data = await self._sxm.get_segment(segment_path)

        return data

    async def _get_playlist(self, channel_id: str) -> Optional[str]:
        if channel_id in self._playlist_cache:
            playlist: Optional[str] = self._playlist_cache[channel_id]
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

    @route("GET", "/api/channels/", kind="channels")
    async def _channels(self, request: web.Request) -> web.Response:
        try:
            raw_channels = await self._sxm.get_channels(xtra_channels=True)
        except Exception:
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

    @route("GET", "/api/channels/{channel_id}/", kind="channel")
    async def _channel(self, request: web.Request, channel_id: str) -> web.Response:
        channel = await self._sxm.get_channel(channel_id)

        if channel is None:
            # an unknown channel is a permanent miss, not a service failure
            return web.Response(status=HTTPStatus.NOT_FOUND)
        return web.json_response(channel_payload(channel))

    @route("GET", "/api/channels/{channel_id}/now-playing/", kind="now-playing")
    async def _now_playing(self, request: web.Request, channel_id: str) -> web.Response:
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

    @route("GET", "/api/channels/{channel_id}/live.m3u8", kind="playlist")
    async def _playlist(self, request: web.Request, channel_id: str) -> web.Response:
        if await self._sxm.get_channel(channel_id) is None:
            # an unknown channel is a permanent miss, not a service failure
            return web.Response(status=HTTPStatus.NOT_FOUND)

        playlist = await self._get_playlist(channel_id)

        if playlist:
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

    @route("GET", "/key/{key_id}/", kind="key")
    async def _playback_key(self, request: web.Request, key_id: str) -> web.Response:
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

    @route("GET", DOCS_URL, kind="docs")
    async def _docs_ui(self, request: web.Request) -> web.Response:
        """Serves the Swagger UI page describing the proxy's routes"""

        return web.Response(
            status=HTTPStatus.OK,
            body=SWAGGER_UI_HTML.encode("utf-8"),
            headers={"Content-Type": "text/html; charset=utf-8"},
        )

    @route("GET", OPENAPI_URL, kind="openapi")
    async def _openapi_spec(self, request: web.Request) -> web.Response:
        """Serves the OpenAPI description of the proxy's routes"""

        return web.Response(
            status=HTTPStatus.OK,
            body=json.dumps(build_openapi_spec()).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
        )

    # ------------------------------------------------------------------
    # continuous audio streams
    # ------------------------------------------------------------------

    def _stream_headers(
        self, request: web.Request, channel: XMChannel, content_type: str
    ) -> Dict[str, str]:
        """
        Builds the headers a continuous stream answers with

        The ICY announcement (`icy-name`, `icy-genre`, `icy-pub`) ships
        always; `icy-metaint` only when the listener asked for metadata,
        because a client that does not know to skip the metadata blocks
        would hear them as noise.
        """

        headers = {
            "Content-Type": content_type,
            "icy-name": channel.name,
            "icy-pub": "0",
        }
        if channel.genre:
            headers["icy-genre"] = channel.genre
        if _wants_icy(request):
            headers["icy-metaint"] = str(ICY_METAINT)
        return headers

    async def _icy_stream_title(self, channel: XMChannel) -> str:
        """
        Latest ICY `StreamTitle` for a channel, refreshed at most every
        `ICY_TITLE_TTL` seconds

        The cut on air comes from the same shared payload the CLI and
        `now-playing` route serve. XTRA channels (no live timeline) and
        SXM failures fall back to the channel's name: metadata is
        best-effort and must never interrupt audio.
        """

        now = monotonic()
        cached = self._icy_titles.get(channel.id)
        if cached is not None and now - cached[0] < ICY_TITLE_TTL:
            return cached[1]

        title = ""
        try:
            data = await self._sxm.get_now_playing(channel)
            if data is not None:
                payload = now_playing_payload(channel, data)
                if payload is not None:
                    artist = payload.get("artist") or ""
                    cut_title = payload.get("title") or ""
                    title = f"{artist} - {cut_title}".strip(" -")
        except Exception:
            # a malformed SXM payload must not take the stream down
            title = ""

        if not title:
            title = channel.name
        self._icy_titles[channel.id] = (now, title)
        return title

    async def _icy_block(self, channel: XMChannel) -> bytes:
        """
        Builds one ICY metadata block: a length byte counting 16-byte
        units, then `StreamTitle='…';` padded to that many units
        """

        meta = f"StreamTitle='{await self._icy_stream_title(channel)}';".encode()
        units = (len(meta) + 15) // 16
        if units > 255:
            units = 255
            meta = meta[: units * 16]
        return bytes([units]) + meta.ljust(units * 16, b"\x00")

    async def _iter_icy(
        self, channel: XMChannel, audio: AsyncIterator[bytes]
    ) -> AsyncIterator[bytes]:
        """
        Inserts ICY metadata blocks into an audio stream

        Audio passes through unchanged apart from being split so a block
        lands exactly on every `ICY_METAINT` byte boundary.
        """

        since = 0
        async for chunk in audio:
            pos = 0
            while pos < len(chunk):
                part = chunk[pos : pos + ICY_METAINT - since]
                pos += len(part)
                since += len(part)
                if part:
                    yield part
                if since >= ICY_METAINT:
                    yield await self._icy_block(channel)
                    since = 0

    async def _iter_audio(self, channel_id: str) -> AsyncIterator[bytes]:
        """
        Yields a channel's decrypted audio, segment by segment

        Joins the live edge `STREAM_JOIN_SEGMENTS` behind what the playlist
        offers and follows it from there, remembering recently sent
        segments so an overlapping window or a rewound sequence number does
        not replay audio.
        """

        stream_keys: Dict[str, bytes] = {}
        sent: Deque[str] = deque(maxlen=STREAM_REMEMBERED_SEGMENTS)
        last_seq: Optional[int] = None

        while True:
            playlist = await self._get_playlist(channel_id)
            if playlist is None:
                await sleep(0.5)
                continue

            try:
                segments = _parse_stream_playlist(playlist)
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

                data = await self._get_playlist_chunk(segment.uri)
                if not data:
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

                if segment.iv is not None:
                    iv = segment.iv
                else:
                    # the hls spec derives the iv from the media
                    # sequence number when the key line leaves it out
                    iv = segment.seq.to_bytes(16, "big")

                try:
                    plain = _hls_decrypt(data, key, iv)
                except ValueError:
                    # an unaligned segment cannot be decrypted and
                    # will not become decryptable; drop it
                    sent.append(segment.uri)
                    continue

                offset = _find_adts(plain)
                yield plain[offset:]
                sent.append(segment.uri)
                if last_seq is None or segment.seq > last_seq:
                    last_seq = segment.seq
                wrote = True

            # poll slowly at the live edge and quickly while catching up
            await sleep(0.5 if wrote else 8.0)

    @route("GET", "/api/channels/{channel_id}/live.aac", kind="aac")
    async def _aac_stream(
        self, request: web.Request, channel_id: str
    ) -> web.StreamResponse:
        channel = await self._sxm.get_channel(channel_id)
        if channel is None:
            # an unknown channel is a permanent miss, not a service failure
            return web.Response(status=HTTPStatus.NOT_FOUND)

        # a continuous adts stream, not segments: decrypted media spliced
        # end to end for players with no HLS support (mpd, moode, plain
        # ffplay)
        response = web.StreamResponse(
            headers=self._stream_headers(request, channel, "audio/aac")
        )
        response.enable_chunked_encoding()
        await response.prepare(request)

        audio: AsyncIterator[bytes] = self._iter_audio(channel_id)
        if _wants_icy(request):
            audio = self._iter_icy(channel, audio)
        try:
            async for raw_chunk in audio:
                await response.write(raw_chunk)
        except (ConnectionResetError, ConnectionAbortedError, CancelledError):
            # the listener hung up or the server is shutting down
            pass

        return response

    @route("GET", "/api/channels/{channel_id}/live.mp3", kind="mp3")
    async def _mp3_stream(
        self, request: web.Request, channel_id: str
    ) -> web.StreamResponse:
        channel = await self._sxm.get_channel(channel_id)
        if channel is None:
            # an unknown channel is a permanent miss, not a service failure
            return web.Response(status=HTTPStatus.NOT_FOUND)

        if shutil.which("ffmpeg") is None:
            log.warning(
                "%s's MP3 stream was requested, but ffmpeg is not installed; "
                "install ffmpeg to enable MP3 transcoding (the AAC stream "
                "at live.aac works without it)",
                channel_id,
            )
            return web.Response(
                status=HTTPStatus.NOT_FOUND,
                text=(
                    "MP3 transcoding requires ffmpeg, which is not "
                    "installed on the server"
                ),
            )

        # one transcoder per listener: the decrypted ADTS audio goes in on
        # stdin and MP3 comes out on stdout
        bitrate = MP3_BITRATES.get(getattr(self._sxm, "stream_quality", None), "128k")
        process = await _spawn_transcoder(
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "aac",
            "-i",
            "pipe:0",
            "-c:a",
            "libmp3lame",
            "-b:a",
            bitrate,
            "-f",
            "mp3",
            "pipe:1",
        )

        feeder = get_event_loop().create_task(
            self._feed_transcoder(process, channel_id)
        )
        drainer = get_event_loop().create_task(self._drain_transcoder_stderr(process))

        # a finished stream falls back to this until real audio proved
        # the transcoder works; EOF before audio means it exited right
        # away (bad channel, missing libmp3lame)
        response: web.StreamResponse = web.Response(
            status=HTTPStatus.SERVICE_UNAVAILABLE,
            text="MP3 transcoder failed to produce audio",
        )

        try:
            # PIPE-backed, so present whenever the transcoder spawned
            stdout = cast(StreamReader, process.stdout)
            first = await stdout.read(TRANSCODER_CHUNK)
            if not first:
                return response

            response = web.StreamResponse(
                headers=self._stream_headers(request, channel, "audio/mpeg")
            )
            response.enable_chunked_encoding()
            await response.prepare(request)

            audio: AsyncIterator[bytes] = self._iter_transcoded(process, first)
            if _wants_icy(request):
                audio = self._iter_icy(channel, audio)
            async for mp3_chunk in audio:
                await response.write(mp3_chunk)
        except (ConnectionResetError, ConnectionAbortedError, CancelledError):
            # the listener hung up or the server is shutting down
            pass
        finally:
            await self._stop_transcoder(process, feeder, drainer)

        return response

    async def _iter_transcoded(
        self, process: async_subprocess.Process, first: bytes
    ) -> AsyncIterator[bytes]:
        """Yields a running transcoder's MP3 output as it is produced"""

        stdout = cast(StreamReader, process.stdout)
        yield first
        while True:
            chunk = await stdout.read(TRANSCODER_CHUNK)
            if not chunk:
                return
            yield chunk

    async def _feed_transcoder(
        self, process: async_subprocess.Process, channel_id: str
    ) -> None:
        """Pipes a channel's decrypted audio into the transcoder's stdin"""

        stdin = cast(StreamWriter, process.stdin)
        try:
            async for chunk in self._iter_audio(channel_id):
                stdin.write(chunk)
                await stdin.drain()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            # the transcoder died; the read side notices and reports it
            pass
        finally:
            stdin.close()

    async def _drain_transcoder_stderr(self, process: async_subprocess.Process) -> None:
        """Keeps the transcoder's stderr empty so it cannot deadlock"""

        stderr = process.stderr
        if stderr is None:
            return
        data = await stderr.read()
        if data:
            log.warning("MP3 transcoder stderr: %s", data.decode("utf-8", "replace"))

    async def _stop_transcoder(
        self, process: async_subprocess.Process, *helpers: Task[None]
    ) -> None:
        """Cancels a transcoder's helper tasks and ends the transcoder itself"""

        for task in helpers:
            task.cancel()
            with contextlib.suppress(CancelledError):
                await task

        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.terminate()
                try:
                    await wait_for(process.wait(), TRANSCODER_STOP_TIMEOUT)
                except AsyncTimeoutError:
                    process.kill()
                    with contextlib.suppress(ProcessLookupError):
                        await process.wait()

    # the route table's catch-all: defined last so the greedy `{tail}`
    # cannot swallow the named routes above it. The tail must not end in a
    # slash, so a slashed file URL is a plain miss rather than a match

    @route("GET", "/api/channels/{channel_id}/{tail:.+[^/]}", kind="segment")
    async def _segment(
        self, request: web.Request, channel_id: str, tail: str
    ) -> web.Response:
        # the channel id in the URL is cosmetic; the rest of the path is
        # the raw SXM segment path, whatever channel it names
        data = await self._get_playlist_chunk(tail)

        if not data:
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)

        if self._on_segment is not None:
            air = self._sxm.segment_air_time(tail)
            if air is not None:
                self._on_segment(tail, air)

        return web.Response(
            status=HTTPStatus.OK,
            body=data,
            headers={"Content-Type": "audio/x-aac"},
        )


def make_http_handler(
    sxm: SXMClientAsync,
    precache: bool = True,
    on_segment: Optional[Callable[[str, float], None]] = None,
) -> SXMRequestHandler:
    """
    Creates and returns a configured `SXMRequestHandler` ready to be used
    by a `aiohttp.web.run_app` instance with your
    `SXMClientAsync`.

    Really useful if you want to create your own HTTP server as part
    of another application.

    The returned handler also carries a `cleanup` coroutine method
    that stops the precache loop and drops the cached data. Mount it
    behind `trailing_slash_middleware` so non-canonical trailing slashes
    redirect to the canonical URL.

    Parameters
    ----------
    sxm : SXMClientAsync
        SXM client to use
    precache : bool
        Keep a background loop caching the segments of the active
        channel's playlist. Defaults to `True`
    on_segment : Optional[Callable[[str, float], None]]
        Callback invoked with `(segment path, wall-clock air time)` each
        time a playlist segment is served, when the client knows when it
        airs. Defaults to `None`

    """

    return SXMRequestHandler(sxm, precache=precache, on_segment=on_segment)


def proxy_match(path: str) -> Optional[ProxyMatch]:
    """
    Matches a request path against the proxy's route table

    Returns the route's kind and captured path params without a handler
    Matches a request path against the proxy's route table without a handler
    instance, which is what lets other components (like the player's
    server worker) classify a request from its path alone. `kind` is one
    of `channels`, `channel`, `now-playing`, `playlist`, `aac`, `mp3`,
    `segment`, `key`, `docs` or `openapi`; `None` means the path names
    nothing the proxy serves.
    """

    for spec in SXMRequestHandler._route_specs():
        found = spec.pattern.match(path)
        if found is not None:
            return ProxyMatch(spec.kind, found.groupdict())
    return None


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

    app = web.Application(middlewares=[trailing_slash_middleware])
    handler = make_http_handler(sxm.async_client, precache=precache)
    handler.register_routes(app)

    # shut the precache loop and the session down cleanly on exit
    async def on_cleanup(_app: web.Application):
        await handler.cleanup()
        await sxm.async_client.close_session()

    app.on_cleanup.append(on_cleanup)
    try:
        logger.info("running SXM proxy server on http://%s:%s", ip, port)
        logger.info("API docs: http://%s:%s%s", ip, port, DOCS_URL)
        web.run_app(
            app,
            host=ip,
            port=port,
            access_log=logger,
            print=None,
        )
    except KeyboardInterrupt:
        pass
