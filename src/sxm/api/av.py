"""Shared PyAV helpers: ADTS packet splitting, AAC remux and transcode."""

from __future__ import annotations

import io
import logging
import queue
import shutil
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import av

from sxm.api.audio import M4A_FRAGMENT_MICROSECONDS
from sxm.api.hls import find_adts

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from av.container import InputContainer

log = logging.getLogger(__name__)


# a writable file-like sink `av.open` can write into: a file object or
# any object with `write`/`flush`/`close` (e.g. a queue-backed writer)
class Sink(Protocol):
    """A writable file-like sink for `av.open`."""

    def write(self, data: bytes, /) -> object: ...  # noqa: D102

    def flush(self) -> None: ...  # noqa: D102

    def close(self) -> None: ...  # noqa: D102


# an ADTS frame's sync word: first byte 0xFF, second byte's top bits 0xF0
ADTS_SYNC_BYTE = 0xFF
ADTS_SYNC_MASK = 0xF0
ADTS_HEADER_BYTES = 7


def split_adts(data: bytes) -> Iterator[bytes]:
    """
    Split decrypted ADTS bytes into one packet per frame.

    Yields the bytes of each ADTS frame, dropping any lead-in bytes before
    the first frame `find_adts` accepts.
    """
    position = find_adts(data)
    while position + ADTS_HEADER_BYTES <= len(data):
        if (
            data[position] != ADTS_SYNC_BYTE
            or (data[position + 1] & 0xF6) != ADTS_SYNC_MASK
        ):
            break
        frame_len = (
            (data[position + 3] & 0x03) << 11
            | data[position + 4] << 3
            | (data[position + 5] & 0xE0) >> 5
        )
        if frame_len < ADTS_HEADER_BYTES or position + frame_len > len(data):
            break
        yield data[position : position + frame_len]
        position += frame_len


def _parse_bitrate(bitrate: str) -> int:
    """Parse a bitrate string like `256k` into bits per second."""
    text = bitrate.strip().lower()
    if text.endswith("k"):
        return int(float(text[:-1]) * 1000)
    if text.endswith("m"):
        return int(float(text[:-1]) * 1000000)
    return int(text)


def _decode_aac(packets: Iterable[bytes]) -> Iterator[av.AudioFrame]:
    """Decode ADTS packets into audio frames."""
    decoder = av.CodecContext.create("aac", "r")
    for packet in packets:
        yield from decoder.decode(av.Packet(packet))
    yield from decoder.decode()


def _mux_stream_copy(
    source: InputContainer, sink: Sink, *, container_format: str, **options: str
) -> None:
    """Mux a demuxed audio stream from `source` into `sink` unchanged."""
    stream = source.streams.audio[0]
    with av.open(sink, "w", format=container_format, options=options) as out:
        dst = out.add_stream_from_template(stream)
        bsf = av.BitStreamFilterContext("aac_adtstoasc", stream, dst)
        for packet in source.demux(audio=0):
            if packet.pts is None:
                break
            for filtered in bsf.filter(packet):
                filtered.stream = dst
                out.mux(filtered)
        for filtered in bsf.filter(None):
            filtered.stream = dst
            out.mux(filtered)


def remux_m4a(packets: Iterable[bytes], sink: Sink) -> None:
    """
    Stream-copy ADTS AAC packets into a fragmented MP4 on `sink`.

    The `aac_adtstoasc` bitstream filter repacks the ADTS framing into the
    ASC form the MP4 container mandates; fragments flush as they complete,
    so a listener hears audio long before the input ends.
    """
    # gather the packets into one ADTS stream, then demux/mux it
    data = b"".join(packets)
    with av.open(_BytesReader(data), "r", format="aac") as source:
        _mux_stream_copy(
            source,
            sink,
            container_format="mp4",
            movflags="frag_keyframe+empty_moov+default_base_moof",
            frag_duration=str(M4A_FRAGMENT_MICROSECONDS),
            flush_packets="1",
        )


