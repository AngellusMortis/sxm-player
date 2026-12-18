"""HTTP Server module for sxm"""

import contextlib
import json
import logging
import re
import sys
from asyncio import Task, get_event_loop, sleep
from collections import deque
from http import HTTPStatus
from time import monotonic
from typing import Any, Callable, Coroutine, Deque, Dict, List, NamedTuple, Optional

# ty's stubs miss asyncio's CancelledError re-export; import it from the
# exceptions submodule instead (py3.8+), falling back to where py3.7 keeps it
try:
    from asyncio.exceptions import CancelledError
except ImportError:
    from concurrent.futures import CancelledError

from aiohttp import web
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from sxm.client import SXMClient, SXMClientAsync
from sxm.models import XMLiveChannel, XMSong

__all__ = ["make_http_handler", "run_http_server"]

# a joined stream starts this many segments behind the live edge instead
# of replaying the whole rewind window
STREAM_JOIN_SEGMENTS = 3
# how many recently sent segment paths stay remembered, so overlapping
# windows are not replayed even when the playlist's sequence numbers rewind
STREAM_REMEMBERED_SEGMENTS = 60

# how far into a decrypted segment to look for the first adts frame
ADTS_SYNC_SCAN_LIMIT = 1024

KEY_ID_RE = re.compile(r'URI="/key/([^\"]+)"')
KEY_IV_RE = re.compile(r"IV=0x([0-9A-Fa-f]+)")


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


def make_http_handler(
    sxm: SXMClientAsync,
    precache: bool = True,
    on_segment: Optional[Callable[[str, float], None]] = None,
) -> Callable[[web.Request], Coroutine[Any, Any, web.StreamResponse]]:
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
    precache : bool
        Keep a background loop caching the segments of the active
        channel's playlist. Defaults to `True`
    on_segment : Optional[Callable[[str, float], None]]
        Callback invoked with `(segment path, wall-clock air time)` each
        time a playlist segment is served, when the client knows when it
        airs. Defaults to `None`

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

    async def cache_playlist_chunks(end: float, playlist: List[str]):
        for item in playlist:
            if monotonic() >= end:
                return

            while len(aac_cache) > 10:
                await sleep(1)

            if not item.startswith(("live/", "xtra/")):
                continue

            data = await sxm.get_segment(item)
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
            data = await sxm.get_segment(segment_path)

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
            if channel.is_xtra:
                # XTRA content is streamed on demand; live now-playing data
                # never exists for it, so say so instead of a generic 503
                return web.json_response(
                    {
                        "error": (
                            f"'{channel_q}' is an XTRA channel (curated clips "
                            "streamed on demand), so it has no live "
                            "now-playing data"
                        )
                    },
                    status=HTTPStatus.UNPROCESSABLE_ENTITY,
                )

            data = await sxm.get_now_playing(channel)
            if data is None:
                # SXM has no live data for the channel, or cannot be reached
                return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
            try:
                live = XMLiveChannel.from_dict(data)
            except (KeyError, ValueError):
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
        elif request.path.endswith(".aac") and "/" not in request.path[1:]:
            channel_id = request.path[1:-4]

            if await sxm.get_channel(channel_id) is None:
                # an unknown channel is a permanent miss, not a service failure
                return web.Response(status=HTTPStatus.NOT_FOUND)

            # top-level .aac paths are continuous adts streams, not segments:
            # decrypted media spliced end to end for players with no HLS
            # support (mpd, moode, plain ffplay)
            response = web.StreamResponse(headers={"Content-Type": "audio/aac"})
            response.enable_chunked_encoding()
            await response.prepare(request)

            stream_keys: Dict[str, bytes] = {}
            sent: Deque[str] = deque(maxlen=STREAM_REMEMBERED_SEGMENTS)
            last_seq: Optional[int] = None

            try:
                while True:
                    playlist = await get_playlist(channel_id)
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

                        data = await get_playlist_chunk(segment.uri)
                        if not data:
                            # a dead segment is remembered so it cannot
                            # stall every later poll
                            sent.append(segment.uri)
                            continue

                        key = stream_keys.get(segment.key_id)
                        if key is None:
                            key = await sxm.get_playback_key(segment.key_id)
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
                        await response.write(plain[offset:])
                        sent.append(segment.uri)
                        if last_seq is None or segment.seq > last_seq:
                            last_seq = segment.seq
                        wrote = True

                    # poll slowly at the live edge and quickly while
                    # catching up
                    await sleep(0.5 if wrote else 8.0)
            except (ConnectionResetError, ConnectionAbortedError, CancelledError):
                # the listener hung up or the server is shutting down
                pass

            return response
        elif request.path.endswith(".aac"):
            segment_path = request.path[1:]
            data = await get_playlist_chunk(segment_path)

            if data:
                if on_segment is not None:
                    air = sxm.segment_air_time(segment_path)
                    if air is not None:
                        on_segment(segment_path, air)

                response = web.Response(
                    status=HTTPStatus.OK,
                    body=data,
                    headers={"Content-Type": "audio/x-aac"},
                )
            else:
                response = web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        elif "/key/" in request.path:
            # segments are AES-128 encrypted with keys fetched by the id in
            # the playlist's `#EXT-X-KEY` URI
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
