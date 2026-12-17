import os
import pathlib
import shlex
import tempfile
import time
from typing import Optional, Tuple

from ..queue import EventMessage, EventTypes
from ..utils import FFmpeg, ffmpeg_audio_options, find_free_port, path_uri
from .base import SXMLoopedWorker

__all__ = ["HLSWorker"]


# `-c:a copy` belongs to the playback output that follows it, so the
# relayed stream keeps SXM's source AAC untouched; the optional stream
# file is a second output and appends its own options after
FFMPEG_COMMAND = (
    "ffmpeg -nostdin -y -loglevel warning -f hls -i {} -c:a copy -f mpegts {} "
)
FFMPEG_PROTOCOLS = [
    "udp",
    "unix",
]
# fetching the first segment from upstream (login, HLS ladder, segment
# fetch latency) can lag ffmpeg's launch by several seconds; the
# missing-stream-file check only fires once this window has passed
STREAM_FILE_GRACE = 30.0

# without an output folder every unix socket lands in one shared temp
# dir; the proxy-port keyed filenames keep concurrent instances apart
SOCKET_TEMP_DIR = "sxm-player-sockets"


class HLSWorker(SXMLoopedWorker, FFmpeg):
    NAME = "hls"

    channel_id: str
    stream_file: Optional[str] = None
    stream_url: str
    stream_protocol: str
    playback_url: str

    _start: float = 0
    _stream_started: bool = False

    def __init__(
        self,
        ip: str,
        port: int,
        channel_id: str,
        stream_folder: Optional[str],
        stream_protocol: str = "udp",
        playback_port: Optional[int] = None,
        socket_folder: Optional[str] = None,
        export_mp3: bool = False,
        *args,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)

        self.stream_url = f"http://{ip}:{port}/{channel_id}.m3u8"
        self.channel_id = channel_id

        # several scoped recorders share one proxy port, so each gets its
        # own playback port; the shared worker keeps the historic port + 1,
        # and 0 lets a coexisting instance pick a free port at spawn time
        if playback_port is None:
            playback_port = port + 1
        elif playback_port == 0:
            playback_port = find_free_port(ip, udp=True)

        self.playback_url, output_options = self._get_playback_url(
            stream_protocol, ip, playback_port, channel_id, port, socket_folder
        )

        log_message = f"playing {self.stream_url} via {self.playback_url}"
        if stream_folder is not None:
            # the rolling buffer must stay a raw ADTS stream (or MP3 when
            # exporting): an mp4-family file only writes its moov atom at
            # a clean shutdown, so it is unreadable while growing
            ext = "mp3" if export_mp3 else "aac"
            self.stream_file = os.path.join(stream_folder, f"{channel_id}.{ext}")

            if pathlib.Path(self.stream_file).exists():
                pathlib.Path(self.stream_file).unlink()

            log_message += f" ({path_uri(self.stream_file)})"

            output_options = (
                f"{output_options} {ffmpeg_audio_options(self.stream_file)} "
                f"file:/{shlex.quote(self.stream_file)}"
            )

        self._log.info(log_message)
        self.command = FFMPEG_COMMAND.format(self.stream_url, output_options)

    def _get_playback_url(
        self,
        stream_protocol: str,
        ip: str,
        port: int,
        channel_id: str,
        proxy_port: int,
        socket_folder: Optional[str],
    ) -> Tuple[str, str]:
        if stream_protocol not in FFMPEG_PROTOCOLS:
            self._log.warning(
                f"Unknown stream protocol: {stream_protocol}, defaulting to udp"
            )
            stream_protocol = "udp"

        output_options = ""
        if stream_protocol == "udp":
            playback_url = f"udp://{ip}:{port}"
            output_options = f"{playback_url}"
        else:
            if socket_folder is None:
                socket_folder = os.path.join(tempfile.gettempdir(), SOCKET_TEMP_DIR)

            # the proxy port keys the socket to this instance, so
            # coexisting players recording the same channel do not
            # fight over one socket file in the shared folder
            pathlib.Path(socket_folder).mkdir(parents=True, exist_ok=True)
            socket_file = os.path.join(socket_folder, f"{channel_id}.{proxy_port}.sock")
            if pathlib.Path(socket_file).exists():
                pathlib.Path(socket_file).unlink()

            playback_url = f"unix:/{socket_file}"
            output_options = f"-listen 1 {playback_url}"

        return (playback_url, output_options)

    def loop(self):
        if not self._stream_started:
            # the stream starts lazily: a recorder spawned before the client
            # finished connecting waits here instead of erroring out
            if not self._state.sxm_running:
                return

            self._stream_started = True
            self._start = time.monotonic()
            self.start_ffmpeg()
            self.push_event(
                EventMessage(
                    self.name,
                    EventTypes.HLS_STREAM_STARTED,
                    (self.channel_id, self.playback_url),
                )
            )
            return

        now = time.monotonic()

        if not self._state.sxm_running:
            self._log.info(f"SXM Client is dead, stopping {self.name}")
            self.local_shutdown_event.set()
            return
        if not self.check_process():
            self._log.info(f"ffmpeg process is not active, stopping {self.name}")
            self.local_shutdown_event.set()
            return
        if (
            now - self._start > STREAM_FILE_GRACE
            and self.stream_file is not None
            and not pathlib.Path(self.stream_file).exists()
        ):
            self._log.info(f"stream file missing, stopping {self.name}")
            self.local_shutdown_event.set()
            return

        lines = self.read_errors()

        if len(lines) > 0:
            self._log.debug(f"adding {len(lines)} of stderr to shared memory")
            self.push_event(
                EventMessage(self.name, EventTypes.HLS_STDERROR_LINES, lines)
            )

    def cleanup(self):
        self.stop_ffmpeg()

        # scoped recorders stay silent: the supervisor synthesizes the
        # per-channel teardown (and restart) once it reaps the worker, so a
        # push here would race the replacement worker and kill it instead.
        # The shared recorder announces its own kill so the legacy trio
        # comes down even on a clean local exit
        if self.name == HLSWorker.NAME:
            self.push_event(EventMessage(self.name, EventTypes.KILL_HLS_STREAM, None))
