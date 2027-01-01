"""
Provide the Discord bot state.

Holds the bot's view of the SXM runtime: the live metadata it renders
embeds and presence from, and the channel catalog it looks channels up in.
The worker keeps this in sync from the SXM/HLS event queues.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sxm.player.models import PlayerState

if TYPE_CHECKING:
    from datetime import datetime, timedelta

    from sqlalchemy.orm.session import Session

    from sxm.models import XMChannel, XMLiveChannel

__all__ = ["DiscordState"]


class DiscordState:
    """Hold the Discord bot's view of the SXM runtime."""

    _state: PlayerState

    def __init__(self) -> None:
        self._state = PlayerState()

    @property
    def sxm_running(self) -> bool:
        """Whether the SXM client is running."""
        return self._state.sxm_running

    @sxm_running.setter
    def sxm_running(self, value: bool) -> None:
        self._state.sxm_running = value

    @property
    def live(self) -> XMLiveChannel | None:
        """The current live metadata, if any."""
        return self._state.live

    @property
    def radio_time(self) -> datetime | None:
        """The radio's current time, if live metadata is known."""
        return self._state.radio_time

    @property
    def start_time(self) -> datetime | None:
        """When the current channel's stream began, if known."""
        return self._state.start_time

    @property
    def channels(self) -> list[XMChannel]:
        """The channel catalog."""
        return self._state.channels

    def update_channels(self, value: list[dict[str, Any]] | None) -> None:
        """Set the raw channel catalog."""
        self._state.update_channels(value)

    def get_channel(self, name: str) -> XMChannel | None:
        """Return the channel with the given (normalized) name."""
        return self._state.get_channel(name)

    @property
    def stream_data(self) -> tuple[str | None, str | None]:
        """The current stream channel and URL."""
        return self._state.stream_data

    @property
    def stream_channel(self) -> str | None:
        """The current stream channel, if any."""
        return self._state.stream_channel

    def update_stream_data(self, value: tuple[str | None, str | None]) -> None:
        """Set the current stream channel and URL."""
        self._state.update_stream_data(value)

    def set_raw_live(
        self,
        live_data: tuple[
            datetime | None, timedelta | None, dict[str, Any] | None, timedelta | None
        ],
    ) -> None:
        """Set the raw live metadata tuple."""
        self._state.set_raw_live(live_data)

    def get_raw_live(
        self,
    ) -> tuple[
        datetime | None, timedelta | None, dict[str, Any] | None, timedelta | None
    ]:
        """Get the raw live metadata tuple."""
        return self._state.get_raw_live()

    @property
    def db(self) -> Session | None:
        """The archive database session, if one is open."""
        return self._state.db

    @property
    def processed_folder(self) -> str | None:
        """The processed-archive folder, if one is configured."""
        return self._state.processed_folder

    @processed_folder.setter
    def processed_folder(self, value: str | None) -> None:
        self._state.processed_folder = value