class _QueueReader:
    """
    Blocking file-like reader fed from another thread via `put`/`close`.

    `av.open` demuxes from it while the feeder thread pushes decrypted
    ADTS bytes in, so a live stream flushes fragments as packets arrive
    instead of waiting for the whole input.
    """

    def __init__(self) -> None:
        self._queue: queue.Queue[bytes | None] = queue.Queue()
        self._buffer = bytearray()
        self._eof = False

    def put(self, data: bytes) -> None:
        """Queue one chunk of input bytes."""
        self._queue.put(data)

    def close(self) -> None:
        """Signal end of input; `read` returns `b""` once drained."""
        self._queue.put(None)

    def read(self, size: int = -1) -> bytes:
        """Read up to `size` bytes, blocking until data or EOF."""
        if size < 0:
            size = 32768
        while len(self._buffer) < size and not self._eof:
            chunk = self._queue.get()
            if chunk is None:
                self._eof = True
            else:
                self._buffer.extend(chunk)
        if not self._buffer:
            return b""
        out = bytes(self._buffer[:size])
        del self._buffer[: len(out)]
        return out


class _PacketReader:
    """
    Blocking iterable fed from another thread via `put`/`close`.

    `transcode_mp3` consumes it as its `packets` iterable while the
    feeder thread pushes decrypted ADTS bytes in, so encoding starts
    with the first packet instead of after the whole input.
    """

    def __init__(self) -> None:
        self._queue: queue.Queue[bytes | None] = queue.Queue()

    def put(self, data: bytes) -> None:
        """Queue one packet of input bytes."""
        self._queue.put(data)

    def close(self) -> None:
        """Signal end of input; iteration stops once drained."""
        self._queue.put(None)

    def __iter__(self) -> _PacketReader:
        return self

    def __next__(self) -> bytes:
        item = self._queue.get()
        if item is None:
            raise StopIteration
        return item


class _QueueSink:
    """
    Writable sink pushing every `write` chunk into a queue.

    `av` wraps it in its own `PyIOFile` and never calls `close`, so the
    queue consumer drains by `qsize()`/`get_nowait()` once the encoder
    finishes, not by a `None` sentinel.
    """

    def __init__(self, out: queue.Queue[bytes | None]) -> None:
        self._out = out

    def write(self, data: bytes, /) -> int:
        self._out.put(data)
        return len(data)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        return None


def remux_m4a_stream(reader: _QueueReader, sink: Sink) -> None:
    """
    Stream-copy ADTS from `reader` into a fragmented MP4 on `sink`.

    Like `remux_m4a`, but demuxes from a live reader so fragments flush
    as packets arrive instead of after the whole input is gathered.
    """
    with av.open(reader, "r", format="aac") as source:
        _mux_stream_copy(
            source,
            sink,
            container_format="mp4",
            movflags="frag_keyframe+empty_moov+default_base_moof",
            frag_duration=str(M4A_FRAGMENT_MICROSECONDS),
            flush_packets="1",
        )


def transcode_mp3(packets: Iterable[bytes], bitrate: str, sink: Sink) -> None:
    """
    Transcode ADTS AAC packets into an MP3 stream on `sink`.

    Decodes the packets and re-encodes them with `libmp3lame` at `bitrate`.
    """
    with av.open(sink, "w", format="mp3") as out:
        stream = out.add_stream("libmp3lame", rate=44100)
        stream.cctx.bit_rate = _parse_bitrate(bitrate)
        for frame in _decode_aac(packets):
            if frame.sample_rate != stream.cctx.sample_rate:
                continue
            for packet in stream.encode(frame):
                out.mux(packet)
        for packet in stream.drain():
            out.mux(packet)


def probe_duration(path: str) -> float | None:
    """
    Real play time of a media file in seconds, or None if unreadable.

    `container.duration` is in `av.time_base` microseconds; a missing or
    zero duration means the file holds no media.
    """
    try:
        with av.open(path, "r") as container:
            duration = container.duration
    except av.error.FFmpegError:
        log.warning("could not probe duration of %s", path)
        return None
    if duration is None or duration == 0:
        return None
    return duration / av.time_base


