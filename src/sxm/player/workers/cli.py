"""Provide the CLI player worker."""

from __future__ import annotations

import time
from typing import Any, override

from sxm.player.av import AvRecorder
from sxm.player.event_queue import EventMessage, EventTypes
from sxm.player.utils import path_uri

from .base import ComboLoopedWorker


class CLIPlayerWorker(ComboLoopedWorker):
    """Play audio through the CLI player."""

    channel_id: str | None
    stream_protocol: str
    direct_url: str | None

    _recorder: AvRecorder | None = None
    _event_cooldown: float = 0

    def __init__(
        self,
        filename: str,
        *args: Any,
        channel_id: str | None = None,
        stream_url: str | None = None,
        stream_protocol: str = "udp",
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)

        # shared-HLS mode falls back to the stream data the parent state
        # shipped (the debug player spawns this way); a direct `stream_url`
        # reads the SXM proxy's HLS playlist and never needs the shared
        # single-channel HLS worker
        if channel_id is None:
            channel_id = self._state.stream_channel
        if channel_id is None:
            msg = "No channel_id or stream_url provided"
            raise RuntimeError(msg)

        self.channel_id = channel_id
        self.direct_url = stream_url
        self.stream_protocol = stream_protocol
        self.filename = filename

        mode = "direct" if stream_url is not None else "shared HLS"
        self._log.info(
            f"playing channel {self.channel_id} into {path_uri(self.filename)} ({mode})"
        )

    @property
    def _playback_url(self) -> str | None:
        if self.direct_url is not None:
            return self.direct_url
        return self._state.stream_url

    @override
    def loop(self) -> None:
        if self._state.sxm_running and self._playback_url is not None:
            self._valid_stream_loop()
        else:
            self._invalid_stream_loop()

    def _valid_stream_loop(self) -> None:
        if self._recorder is None:
            url = self._playback_url
            if url is not None:
                self._log.info(f"Starting new HLS player: {url}")
                time.sleep(3)
                # the output filename decides the codec: a .mp3 recording
                # transcodes, everything else stream-copies
                if self.filename.endswith(".mp3"):
                    self._recorder = AvRecorder(
                        url,
                        [],
                        input_format="hls" if url.endswith(".m3u8") else "mpegts",
                        mp3_output=self.filename,
                    )
                else:
                    self._recorder = AvRecorder(
                        url,
                        [self.filename],
                        input_format="hls" if url.endswith(".m3u8") else "mpegts",
                    )
                self._recorder.start()
        elif not self._recorder.is_alive():
            self._log.info("av recorder is not active, removing av recorder")
            self.cleanup()
        else:
            # read errors must be ran to prevent deadlock
            self._recorder.read_errors()

    def _invalid_stream_loop(self) -> None:
        if self._recorder is None:
            # direct mode records straight from the SXM proxy and never
            # builds the shared single-channel HLS stream
            if (
                self.direct_url is None
                and self._state.sxm_running
                and self._playback_url is None
            ):
                now = time.monotonic()
                if now > self._event_cooldown:
                    self._event_cooldown = now + 10
                    self._log.info(f"Starting new HLS stream: {self.channel_id}")
                    self.push_event(
                        EventMessage(
                            self.name,
                            EventTypes.TRIGGER_HLS_STREAM,
                            (self.channel_id, self.stream_protocol),
                        )
                    )
        else:
            self._log.info("stream is dead, killing av recorder")
            self.cleanup()

    @override
    def cleanup(self) -> None:
        if self._recorder is not None:
            self._recorder.stop()
            self._recorder = None
        self._state.update_stream_data((None, None))

    @override
    def _handle_event(self, event: EventMessage) -> None:
        if event.msg_type == EventTypes.SXM_STATUS:
            self._state.sxm_running = event.msg
        elif event.msg_type == EventTypes.HLS_STREAM_STARTED:
            self._state.update_stream_data(event.msg)
        elif event.msg_type == EventTypes.UPDATE_METADATA:
            self._state.set_raw_live(event.msg)
        elif event.msg_type == EventTypes.UPDATE_CHANNELS:
            self._state.update_channels(event.msg)
        elif event.msg_type == EventTypes.KILL_HLS_STREAM:
            if self.direct_url is None:
                self._log.info("stream is stopping, killing av recorder")
                self.cleanup()
            else:
                # a direct recorder reads its own proxy playlist, so the
                # shared stream stopping does not touch it
                self._log.debug("shared HLS stream stopped; direct recorder unaffected")
        else:
            self._log.warning(
                f"Unknown event received: {event.msg_src}, {event.msg_type}"
            )
