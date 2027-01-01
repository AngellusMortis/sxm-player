"""
Provide the Discord audio player.

Owns the voice connection and the play queue. Phase 5 of the discord-merge
plan replaces the ffmpeg subprocess source with a PyAV `AudioSource`; the
queue, recent/upcoming tracking, repeat and stop logic are unchanged.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from enum import Enum, auto
from typing import TYPE_CHECKING

from sxm.player.discord.models import QueuedItem
from sxm.player.event_queue import EventMessage, EventTypes, Queue

if TYPE_CHECKING:
    from discord import VoiceChannel, VoiceClient, VoiceProtocol

    from sxm.models import XMChannel
    from sxm.player.models import Episode, Song

__all__ = ["AudioPlayer", "PlayType"]

logger = logging.getLogger("sxm.player.discord.audio")


class PlayType(Enum):
    """Enumerate the audio player's play types."""

    FILE = auto()
    LIVE = auto()
    RANDOM = auto()


class AudioPlayer:
    """Manage and run the Discord audio player."""

    recent: list[Song | Episode]
    upcoming: list[Song | Episode]
    repeat: bool = False

    _event_queue: Queue
    _log: logging.Logger
    _loop: asyncio.AbstractEventLoop
    _player_event: asyncio.Event
    _player_queue: asyncio.Queue  # type: ignore[ty:missing-type-argument]  # asyncio.Queue is not subscriptable before 3.12
    _shutdown_event: asyncio.Event

    _current: QueuedItem | None = None
    _voice: VoiceClient | None = None

    def __init__(self, event_queue: Queue, loop: asyncio.AbstractEventLoop) -> None:
        self.play_type = None
        self._event_queue = event_queue
        self._log = logger
        self._loop = loop
        self._player_event = asyncio.Event()
        self._player_queue = asyncio.Queue()
        self._shutdown_event = asyncio.Event()

        self.recent = []
        self.upcoming = []

        self._loop.create_task(self._audio_player())

    @property
    def is_playing(self) -> bool:
        """Return whether the `AudioPlayer` is playing audio."""
        if self._voice is None or self._current is None:
            return False

        return self._voice.is_playing()

    @property
    def voice(self) -> VoiceClient | None:
        """Get the voice client for the audio player."""
        return self._voice

    async def set_voice(self, channel: VoiceChannel) -> None:
        """Set the voice channel for the audio player."""
        if self._voice is None:
            self._voice = await channel.connect()
        else:
            await self._voice.move_to(channel)

    @property
    def current(self) -> QueuedItem | None:
        """Get the current queued item, if any."""
        return self._current

    async def stop(
        self,
        *,
        disconnect: bool = True,
        kill_hls: bool = True,
    ) -> None:
        """Stop the `AudioPlayer`."""
        self._log.debug(f"player stop: {disconnect}")

        while not self._player_queue.empty():
            self._player_queue.get_nowait()

        if self._current is not None:
            if self._current.source is not None:
                with contextlib.suppress(ProcessLookupError):
                    self._current.source.cleanup()
            self._current = None

        self.recent = []
        self.upcoming = []

        if self._voice is not None:
            if self._voice.is_playing():
                self._voice.stop()

            if disconnect:
                # reset voice
                await self._voice.disconnect()
                self._voice = None

                # clean up any existing HLS stream
                if self.play_type == PlayType.LIVE and kill_hls:
                    self._event_queue.safe_put(
                        EventMessage("discord", EventTypes.KILL_HLS_STREAM, None)
                    )

        self.play_type = None

    async def skip(self) -> bool:
        """Skip the current queued item."""
        self._log.debug("skipping song")
        if self._voice is not None:
            if self._player_queue.qsize() < 1:
                await self.stop()
            else:
                self._voice.stop()
            return True
        return False

    async def cleanup(self) -> None:
        """Clean up the audio player."""
        self._song_end()
        self._shutdown_event.set()

        if self._current is not None and self._current.source is not None:
            self._current.source.cleanup()

    async def add_live_stream(
        self, channel: XMChannel, stream_url: str | None = None
    ) -> bool:
        """Add an HLS live stream to the playing queue."""
        if self.play_type is None:
            self.play_type = PlayType.LIVE
            self._log.debug(f"adding live stream: {channel} ({stream_url})")
            await self._add(stream_data=(channel, stream_url))
            return True

        self._log.warning(
            f"Could not add HLS stream, something is already playing: {self.play_type}"
        )
        return False

    async def add_file(self, file_info: Song | Episode) -> bool:
        """Add a file to the playing queue."""
        if self.play_type == PlayType.LIVE:
            self._log.warning(
                "Could not add file stream, HLS stream is already playing"
            )
            return False
        if self.play_type is None:
            self.play_type = PlayType.FILE

        self._log.debug(f"adding file: {file_info}")
        await self._add(file_info=file_info)
        return True

    async def _add(
        self,
        file_info: Song | Episode | None = None,
        stream_data: tuple[XMChannel, str | None] | None = None,
    ) -> None:
        """Add an item to the playing queue."""
        if self._voice is None:
            self._discard("Voice client is not set")
            return

        item: QueuedItem | None = None
        if stream_data is None:
            item = QueuedItem(audio_file=file_info)
            if file_info is not None:
                self.upcoming.append(file_info)
        elif stream_data[1] is None:
            self._log.debug(f"triggering HLS stream for channel {stream_data[0].id}")
            success = self._event_queue.safe_put(
                EventMessage(
                    "discord",
                    EventTypes.TRIGGER_HLS_STREAM,
                    (stream_data[0].id, "udp"),
                )
            )

            if not success:
                self._log.warning("Could not trigger HLS stream")
        else:
            item = QueuedItem(stream_data=(stream_data[0], stream_data[1]))

        if item is not None:
            self._log.debug(f"adding queued item: {item}")
            await self._player_queue.put(item)

    async def _audio_player(self) -> None:
        """Bot task to manage and run the audio player."""
        while not self._shutdown_event.is_set():
            self._player_event.clear()
            self._current = await self._player_queue.get()
            self._log.debug(f"audio player, new item: {self._current}")

            # validate event before starting to block
            if self._shutdown_event.is_set():
                return

            if self._voice is None:
                self._discard("No voice channel")
                continue

            if self.play_type is None or self._current is None:
                self._discard("nothing playing")
                continue
            if self.play_type == PlayType.LIVE:
                if self._current.audio_file is not None:
                    self._discard("not HLS")
                    continue
                if self._current.stream_data is None:
                    self._discard("missing HLS")
                    continue

                log_item = self._current.stream_data[0].id
            else:
                if self._current.stream_data is not None:
                    self._discard("not file")
                    continue
                if self._current.audio_file is None:
                    self._discard("missing file")
                    continue

                if len(self.upcoming) > 0:
                    self.upcoming.pop(0)

                self.recent.insert(0, self._current.audio_file)
                self.recent = self.recent[:10]

                log_item = self._current.audio_file.file_path

            self._log.info(f"playing {log_item}")
            # Phase 5 replaces this with a PyAV AudioSource
            self._voice.play(self._make_source(), after=self._song_end)  # type: ignore[ty:invalid-argument-type]  # _make_source raises NotImplementedError until Phase 5 supplies a real AudioSource

            await self._player_event.wait()

            if self.repeat and self.play_type == PlayType.FILE:
                try:
                    await self._add(file_info=self._current.audio_file)
                except Exception:  # noqa: BLE001
                    self._log.error("Exception while re-add song to queue for repeat:")
                    self._log.exception("repeat re-add failed")

            self._current = None

    def _make_source(self) -> VoiceProtocol:
        """Build the discord.py audio source for the current item."""
        msg = "audio source not implemented until Phase 5"
        raise NotImplementedError(msg)

    def _discard(self, message: str) -> None:
        """Discard the current item."""
        self._log.debug(f"discarding item, {message}")
        self.play_type = None
        self._current = None

    def _song_end(self, _error: Exception | None = None) -> None:
        """Handle the song-end callback from `discord.VoiceClient`."""
        self._log.debug("song end")
        if not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._player_event.set)