def splice(input_file: str, output_file: str, start: int, end: int) -> str | None:
    """
    Splice the `[start, end)` window off `input_file` into `output_file`.

    Stream-copies the audio (no re-encode), rebasing each piece's PTS/DTS
    so the output starts at zero. Returns `output_file`, or None when the
    window lies past the end of the input and no media was written.
    """
    Path(output_file).parent.mkdir(parents=True, exist_ok=True)
    with av.open(input_file, "r") as source:
        stream = source.streams.audio[0]
        time_base = stream.time_base
        source.seek(int(start / time_base), stream=stream)
        out_format = _output_format(output_file)
        with av.open(output_file, "w", format=out_format) as out:
            dst = out.add_stream_from_template(stream)
            bsf = None
            if Path(input_file).suffix.lower() == ".aac" and out_format in (
                "mp4",
                "mov",
                "m4a",
            ):
                bsf = av.BitStreamFilterContext("aac_adtstoasc", stream, dst)
            for packet in source.demux(audio=0):
                if packet.pts is None:
                    break
                seconds = packet.pts * time_base
                if seconds >= end:
                    break
                if seconds < start:
                    continue
                packet.pts = max(0, packet.pts - int(start / time_base))
                if packet.dts is not None:
                    packet.dts = max(0, packet.dts - int(start / time_base))
                filtered = bsf.filter(packet) if bsf else [packet]
                for filtered_packet in filtered:
                    filtered_packet.stream = dst
                    out.mux(filtered_packet)
            if bsf:
                for filtered_packet in bsf.filter(None):
                    filtered_packet.stream = dst
                    out.mux(filtered_packet)
    if probe_duration(output_file) is None:
        Path(output_file).unlink(missing_ok=True)
        return None
    return output_file


def splice_concat(windows: list[tuple[str, int, int]], output_file: str) -> str | None:
    """
    Splice one continuous cut out of ordered media chunk windows.

    Each window is spliced off with a stream copy, then the pieces are
    stitched with per-piece PTS rebasing, keeping the source audio
    bit-exact. Returns `output_file`, or None when any piece is empty.
    """
    temp_dir = tempfile.mkdtemp(prefix="sxm_splice_")
    try:
        pieces: list[str] = []
        for i, (input_file, start, end) in enumerate(windows):
            ext = Path(input_file).suffix
            piece = str(Path(temp_dir) / f"piece-{i}{ext}")
            if splice(input_file, piece, start, end) is None:
                return None
            pieces.append(piece)

        Path(output_file).parent.mkdir(parents=True, exist_ok=True)
        out_format = _output_format(output_file)
        with av.open(output_file, "w", format=out_format) as out:
            offset = 0
            dst = None
            for piece in pieces:
                with av.open(piece, "r") as source:
                    stream = source.streams.audio[0]
                    if dst is None:
                        dst = out.add_stream_from_template(stream)
                    bsf = None
                    if Path(piece).suffix.lower() == ".aac" and out_format in (
                        "mp4",
                        "mov",
                        "m4a",
                    ):
                        bsf = av.BitStreamFilterContext("aac_adtstoasc", stream, dst)
                    last_end = 0
                    for packet in source.demux(audio=0):
                        pts = packet.pts
                        if pts is None:
                            break
                        packet.pts = pts + offset
                        if packet.dts is not None:
                            packet.dts += offset
                        filtered = bsf.filter(packet) if bsf else [packet]
                        for filtered_packet in filtered:
                            filtered_packet.stream = dst
                            out.mux(filtered_packet)
                        last_end = pts + offset + (packet.duration or 0)
                    if bsf:
                        for filtered_packet in bsf.filter(None):
                            filtered_packet.stream = dst
                            out.mux(filtered_packet)
                    offset = last_end
        return output_file
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _output_format(output_file: str) -> str:
    """Map an output filename's extension to an `av` container format."""
    ext = Path(output_file).suffix.lower()
    if ext in (".mp4", ".m4a", ".mov"):
        return "mp4"
    if ext == ".ts":
        return "mpegts"
    if ext == ".mp3":
        return "mp3"
    return "adts"


class _BytesReader:
    """File-like reader over `bytes` for `av.open` input."""

    def __init__(self, data: bytes) -> None:
        self._buffer = io.BytesIO(data)

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        return self._buffer.read(size)

    def seekable(self) -> bool:
        return False

    def seek(self, *args: object, **kwargs: object) -> None:  # noqa: ARG002
        msg = "not seekable"
        raise OSError(msg)
