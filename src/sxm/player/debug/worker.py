"""Provide the debug worker implementation."""

from __future__ import annotations

import pathlib
from bdb import BdbQuit
from typing import TYPE_CHECKING, Any

from typing_extensions import override  # noqa: UP035  # typing.override is 3.12+, floor is 3.11

from sxm.player.event_queue import EventMessage, EventTypes
from sxm.player.workers.base import InterruptableWorker

if TYPE_CHECKING:
    from datetime import timedelta

__all__ = ["DebugWorker"]


class DebugWorker(InterruptableWorker):
    """DebugWorker to be used for development."""

    _num: int = 0

    @override
    def run(self) -> None:
        try:
            self.debug()
        except BdbQuit:
            self._log.error("No debugger to break for")

    def debug(self) -> None:
        """Enter the debugger at the current point."""
        self.nothing_to_see_here()

    def nothing_to_see_here(self) -> None:
        """Drop into a breakpoint."""
        breakpoint()

    def play_channel(self, channel_id: str, protocol: str = "udp") -> None:
        """Play a channel in the debug worker."""
        self._num += 1

        player_name = f"debug_player_{channel_id}{self._num}"
        filename = pathlib.Path(f"{player_name}.m4a").resolve()
        self.push_event(
            EventMessage(
                self.name,
                EventTypes.DEBUG_START_PLAYER,
                (player_name, channel_id, filename, protocol),
            )
        )

    def stop_player(self, player_name: str, *, kill_hls: bool = True) -> None:
        """Stop the named player."""
        self.push_event(
            EventMessage(self.name, EventTypes.DEBUG_STOP_PLAYER, player_name)
        )

        if kill_hls:
            self.kill_hls()

    def trigger_hls(self, channel_id: str, protocol: str = "udp") -> None:
        """Trigger an HLS stream for a channel."""
        self.push_event(
            EventMessage(
                self.name, EventTypes.TRIGGER_HLS_STREAM, (channel_id, protocol)
            )
        )

    def kill_hls(self) -> None:
        """Kill the current HLS stream."""
        self.push_event(EventMessage(self.name, EventTypes.KILL_HLS_STREAM, None))

    def update_channels(self, channels: list[dict[str, Any]]) -> None:
        """Update the channel list."""
        self.push_event(EventMessage(self.name, EventTypes.UPDATE_CHANNELS, channels))

    def update_metadata(self, live_data: object) -> None:
        """Update the live metadata."""
        self.push_event(EventMessage(self.name, EventTypes.UPDATE_METADATA, live_data))

    def update_offset(self, offset: timedelta) -> None:
        """Update the stream offset."""
        self.push_event(EventMessage(self.name, EventTypes.UPDATE_OFFSET, offset))

    def hls_started(self, stream_data: tuple[Any, ...]) -> None:
        """Report that an HLS stream has started."""
        self.push_event(
            EventMessage(self.name, EventTypes.HLS_STREAM_STARTED, stream_data)
        )

    def stderr_lines(self, lines: list[str]) -> None:
        """Report HLS stderr lines."""
        self.push_event(EventMessage(self.name, EventTypes.HLS_STDERROR_LINES, lines))
