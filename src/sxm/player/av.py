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
        # hold one packet so a leading zero-duration packet can be fixed
        # before the caller muxes it: the HLS demuxer emits it at the same
        # PTS as its successor, and shifting the successor forward by its
        # own duration can land it on the next packet's PTS, which the
        # mpegts muxer rejects (EINVAL). Shift the held packet backward
        # instead, once its successor's duration is known.
        held: Packet[AudioStream] | None = None
        for packet in source.demux(audio=0):
            if self._stop.is_set():
                return
            if packet.pts is None:
                return
            if held is not None:
                if held.duration == 0:
                    held.duration = packet.duration or 2089
                    if held.pts is not None:
                        held.pts -= held.duration
                    if held.dts is not None:
                        held.dts -= held.duration
                yield held
            held = packet
        if held is not None and not self._stop.is_set():
            yield held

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
