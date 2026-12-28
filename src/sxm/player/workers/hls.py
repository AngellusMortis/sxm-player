"""Provide the HLS worker."""

from __future__ import annotations

import pathlib
import shlex
import tempfile
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

from typing_extensions import override  # noqa: UP035  # typing.override is 3.12+, floor is 3.11

from sxm.player.event_queue import EventMessage, EventTypes
from sxm.player.utils import (
    AudioFormat,
    FFmpeg,
    ffmpeg_audio_options,
    find_free_port,
    path_uri,
    probe_duration,
)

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
SOCKET_TEMP_DIR = "sxm-sockets"

# a stream buffer longer than this at the scheduled reset time forces a
# recorder restart, capping the rolling buffer's growth
STREAM_RESET_MIN_DURATION = 12 * 60 * 60


class HLSWorker(SXMLoopedWorker, FFmpeg):
    """Fetch and serve HLS streams."""

    NAME = "hls"

    # the relay and the raw stream buffer have no trailer to write, and
    # ffmpeg only acts on SIGTERM at its next playlist reload, up to a
    # segment length away
    _finalize_output = False

    channel_id: str
    stream_file: str | None = None
    stream_url: str
    stream_protocol: str
    playback_url: str

    _start: float = 0
    _stream_started: bool = False
    _stream_reset_at: tuple[int, int] | None = None
    _reset_last_check: date | None = None

    def __init__(
        self,
        ip: str,
        port: int,
        channel_id: str,
        stream_folder: str | None,
        stream_protocol: str = "udp",
        playback_port: int | None = None,
        socket_folder: str | None = None,
        audio_format: AudioFormat = AudioFormat.M4A,
        stream_reset_at: tuple[int, int] | None = None,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)

        self.stream_url = f"http://{ip}:{port}/api/channels/{channel_id}/live.m3u8"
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
            # the rolling buffer must stay a raw ADTS stream (or MP3 for
            # that format): an mp4-family file only writes its moov atom
            # at a clean shutdown, so it is unreadable while growing
            ext = audio_format.stream_ext
            self.stream_file = str(Path(stream_folder) / f"{channel_id}.{ext}")

            if pathlib.Path(self.stream_file).exists():
                pathlib.Path(self.stream_file).unlink()

            log_message += f" ({path_uri(self.stream_file)})"

            output_options = (
                f"{output_options} {ffmpeg_audio_options(self.stream_file)} "
                # stream_file is absolute, so the doubled slash completes a
                # canonical file:///authority-free URI
                f"file://{shlex.quote(self.stream_file)}"
            )

        self._stream_reset_at = stream_reset_at

        self._log.info(log_message)
        self.command = FFMPEG_COMMAND.format(self.stream_url, output_options)

    def _get_playback_url(
        self,
        stream_protocol: str,
        ip: str,
        port: int,
        channel_id: str,
        proxy_port: int,
        socket_folder: str | None,
    ) -> tuple[str, str]:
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
                socket_folder = str(Path(tempfile.gettempdir()) / SOCKET_TEMP_DIR)

            # the proxy port keys the socket to this instance, so
            # coexisting players recording the same channel do not
            # fight over one socket file in the shared folder
            pathlib.Path(socket_folder).mkdir(parents=True, exist_ok=True)
            socket_file = str(Path(socket_folder) / f"{channel_id}.{proxy_port}.sock")
            if pathlib.Path(socket_file).exists():
                pathlib.Path(socket_file).unlink()

            playback_url = f"unix:/{socket_file}"
            output_options = f"-listen 1 {playback_url}"

        return (playback_url, output_options)

    @override
    def loop(self) -> None:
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
            # drain stderr before shutting down: the exit reason is the
            # one thing that explains why the recorder died, and this is
            # the last loop pass that can still read the pipe. Capture the
            # exit code here too, before anything else can reap it, and
            # log both unconditionally so even a clean exit with empty
            # stderr leaves a reason in the log.
            lines = self.read_errors()
            if lines:
                self._log.warning(
                    "ffmpeg exited with stderr:\n" + "".join(lines).rstrip("\n")
                )
            exit_code = self.process.returncode if self.process is not None else None
            self._log.info(f"ffmpeg exited with code {exit_code}, stopping {self.name}")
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

        if self._check_scheduled_reset():
            # the buffer reset swapped ffmpeg underneath us; stderr from
            # the old process was drained at its stop, so this pass is done
            return

        lines = self.read_errors()

        if len(lines) > 0:
            self._log.debug(f"adding {len(lines)} of stderr to shared memory")
            self.push_event(
                EventMessage(self.name, EventTypes.HLS_STDERROR_LINES, lines)
            )

    def _check_scheduled_reset(self) -> bool:
        """
        Restarts the recorder once a day once the rolling buffer outgrew.

        the maximum length; the announced start re-anchors the archive
        math against the fresh stream file.

        The reset lands on a hard recorder restart (the buffer cannot be
        trimmed while ffmpeg appends to it), so the scheduled time defaults
        to a low-contention hour; only the archive block straddling the
        reset loses its tail, nothing spliced from the archive is affected.
        """
        if (
            self._stream_reset_at is None
            or self.stream_file is None
            # the shared recorder backs a live player; taking it down on
            # a schedule would kill playback. Scoped recorders rebuild
            # their own pipeline and no player listens to them directly
            or self.name == HLSWorker.NAME
        ):
            return False

        local = datetime.now()  # noqa: DTZ005
        today = local.date()
        if self._reset_last_check == today:
            return False

        reset_hour, reset_minute = self._stream_reset_at
        if (local.hour, local.minute) < (reset_hour, reset_minute):
            return False

        # probing a still-empty buffer only yields an unreadable-duration
        # warning (a recorder that just started writes no media for a
        # beat), so wait until it actually holds something; the stat is
        # cheap enough to redo on later loop passes
        stream_path = pathlib.Path(self.stream_file)
        if not stream_path.exists() or stream_path.stat().st_size == 0:
            return False

        # the moment the reset time passes, one probe decides for the day;
        # probing on every loop pass would hammer ffprobe
        self._reset_last_check = today

        duration = probe_duration(self.stream_file)
        if duration is None or duration <= STREAM_RESET_MIN_DURATION:
            return False

        self._log.info(
            f"stream file is {duration / 3600:.1f} hours long, resetting it "
            f"at the scheduled {reset_hour:02d}:{reset_minute:02d} local time"
        )
        self.stop_ffmpeg()
        if pathlib.Path(self.stream_file).exists():
            pathlib.Path(self.stream_file).unlink()
        # the missing-file grace must start over with the new ffmpeg
        self._start = time.monotonic()
        self.start_ffmpeg()
        # a fresh start re-anchors the parent's spawn time for this
        # channel; the server's next segment refreshes the anchor
        self.push_event(
            EventMessage(
                self.name,
                EventTypes.HLS_STREAM_STARTED,
                (self.channel_id, self.playback_url),
            )
        )
        return True

    @override
    def cleanup(self) -> None:
        self.stop_ffmpeg()

        # scoped recorders stay silent: the supervisor synthesizes the
        # per-channel teardown (and restart) once it reaps the worker, so a
        # push here would race the replacement worker and kill it instead.
        # The shared recorder announces its own kill so the legacy trio
        # comes down even on a clean local exit
        if self.name == HLSWorker.NAME:
            self.push_event(EventMessage(self.name, EventTypes.KILL_HLS_STREAM, None))
