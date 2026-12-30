"""Provide the HLS worker."""

from __future__ import annotations

import pathlib
import tempfile
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, override

from sxm.api.storage import get_filesystem_storage_backend
from sxm.player.av import AvRecorder
from sxm.player.event_queue import EventMessage, EventTypes
from sxm.player.utils import (
    AudioFormat,
    find_free_port,
    path_uri,
    probe_duration,
)

from .base import SXMLoopedWorker

__all__ = ["HLSWorker"]


RELAY_PROTOCOLS = [
    "udp",
    "unix",
]
# fetching the first segment from upstream (login, HLS ladder, segment
# fetch latency) can lag the recorder's launch by several seconds; the
# missing-stream-file check only fires once this window has passed
STREAM_FILE_GRACE = 30.0

# without an output folder every unix socket lands in one shared temp
# dir; the proxy-port keyed filenames keep concurrent instances apart
SOCKET_TEMP_DIR = "sxm-sockets"

# a stream buffer longer than this at the scheduled reset time forces a
# recorder restart, capping the rolling buffer's growth
STREAM_RESET_MIN_DURATION = 12 * 60 * 60


class HLSWorker(SXMLoopedWorker):
    """Fetch and serve HLS streams."""

    NAME = "hls"

    # the relay and the raw stream buffer have no trailer to write, so
    # the recorder closes its containers when the loop ends rather than
    # flushing a trailer
    channel_id: str
    stream_file: str | None = None
    stream_url: str
    stream_protocol: str
    playback_url: str

    _recorder: AvRecorder | None = None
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

        self.playback_url = self._get_playback_url(
            stream_protocol, ip, playback_port, channel_id, port, socket_folder
        )

        log_message = f"playing {self.stream_url} via {self.playback_url}"
        if stream_folder is not None:
            # the rolling buffer must stay a raw ADTS stream (or MP3 for
            # that format): an mp4-family file only writes its moov atom
            # at a clean shutdown, so it is unreadable while growing
            ext = audio_format.stream_ext
            self.stream_file = str(Path(stream_folder) / f"{channel_id}.{ext}")

            # av.open only creates the file's parent lazily on the first
            # packet; if the recorder dies (or is killed) before that,
            # the loop's missing-file check would wait the full grace
            # period and report a spurious missing-file warning
            Path(stream_folder).mkdir(exist_ok=True, parents=True)
            if pathlib.Path(self.stream_file).exists():
                pathlib.Path(self.stream_file).unlink()

            log_message += f" ({path_uri(self.stream_file)})"

        # streams always use the filesystem backend, ignoring
        # SXM_STORAGE_BACKEND
        self.stream_backend = (
            get_filesystem_storage_backend(stream_folder)
            if stream_folder is not None
            else None
        )
        self._stream_reset_at = stream_reset_at

        self._log.info(log_message)

    def _get_playback_url(
        self,
        stream_protocol: str,
        ip: str,
        port: int,
        channel_id: str,
        proxy_port: int,
        socket_folder: str | None,
    ) -> str:
        if stream_protocol not in RELAY_PROTOCOLS:
            self._log.warning(
                f"Unknown stream protocol: {stream_protocol}, defaulting to udp"
            )
            stream_protocol = "udp"

        if stream_protocol == "udp":
            return f"udp://{ip}:{port}"
        if socket_folder is None:
            socket_folder = str(Path(tempfile.gettempdir()) / SOCKET_TEMP_DIR)

        # the proxy port keys the socket to this instance, so
        # coexisting players recording the same channel do not
        # fight over one socket file in the shared folder
        pathlib.Path(socket_folder).mkdir(parents=True, exist_ok=True)
        socket_file = str(Path(socket_folder) / f"{channel_id}.{proxy_port}.sock")
        if pathlib.Path(socket_file).exists():
            pathlib.Path(socket_file).unlink()

        return f"unix:/{socket_file}"

    @override
    def loop(self) -> None:
        if not self._stream_started:
            # the stream starts lazily: a recorder spawned before the client
            # finished connecting waits here instead of erroring out
            if not self._state.sxm_running:
                return

            self._stream_started = True
            self._start = time.monotonic()
            self._start_recorder()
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
        if self._recorder is None or not self._recorder.is_alive():
            # drain errors before shutting down: the exit reason is the
            # one thing that explains why the recorder died
            lines = self._recorder.read_errors() if self._recorder is not None else []
            if lines:
                self._log.warning(
                    "av exited with stderr:\n" + "".join(lines).rstrip("\n")
                )
            self._log.info(f"av recorder exited, stopping {self.name}")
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
            # the buffer reset swapped the recorder underneath us; errors
            # from the old one were drained at its stop, so this pass is done
            return

        lines = self._recorder.read_errors()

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
        trimmed while the recorder appends to it), so the scheduled time defaults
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
        # probing on every loop pass would hammer av
        self._reset_last_check = today

        duration = probe_duration(self.stream_file)
        if duration is None or duration <= STREAM_RESET_MIN_DURATION:
            return False

        self._log.info(
            f"stream file is {duration / 3600:.1f} hours long, resetting it "
            f"at the scheduled {reset_hour:02d}:{reset_minute:02d} local time"
        )
        self._stop_recorder()
        if pathlib.Path(self.stream_file).exists():
            pathlib.Path(self.stream_file).unlink()
        # the missing-file grace must start over with the new recorder
        self._start = time.monotonic()
        self._start_recorder()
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

    def _start_recorder(self) -> None:
        outputs = [self.playback_url]
        mp3_output = None
        if self.stream_file is not None:
            if self.stream_file.endswith(".mp3"):
                mp3_output = self.stream_file
            else:
                outputs.append(self.stream_file)
        self._recorder = AvRecorder(
            self.stream_url,
            outputs,
            input_format="hls",
            mp3_output=mp3_output,
        )
        self._recorder.start()

    def _stop_recorder(self) -> None:
        if self._recorder is not None:
            self._recorder.stop()
            self._recorder = None

    @override
    def cleanup(self) -> None:
        self._stop_recorder()

        # scoped recorders stay silent: the supervisor synthesizes the
        # per-channel teardown (and restart) once it reaps the worker, so a
        # push here would race the replacement worker and kill it instead.
        # The shared recorder announces its own kill so the legacy trio
        # comes down even on a clean local exit
        if self.name == HLSWorker.NAME:
            self.push_event(EventMessage(self.name, EventTypes.KILL_HLS_STREAM, None))
