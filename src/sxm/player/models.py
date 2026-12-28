"""Define the player state and database models."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr  # pylint: disable=no-name-in-module
from sqlalchemy import Column, DateTime, String
from sqlalchemy.orm import declarative_base

from sxm.models import XMChannel, XMLiveChannel

if TYPE_CHECKING:
    import logging

    from sqlalchemy.orm.session import Session

# a live_data tuple carries a server-offset slot only when it is longer
# than 3 (index 3); 3-tuples from older callers have no offset
_LIVE_DATA_SLOTS = 3
# a connection failure older than this resets the failure count
_FAILURE_RESET_SECONDS = 300

# successive failed connects pace their retries through this
# schedule (seconds); after the last rung every retry waits 10 minutes
COOLDOWN_SCHEDULE = (
    1,
    2,
    2,
    5,
    10,
    10,
    30,
    30,
    60,
    60,
    120,
    120,
    300,
    300,
    600,
)

# XTRA live payloads only carry the clips appended since the previous
# notification, while consumers like the processor poll far slower than
# XTRA clips turn over; accumulated items rebuild the full timeline and
# this cap keeps the merge bounded
XTRA_ITEMS_CAP = 200

Base = declarative_base()


class DBSong(Base):
    """Store a song row in the database."""

    __tablename__ = "songs"

    guid = Column(String, primary_key=True)
    title = Column(String, index=True)
    artist = Column(String, index=True)
    album = Column(String, nullable=True)
    air_time = Column(DateTime)
    channel = Column(String)
    file_path = Column(String)
    image_url = Column(String, nullable=True)


class Song(BaseModel):
    """Model a song."""

    guid: str
    title: str
    artist: str
    album: str | None = None
    air_time: datetime
    channel: str
    file_path: str
    image_url: str | None = None

    model_config = ConfigDict(from_attributes=True)

    @property
    def air_time_smart(self) -> datetime:
        """Get the air time as a UTC-aware datetime."""
        return self.air_time.replace(tzinfo=UTC)

    @staticmethod
    def get_pretty_name(
        title: str | None, artist: str | None, *, bold: bool = False
    ) -> str:
        """Return a formatted name of song."""
        if title is None:
            title = ""

        if artist is None:
            artist = ""

        mod = ""
        if bold:
            mod = "**"

        return f'{mod}"{title}"{mod} by {mod}{artist}{mod}'

    @property
    def pretty_name(self) -> str:
        """Returns a formatted name of song."""
        return Song.get_pretty_name(self.title, self.artist)

    @property
    def bold_name(self) -> str:
        """Returns a formatted name of song."""
        return Song.get_pretty_name(self.title, self.artist, bold=True)


class DBEpisode(Base):
    """Store an episode row in the database."""

    __tablename__ = "episodes"

    guid = Column(String, primary_key=True)
    title = Column(String, index=True)
    show = Column(String, nullable=True, index=True)
    air_time = Column(DateTime)
    channel = Column(String)
    file_path = Column(String)
    image_url = Column(String, nullable=True)


class Episode(BaseModel):
    """Model an episode."""

    guid: str
    title: str
    show: str
    air_time: datetime
    channel: str
    file_path: str
    image_url: str | None = None

    model_config = ConfigDict(from_attributes=True)

    @staticmethod
    def get_pretty_name(
        title: str | None,
        show: str | None,
        air_time: datetime | None,
        *,
        bold: bool = False,
    ) -> str:
        """Return a formatted name of show."""
        if title is None:
            title = ""

        if show is None:
            show = ""

        mod = ""
        if bold:
            mod = "**"

        if air_time is None:
            return f'{mod}"{title}"{mod} ({show})'
        return f'{mod}"{title}"{mod} ({show}) from {air_time}'

    @property
    def pretty_name(self) -> str:
        """Returns a formatted name of show."""
        return Episode.get_pretty_name(self.title, self.show, self.air_time)

    @property
    def bold_name(self) -> str:
        """Returns a formatted name of show."""
        return Episode.get_pretty_name(self.title, self.show, self.air_time, bold=True)


def _merge_xtra_live(
    current: dict[str, Any] | None, incoming: dict[str, Any]
) -> dict[str, Any]:
    """
    Merge an incoming live payload over the previous one.

    Linear payloads carry the full live window and simply replace it.
    XTRA payloads carry only their newest clips, so their items merge
    into the accumulated timeline (deduplicated by clip id) instead of
    replacing it; a payload for a different channel starts a fresh
    timeline.
    """
    if (
        current is None
        or current.get("id") != incoming.get("id")
        or current.get("type") != incoming.get("type")
        or incoming.get("type") != "channel-xtra"
        or not isinstance(incoming.get("items"), list)
    ):
        return incoming

    items = [item for item in current.get("items") or [] if isinstance(item, dict)]
    known = {item.get("id") for item in items}
    for item in incoming["items"]:
        # clips without an id cannot be deduplicated and are dropped;
        # a clip already in the timeline keeps its first copy
        if isinstance(item, dict) and item.get("id") and item.get("id") not in known:
            items.append(item)
            known.add(item["id"])

    merged = dict(incoming)
    merged["items"] = items[-XTRA_ITEMS_CAP:]
    return merged


class PlayerState(BaseModel):
    """Hold the player's runtime state."""

    stream_url: str | None = None
    stream_channel: str | None = None
    processed_folder: str | None = None
    db_reset: bool = False
    sxm_running: bool = False
    player_names: list[str] = Field(default_factory=list)
    # channels the active player wants archived; the main loop spawns one
    # per-channel HLS recorder per entry once the SXM catalog resolves them
    archive_channels: list[str] = Field(default_factory=list)

    _db: Session | None = PrivateAttr(None)
    _raw_channels: list[dict[str, Any]] | None = PrivateAttr(None)
    _raw_live: dict[str, Any] | None = PrivateAttr(None)
    _channels: list[XMChannel] | None = PrivateAttr(None)
    _live: XMLiveChannel | None = PrivateAttr(None)
    _failures: int = PrivateAttr(0)
    _cooldown: float = PrivateAttr(0)
    _cooldown_announced: bool = PrivateAttr(False)  # noqa: FBT003
    _last_failure: float = PrivateAttr(0)
    _start_time: datetime | None = PrivateAttr(None)
    _time_offset: timedelta | None = PrivateAttr(None)
    _server_offset: timedelta | None = PrivateAttr(None)

    _channels_lookup_cache: dict[str, XMChannel] = PrivateAttr({})
    # monotonic time each channel's recorder started, keyed by channel id;
    # monotonic() reads the same system clock in every worker process
    _stream_spawns: dict[str, float] = PrivateAttr({})
    # per channel: (radio epoch of the stream file's position 0,
    # monotonic spawn of the recorder that wrote it), keyed by channel id
    _stream_anchors: dict[str, tuple[float, float]] = PrivateAttr({})

    @property
    def stream_data(self) -> tuple[str | None, str | None]:
        """Get the current stream channel and URL."""
        return (self.stream_channel, self.stream_url)

    def update_stream_data(self, value: tuple[str | None, str | None]) -> None:
        """Set the current stream channel and URL."""
        self.stream_channel = value[0]
        self.stream_url = value[1]

    @property
    def channels(self) -> list[XMChannel]:
        """Returns list of `XMChannel`."""
        if self._channels is not None:
            return self._channels
        if self._raw_channels is None:
            return []

        self._channels = [
            XMChannel.from_dict(channel) for channel in self._raw_channels
        ]
        return self._channels

    def update_channels(self, value: list[dict[str, Any]] | None) -> None:
        """Set channel key in internal `_raw_channels`."""
        self._channels = None
        self._channels_lookup_cache = {}
        self._raw_channels = value

        if self._raw_channels is None:
            self.stream_url = None
            self.stream_channel = None

    def get_raw_channels(self) -> list[dict[str, Any]] | None:
        """Get the raw channel payloads."""
        return self._raw_channels

    @property
    def db(self) -> Session | None:
        """Get the database session, if one is open."""
        if self._db is not None:
            return self._db
        if self.processed_folder is not None:
            from sxm.player.utils import init_db  # noqa: PLC0415

            # the parent runs reset and missing-file cleanup once per run
            # before any worker spawns; a worker running them per-process
            # would clobber songs.db out from under another connection
            self._db = init_db(
                self.processed_folder, cleanup=False, reset=self.db_reset
            )
        return self._db

    @property
    def live(self) -> XMLiveChannel | None:
        """Returns current `XMLiveChannel`."""
        return self._live

    def update_offset(self, value: timedelta | None) -> None:
        """
        Store the latest metronome server-clock offset.

        (radio time minus wall-clock time).
        """
        self._server_offset = value

    def _radio_now(self) -> datetime:
        """
        Wall-clock reading shifted into the radio's time base via the.

        latest metronome offset.

        The correction must be applied at every wall-clock read
        (`update_live`'s anchor and `radio_time` alike) or at none of
        them: correcting only one shifts `radio_time` by the full
        offset instead of canceling.
        """
        now = datetime.now(UTC)

        if self._server_offset is not None:
            now += self._server_offset
        return now

    def update_live(self, value: dict[str, Any] | None) -> None:
        """Set live key in internal `_raw_live`."""
        now = self._radio_now()
        self._live = None

        if value is not None:
            value = _merge_xtra_live(self._raw_live, value)
        self._raw_live = value

        if self._raw_live is not None:
            self._live = XMLiveChannel.from_dict(self._raw_live)

            # edge live updates carry no wall-clock render time, so the
            # radio clock anchors on the first update's shifted wall
            # clock and the metronome offset alone keeps it honest
            if self._start_time is None:
                self._start_time = now
        else:
            self._time_offset = None
            self._start_time = None

    def get_raw_live(
        self,
    ) -> tuple[
        datetime | None, timedelta | None, dict[str, Any] | None, timedelta | None
    ]:
        """Get the raw live data."""
        return (
            self._start_time,
            self._time_offset,
            self._raw_live,
            self._server_offset,
        )

    def set_raw_live(
        self,
        live_data: tuple[
            datetime | None,
            timedelta | None,
            dict[str, Any] | None,
            timedelta | None,
        ],
    ) -> None:
        """Set the raw live data."""
        self._start_time = live_data[0]
        self._time_offset = live_data[1]

        # callers predating the server-offset slot ship 3-tuples
        # (sxm-discord's default worker args); a missing fourth slot
        # means no offset is known, not a crash
        self._server_offset = (
            live_data[3]
            if len(live_data) > _LIVE_DATA_SLOTS  # type: ignore[ty:redundant-condition-strict]  # legacy 3-tuples
            else None
        )

        self._live = None
        if live_data[2] is None:
            self._raw_live = None
        else:
            self._raw_live = _merge_xtra_live(self._raw_live, live_data[2])
            self._live = XMLiveChannel.from_dict(self._raw_live)

    @property
    def radio_time(self) -> datetime | None:
        """Returns current time for the radio."""
        if self.live is None:
            return None

        now = self._radio_now()
        if self._time_offset is not None:
            return now - self._time_offset
        return now

    @property
    def start_time(self) -> datetime | None:
        """Returns the start time for the current SiriusXM channel."""
        if self.live is None:
            return None
        return self._start_time

    @property
    def is_connected(self) -> bool:
        """Check if the player is connected."""
        is_connected = self._raw_channels is not None
        if (
            is_connected
            and time.monotonic() - self._last_failure > _FAILURE_RESET_SECONDS
        ):
            self._failures = 0
        return is_connected

    @property
    def can_connect(self) -> bool:
        """Check if a connection attempt is allowed yet."""
        return time.monotonic() > self._cooldown

    def mark_attempt(self, logger: logging.Logger) -> bool:
        """Mark a connection attempt."""
        if self.can_connect:
            self.mark_failure()
            self.increase_cooldown()
            logger.info("Attempting to connect SXM Client")
            return True

        if not self._cooldown_announced:
            # the event loop spins far faster than the retry window, so
            # skipped attempts say so once instead of on every pass
            remaining = self._cooldown - time.monotonic()
            logger.info(
                "SXM Client connection on cooldown, retrying in %.0f seconds",
                remaining,
            )
            self._cooldown_announced = True
        return False

    def increase_cooldown(self) -> float:
        # each failure lands on the next rung; the ladder clamps at the
        # 600s tail, and a cooldown with no recorded failure (the SXM
        # reset handler) starts back at the 1s rung
        """Increase the connection cooldown."""
        rung = min(max(self._failures, 1), len(COOLDOWN_SCHEDULE))
        extra_seconds = COOLDOWN_SCHEDULE[rung - 1]

        self._cooldown = time.monotonic() + extra_seconds
        # a fresh retry window gets its own cooldown announcement
        self._cooldown_announced = False

        return extra_seconds

    def mark_failure(self) -> float:
        """Mark a connection failure and increase the cooldown."""
        self._failures += 1
        self._last_failure = time.monotonic()
        return self._cooldown

    def set_stream_spawn(self, channel: str, mono: float) -> None:
        """Record when a channel's recorder (re)started."""
        self._stream_spawns[channel] = mono
        # a restart recreates the stream file, so the old anchor is void
        self._stream_anchors.pop(channel, None)

    def get_stream_spawn(self, channel: str) -> float | None:
        """Monotonic spawn time of a channel's recorder, if it is known."""
        return self._stream_spawns.get(channel)

    def set_stream_anchor(self, msg: tuple[str, float, float]) -> None:
        """Store a stream anchor: (channel, radio epoch at position 0, spawn)."""
        self._stream_anchors[msg[0]] = (msg[1], msg[2])

    def get_stream_anchor(self, channel: str) -> tuple[float, float] | None:
        """Get a stream's (radio epoch at position 0, spawn), if it is known."""
        return self._stream_anchors.get(channel)

    def clear_stream_timing(self, channel: str) -> None:
        """Drop a channel's spawn and anchor; its recorder is gone."""
        self._stream_spawns.pop(channel, None)
        self._stream_anchors.pop(channel, None)

    def get_channel(self, name: str) -> XMChannel | None:
        """
        Return channel from list of `channels` with given name.

        Matches against each channel's normalized names so dash-names and
        `siriusxm`-stripped spellings resolve too (`turbo` finds
        `siriusxm-turbo`, `octane-deep-cuts` finds `Octane Deep Cuts`).
        """
        lowered = name.lower()

        if lowered not in self._channels_lookup_cache:
            for channel in self.channels:
                if lowered in channel.normalized_names:
                    self._channels_lookup_cache[lowered] = channel
                    break
        return self._channels_lookup_cache.get(lowered)
