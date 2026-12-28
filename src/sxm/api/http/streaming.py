"""Shared continuous-stream helpers for the HTTP API's audio routes."""

from __future__ import annotations

import contextlib
import logging
import shutil
from asyncio import (
    StreamReader,
    StreamWriter,
    Task,
    create_subprocess_exec,
    get_event_loop,
    wait_for,
)
from asyncio import subprocess as async_subprocess
from asyncio.exceptions import CancelledError
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from concurrent.futures import TimeoutError as AsyncTimeoutError
from http import HTTPStatus
from pathlib import Path
from time import monotonic
from typing import (
    TYPE_CHECKING,
    cast,
)
from urllib.parse import quote

from aiohttp import web

from sxm.api.audio import m4a_stream_args, mp3_bitrate, mp3_stream_args

if TYPE_CHECKING:
    from sxm.api.client import SXMClientAsync

log = logging.getLogger(__name__)

# a joined stream starts this many segments behind the live edge instead
# of replaying the whole rewind window
STREAM_JOIN_SEGMENTS = 3
# how many recently sent segment paths stay remembered, so overlapping
# windows are not replayed even when the playlist's sequence numbers rewind
STREAM_REMEMBERED_SEGMENTS = 60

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
# how much trailing Content-Length padding to write at once
PAD_CHUNK = 65536
# an mp4 `free` box header is 8 bytes: size + type
_BOX_HEADER_BYTES = 8
# an ICY metadata block is a single byte of unit count plus 16-byte units
_ICM_MAX_UNITS = 255

# an async callable that resolves a stream's current ICY title
TitleFetcher = Callable[[], Awaitable[str]]
# an async callable that builds a fresh audio iterator for one listener
AudioFactory = Callable[[], AsyncIterator[bytes]]


def _wants_icy(request: web.Request) -> bool:
    """Tells whether the listener asked for ICY metadata (``Icy-MetaData: 1``)"""

    headers = getattr(request, "headers", None)
    return headers is not None and bool(headers.get("Icy-MetaData"))


async def _spawn_transcoder(*args: str) -> async_subprocess.Process:
    """
    Starts one ffmpeg transcoder, isolated here so tests can fake it

    The transcoder reads decrypted ADTS audio on stdin and writes its
    output format on stdout; stderr is piped so a failed startup can be
    diagnosed.
    """

    return await create_subprocess_exec(
        *args,
        stdin=async_subprocess.PIPE,
        stdout=async_subprocess.PIPE,
        stderr=async_subprocess.PIPE,
    )


def parse_byte_range(header: str, size: int) -> tuple[int, int] | None:
    """
    Parses one HTTP `Range` header against a file's `size`

    Returns the inclusive `(start, end)` span, None when the header is not
    a single byte range (the caller should serve the whole file), or raises
    ValueError when the range cannot be satisfied (the caller answers 416).
    """

    if not header.startswith("bytes="):
        return None
    spec = header[len("bytes=") :].strip()
    if not spec or "," in spec or "-" not in spec:
        return None
    start_text, end_text = spec.split("-", 1)

    if start_text == "":
        try:
            suffix = int(end_text)
        except ValueError:
            return None
        if suffix <= 0 or size == 0:
            msg = "unsatisfiable range"
            raise ValueError(msg)
        start = max(size - suffix, 0)
        end = size - 1
    else:
        try:
            start = int(start_text)
            end = int(end_text) if end_text else size - 1
        except ValueError:
            return None

    if size == 0 or start >= size or end < start:
        msg = "unsatisfiable range"
        raise ValueError(msg)
    if end >= size:
        end = size - 1
    return start, end


def _content_disposition(filename: str) -> str:
    """Builds an inline `Content-Disposition` with an ASCII fallback"""

    ascii_name = filename.encode("ascii", "ignore").decode("ascii")
    ascii_name = ascii_name.replace('"', "_") or "episode" + Path(filename).suffix
    return f"inline; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"


