"""PyAV recorder: demux HLS/MPEG-TS and mux to one or two outputs."""

from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING, cast

import av

from sxm.player.utils import MP3_BITRATE

if TYPE_CHECKING:
    from collections.abc import Iterator

    from av.audio.stream import AudioStream
    from av.container import InputContainer, OutputContainer
    from av.packet import Packet

log = logging.getLogger(__name__)


class AvRecorder:
    """
    Demux an HLS or MPEG-TS input and mux it to one or two outputs.

    The demux loop runs on a thread; `start` returns once the loop is
    running and `stop` closes the output containers (flushing trailers)
    instead of signalling. `read_errors` drains the log
    lines captured from `av`'s error handler, so a worker can push them
    through the same event the recorder's stderr drain used to feed.
    """

    def __init__(
        self,
        input_url: str,
        outputs: list[str],
        *,
        input_format: str = "hls",
        mp3_output: str | None = None,
    ) -> None:
        self.input_url = input_url
        self.outputs = outputs
        self.input_format = input_format
        self.mp3_output = mp3_output
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._errors: list[str] = []
        self._error_lock = threading.Lock()
        self._alive = False

    def start(self) -> None:
        """Start the demux loop on a thread."""
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def is_alive(self) -> bool:
        """Return whether the demux loop is still running."""
        return self._alive

    def stop(self) -> None:
        """Stop the loop and close the output containers."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)

    def read_errors(self) -> list[str]:
        """Drain the captured `av` error lines."""
        with self._error_lock:
            lines, self._errors = self._errors, []
        return lines

    def _run(self) -> None:
        self._alive = True
        try:
            self._loop()
        except av.error.FFmpegError as ex:
            self._record_error(str(ex))
        finally:
            self._alive = False

    def _loop(self) -> None:
        with av.open(self.input_url, "r", format=self.input_format) as source:
            stream = source.streams.audio[0]
            containers = [
                av.open(url, "w", format=self._output_format(url))
                for url in self.outputs
            ]
            try:
                destinations = [
                    container.add_stream_from_template(stream)
                    for container in containers
                ]
                if self.mp3_output is not None:
                    self._transcode_mp3(source, stream, destinations, containers)
                else:
                    self._copy(source, destinations, containers)
            finally:
                for container in containers:
                    container.close()

    def _iter_packets(self, source: InputContainer) -> Iterator[Packet[AudioStream]]:
        # hold one packet so it can be rebased before the caller muxes
        # it: the HLS demuxer re-bases each segment's first packet to a
        # fixed PTS, so a zero-duration leading packet shares its PTS
        # with its successor and a later segment can start at an earlier
        # PTS than the previous packet. Either duplicate or backward
        # PTS makes the mpegts muxer reject the packet (EINVAL). Fix
        # the held packet once its successor is known, keeping yielded
        # PTS strictly increasing.
        held: Packet[AudioStream] | None = None
        prev_pts: int | None = None
        for packet in source.demux(audio=0):
            if self._stop.is_set():
                return
            if packet.pts is None:
                return
            if held is not None:
                prev_pts = self._rebase(held, packet, prev_pts)
                yield held
            held = packet
        if held is not None and not self._stop.is_set():
            prev_pts = self._rebase(held, None, prev_pts)
            yield held

    @staticmethod
    def _rebase(
        held: Packet[AudioStream],
        successor: Packet[AudioStream] | None,
        prev_pts: int | None,
    ) -> int | None:
        # return the PTS of the packet as yielded, so the caller can
        # keep yielded PTS strictly increasing
        if held.pts is None:
            return prev_pts
        if held.duration == 0:
            held.duration = (successor.duration if successor else 0) or 2089
            # step back one tick so the packet precedes its successor;
            # if that would land on or before the previous packet, step
            # back only enough to land one tick after it (the successor's
            # duplicate/backward check then fixes the successor)
            shift = 1
            if prev_pts is not None and held.pts - shift <= prev_pts:
                shift = held.pts - prev_pts - 1
            held.pts -= shift
            if held.dts is not None:
                held.dts -= shift
        elif prev_pts is not None and held.pts <= prev_pts:
            delta = prev_pts + 1 - held.pts
            held.pts += delta
            if held.dts is not None:
                held.dts += delta
        return held.pts

    def _copy(
        self,
        source: InputContainer,
        destinations: list[AudioStream],
        containers: list[OutputContainer],
    ) -> None:
        for packet in self._iter_packets(source):
            for container, dst in zip(containers, destinations, strict=True):
                packet.stream = dst
                container.mux(packet)

    def _transcode_mp3(
        self,
        source: InputContainer,
        stream: AudioStream,
        destinations: list[AudioStream],
        containers: list[OutputContainer],
    ) -> None:
        with av.open(cast("str", self.mp3_output), "w", format="mp3") as mp3_container:
            encoder = mp3_container.add_stream("libmp3lame", rate=44100)
            encoder.cctx.bit_rate = int(MP3_BITRATE.rstrip("k")) * 1000
            decoder = av.CodecContext.create(stream.codec_context.name, "r")
            for packet in self._iter_packets(source):
                for container, dst in zip(containers, destinations, strict=True):
                    packet.stream = dst
                    container.mux(packet)
                for frame in decoder.decode(packet):
                    if not isinstance(frame, av.AudioFrame):
                        continue
                    for encoded in encoder.encode(frame):
                        mp3_container.mux(encoded)
            for encoded in encoder.drain():
                mp3_container.mux(encoded)

    @staticmethod
    def _output_format(url: str) -> str:
        if url.endswith(".ts") or url.startswith(("udp://", "unix:")):
            return "mpegts"
        if url.endswith(".mp3"):
            return "mp3"
        if url.endswith((".m4a", ".mp4", ".mov")):
            return "mp4"
        return "adts"

    def _record_error(self, line: str) -> None:
        with self._error_lock:
            self._errors.append(line + "\n")