def _padding_bytes(length: int, *, box: bool) -> Iterator[bytes]:
    """
    Yields `length` bytes of trailing padding for a padded response

    A zero tail is harmless after an MP3 stream (decoders stop at the last
    frame). An M4A stream gets a standard `free` box instead, so the padded
    file is still a valid MP4 (a zero tail can be misread as a box header);
    a remainder too small for a box header is zero-padded.
    """

    if box and length >= _BOX_HEADER_BYTES:
        yield length.to_bytes(4, "big") + b"free"
        length -= _BOX_HEADER_BYTES
    while length > 0:
        step = min(length, PAD_CHUNK)
        yield b"\x00" * step
        length -= step


class StreamingMixin:
    """
    ICY metadata and continuous AAC/MP3/M4A streaming shared by request handlers

    Hosts expose `self._sxm`, the shared `SXMClientAsync`, and
    `self._icy_titles`, the per-title cache of last-fetched ICY titles.
    """

    _sxm: SXMClientAsync
    _icy_titles: dict[str, tuple[float, str]]

    def _stream_headers(
        self,
        request: web.Request,
        name: str,
        genre: str | None,
        content_type: str,
        *,
        icy: bool = True,
    ) -> dict[str, str]:
        """
        Builds the headers a continuous stream answers with

        The ICY announcement (`icy-name`, `icy-genre`, `icy-pub`) ships
        always; `icy-metaint` only when the stream can interleave metadata
        and the listener asked for it, because a client that does not know
        to skip the metadata blocks would hear them as noise.
        """

        headers = {
            "Content-Type": content_type,
            "icy-name": name,
            "icy-pub": "0",
        }
        if genre is not None:
            headers["icy-genre"] = genre
        if icy and _wants_icy(request):
            headers["icy-metaint"] = str(ICY_METAINT)
        return headers

    async def _icy_stream_title(
        self, title_key: str, fetch_title: TitleFetcher, fallback_title: str
    ) -> str:
        """
        Latest ICY `StreamTitle` for a stream, refreshed at most every
        `ICY_TITLE_TTL` seconds

        `fetch_title` supplies the current title (best-effort: failures fall
        back to `fallback_title` so metadata never interrupts audio).
        """

        now = monotonic()
        cached = self._icy_titles.get(title_key)
        if cached is not None and now - cached[0] < ICY_TITLE_TTL:
            return cached[1]

        title = ""
        try:
            title = await fetch_title()
        except Exception:  # noqa: BLE001
            # a malformed SXM payload must not take the stream down
            title = ""

        if not title:
            title = fallback_title
        self._icy_titles[title_key] = (now, title)
        return title

    async def _icy_block(
        self, title_key: str, fetch_title: TitleFetcher, fallback_title: str
    ) -> bytes:
        """
        Builds one ICY metadata block: a length byte counting 16-byte
        units, then `StreamTitle='…';` padded to that many units
        """

        title = await self._icy_stream_title(title_key, fetch_title, fallback_title)
        meta = f"StreamTitle='{title}';".encode()
        units = (len(meta) + 15) // 16
        if units > _ICM_MAX_UNITS:
            units = _ICM_MAX_UNITS
            meta = meta[: units * 16]
        return bytes([units]) + meta.ljust(units * 16, b"\x00")

    async def _iter_icy(
        self,
        title_key: str,
        fetch_title: TitleFetcher,
        fallback_title: str,
        audio: AsyncIterator[bytes],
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
                    yield await self._icy_block(title_key, fetch_title, fallback_title)
                    since = 0

    async def _serve_chunked(
        self,
        request: web.Request,
        *,
        name: str,
        genre: str | None,
        content_type: str,
        title_key: str,
        fetch_title: TitleFetcher,
        fallback_title: str,
        audio_factory: AudioFactory,
    ) -> web.StreamResponse:
        """
        Serves a chunked stream whose length is not known in advance

        ICY metadata blocks, when requested, are interleaved into the audio
        on `ICY_METAINT` byte boundaries.
        """

        response = web.StreamResponse(
            headers=self._stream_headers(request, name, genre, content_type)
        )
        response.enable_chunked_encoding()

        audio: AsyncIterator[bytes] = audio_factory()
        if _wants_icy(request):
            audio = self._iter_icy(title_key, fetch_title, fallback_title, audio)
        try:
            await response.prepare(request)
            async for raw_chunk in audio:
                await response.write(raw_chunk)
        except (ConnectionError, CancelledError):
            # the listener hung up or the server is shutting down
            pass

        return response

    async def _serve_aac(
        self,
        request: web.Request,
        *,
        name: str,
        genre: str | None,
        title_key: str,
        fetch_title: TitleFetcher,
        fallback_title: str,
        audio_factory: AudioFactory,
    ) -> web.StreamResponse:
        """
        Serves a continuous decrypted AAC stream to one listener

        A continuous adts stream, not segments: decrypted media spliced end
        to end for players with no HLS support (mpd, moode, plain ffplay).
        """

        return await self._serve_chunked(
            request,
            name=name,
            genre=genre,
            content_type="audio/aac",
            title_key=title_key,
            fetch_title=fetch_title,
            fallback_title=fallback_title,
            audio_factory=audio_factory,
        )

    async def _serve_mp3(
        self,
        request: web.Request,
        *,
        name: str,
        genre: str | None,
        title_key: str,
        fetch_title: TitleFetcher,
        fallback_title: str,
        audio_factory: AudioFactory,
        filename: str | None = None,
        content_length: int | None = None,
    ) -> web.StreamResponse:
        """
        Serves a live-transcoded MP3 stream to one listener

        One `ffmpeg` process per listener: the decrypted ADTS audio goes in
        on stdin and MP3 comes out on stdout. Needs `ffmpeg` on the server.
        The stream is chunked because transcoded output has no known length;
        `filename`, when given, sets the `Content-Disposition` download name.
        `content_length`, when given, advertises an estimated length and pads
        the tail instead of chunking (skipped when ICY metadata is requested,
        because those blocks add bytes of their own).
        """

        bitrate = mp3_bitrate(getattr(self._sxm, "stream_quality", None))
        return await self._serve_transcoded(
            request,
            name=name,
            genre=genre,
            content_type="audio/mpeg",
            label="MP3",
            command=mp3_stream_args(bitrate),
            audio_factory=audio_factory,
            filename=filename,
            icy=(title_key, fetch_title, fallback_title),
            content_length=content_length,
        )

    async def _serve_m4a(
        self,
        request: web.Request,
        *,
        name: str,
        genre: str | None,
        audio_factory: AudioFactory,
        filename: str | None = None,
        content_length: int | None = None,
    ) -> web.StreamResponse:
        """
        Serves an episode's AAC audio losslessly remuxed into M4A (MP4)

        One `ffmpeg` process per listener copies the decrypted ADTS audio
        into a fragmented MP4 container on stdout, flushing each fragment
        as it completes. Needs `ffmpeg` on the server. The stream is
        chunked because the fragmented container's length is not known in
        advance; `content_length`, when given, advertises an estimated
        length and pads the tail with a `free` box instead. ICY metadata is
        deliberately not offered: interleaving metadata blocks would
        corrupt the MP4 box structure.
        """

        return await self._serve_transcoded(
            request,
            name=name,
            genre=genre,
            content_type="audio/mp4",
            label="M4A",
            command=m4a_stream_args(),
            audio_factory=audio_factory,
            filename=filename,
            content_length=content_length,
            pad_box=True,
        )

    async def _serve_transcoded(  # noqa: PLR0912
        self,
        request: web.Request,
        *,
        name: str,
        genre: str | None,
        content_type: str,
        label: str,
        command: Sequence[str],
        audio_factory: AudioFactory,
        filename: str | None = None,
        icy: tuple[str, TitleFetcher, str] | None = None,
        content_length: int | None = None,
        pad_box: bool = False,
    ) -> web.StreamResponse:
        """
        Serves an audio stream produced live by one ffmpeg process per listener

        `command` is the full ffmpeg argv reading piped audio on stdin and
        writing its output on stdout, and `label` names the format in
        warnings. Without `content_length` the stream is chunked because the
        output has no known length; with it the response advertises that
        estimated length and pads the tail to match, so downloads show a
        progress bar (the estimate is an upper bound, so the audio itself is
        never cut short). `filename`, when given, sets the
        `Content-Disposition` download name. `icy` (`title_key`,
        `fetch_title`, `fallback_title`) interleaves ICY metadata blocks
        when the listener asked for them, in which case the estimated length
        is not used: metadata bytes would be counted against the audio.
        """

        if shutil.which("ffmpeg") is None:
            log.warning(
                "%s's %s stream was requested, but ffmpeg is not installed; "
                "install ffmpeg to enable %s output (the AAC stream works "
                "without it)",
                name,
                label,
                label,
            )
            return web.Response(
                status=HTTPStatus.NOT_FOUND,
                text=(
                    f"{label} output requires ffmpeg, which is not "
                    "installed on the server"
                ),
            )

        process = await _spawn_transcoder(*command)
        feeder = get_event_loop().create_task(
            self._feed_transcoder(process, audio_factory())
        )
        drainer = get_event_loop().create_task(
            self._drain_transcoder_stderr(process, label)
        )

        if content_length is not None and icy is not None and _wants_icy(request):
            # ICY metadata blocks add bytes beyond the audio, so an
            # estimated audio length would cut the stream short
            content_length = None

        response: web.StreamResponse = web.Response(
            status=HTTPStatus.SERVICE_UNAVAILABLE,
            text=f"{label} transcoder failed to produce audio",
        )

        try:
            # PIPE-backed, so present whenever the transcoder spawned
            stdout = cast("StreamReader", process.stdout)
            first = await stdout.read(TRANSCODER_CHUNK)
            if not first:
                return response

            headers = self._stream_headers(
                request,
                name,
                genre,
                content_type,
                icy=icy is not None,
            )
            if filename is not None:
                headers["Content-Disposition"] = _content_disposition(filename)
            if content_length is not None:
                headers["Content-Length"] = str(content_length)
            response = web.StreamResponse(headers=headers)
            if content_length is None:
                response.enable_chunked_encoding()
            await response.prepare(request)

            audio: AsyncIterator[bytes] = self._iter_transcoded(process, first)
            if icy is not None and _wants_icy(request):
                title_key, fetch_title, fallback_title = icy
                audio = self._iter_icy(title_key, fetch_title, fallback_title, audio)
            written = 0
            async for raw in audio:
                chunk = raw
                if content_length is not None:
                    remaining = content_length - written
                    if remaining <= 0:
                        break
                    if len(chunk) > remaining:
                        log.warning(
                            "estimated %s stream length was too short; "
                            "dropping %d trailing bytes",
                            label,
                            len(chunk) - remaining,
                        )
                        chunk = chunk[:remaining]
                await response.write(chunk)
                written += len(chunk)
            if content_length is not None and written < content_length:
                for pad in _padding_bytes(content_length - written, box=pad_box):
                    await response.write(pad)
        except (ConnectionError, CancelledError):
            # the listener hung up or the server is shutting down
            pass
        finally:
            await self._stop_transcoder(process, feeder, drainer)

        return response

    async def _iter_transcoded(
        self, process: async_subprocess.Process, first: bytes
    ) -> AsyncIterator[bytes]:
        """Yields a running transcoder's output as it is produced"""

        stdout = cast("StreamReader", process.stdout)
        yield first
        while True:
            chunk = await stdout.read(TRANSCODER_CHUNK)
            if not chunk:
                return
            yield chunk

    async def _feed_transcoder(
        self, process: async_subprocess.Process, audio: AsyncIterator[bytes]
    ) -> None:
        """Pipes an audio iterator into the transcoder's stdin"""

        stdin = cast("StreamWriter", process.stdin)
        try:
            async for chunk in audio:
                stdin.write(chunk)
                await stdin.drain()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            # the transcoder died; the read side notices and reports it
            pass
        finally:
            stdin.close()

    async def _drain_transcoder_stderr(
        self, process: async_subprocess.Process, label: str
    ) -> None:
        """Keeps the transcoder's stderr empty so it cannot deadlock"""

        stderr = process.stderr
        if stderr is None:
            return
        data = await stderr.read()
        if data:
            log.warning(
                "%s transcoder stderr: %s", label, data.decode("utf-8", "replace")
            )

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
