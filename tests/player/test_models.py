import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest
from sqlalchemy.orm.session import Session

from sxm.player import DBEpisode, DBSong, Episode, Song
from sxm.player.models import (
    COOLDOWN_SCHEDULE,
    XTRA_ITEMS_CAP,
    PlayerState,
)

# the `Octane Top Hits` XTRA channel from the sample catalog
XTRA_CHANNEL_GUID = "54bb62a4-c098-0866-12db-bb2f4e149a3d"


def _xtra_item(guid: str, index: int) -> dict:
    """A whole-track clip item shaped like sxm-client's XTRA payloads.

    Each clip starts 180s after the last, so timestamps stay strictly
    ordered and the parsed markers keep their merge order.
    """

    when = datetime(2021, 7, 15, 1, tzinfo=timezone.utc) + timedelta(
        seconds=180 * index
    )
    return {
        "id": guid,
        "timestamp": f"{when:%Y-%m-%dT%H:%M:%S}.{when.microsecond // 1000:03d}Z",
        "duration": 180000,
        "cutFlags": ["SONG"],
        "name": f"Song {guid}",
        "artistName": "Artist",
    }


def _xtra_payload(channel_guid: str, items: List[dict]) -> dict:
    """A live payload carrying only the clips in `items`."""

    return {
        "id": channel_guid,
        "type": "channel-xtra",
        "episodes": [],
        "items": list(items),
    }


class FakeClock:
    # PlayerState drives its cooldown/backoff ladder off time.monotonic();
    # a fake module lets the tests pin the clock instead of sleeping
    def __init__(self) -> None:
        self.now = 100.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture(name="clock")
def clock_fixture(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()

    import sxm.player.models

    monkeypatch.setattr(sxm.player.models, "time", fake)
    return fake


@pytest.fixture(name="state")
def state_fixture(xm_channels_response: List[dict]) -> PlayerState:
    player_state = PlayerState()
    player_state.update_channels(xm_channels_response)
    return player_state


def test_initial_state() -> None:
    """Test PlayerState in its initial state."""

    player_state = PlayerState()

    assert player_state.channels == []
    assert player_state.stream_data == (None, None)
    assert player_state.live is None
    assert player_state.radio_time is None
    assert player_state.start_time is None
    assert not player_state.is_connected
    assert player_state.can_connect


def test_channels_from_update(xm_channels_response: List[dict]) -> None:
    """Test PlayerState.update_channels building the channel list."""

    player_state = PlayerState()

    player_state.update_channels(xm_channels_response)

    assert len(player_state.channels) == len(xm_channels_response)
    assert player_state.is_connected


def test_update_channels_clears_stream(xm_channels_response: List[dict]) -> None:
    """Test PlayerState.update_channels clearing the stream data."""

    player_state = PlayerState()
    player_state.update_channels(xm_channels_response)
    player_state.update_stream_data(("octane", "http://localhost/stream"))

    player_state.update_channels(None)

    assert player_state.channels == []
    assert player_state.stream_data == (None, None)
    assert not player_state.is_connected


def test_get_channel_lookups(state: PlayerState) -> None:
    """Test PlayerState.get_channel by id, name, channel number and guid."""

    # get_channel accepts the channel id, the name (case-insensitive),
    # the channel number, and the guid the edge API identifies payloads by
    channel = state.get_channel("octane")
    assert channel is not None
    assert channel.name == "Octane"
    channel = state.get_channel("OCTANE")
    assert channel is not None
    assert channel.name == "Octane"
    channel = state.get_channel("Octane")
    assert channel is not None
    assert channel.name == "Octane"
    channel = state.get_channel("37")
    assert channel is not None
    assert channel.name == "Octane"
    channel = state.get_channel("0fed9647-cc82-24d7-526d-98762e8a52cd")
    assert channel is not None
    assert channel.name == "Octane"
    assert state.get_channel("no-such-channel") is None


def test_get_channel_lookups_normalized_names(state: PlayerState) -> None:
    """Test PlayerState.get_channel resolving normalized channel names."""

    # CLI channel ids come from the user, not the catalog: dash-names of
    # spaced titles and `siriusxm`-stripped spellings must resolve to the
    # catalog channel instead of leaving workers scoped to an unknown key
    channel = state.get_channel("turbo")
    assert channel is not None
    assert channel.name == "SiriusXM Turbo"
    channel = state.get_channel("octane-top-hits")
    assert channel is not None
    assert channel.name == "Octane Top Hits"


def test_stream_data_roundtrip() -> None:
    """Test PlayerState.update_stream_data round-tripping the stream data."""

    player_state = PlayerState()

    player_state.update_stream_data(("octane", "http://localhost/stream"))

    assert player_state.stream_data == ("octane", "http://localhost/stream")
    assert player_state.stream_channel == "octane"
    assert player_state.stream_url == "http://localhost/stream"


def test_stream_spawn_and_anchor_storage() -> None:
    """Test PlayerState storing a stream's spawn time and anchor."""

    player_state = PlayerState()

    assert player_state.get_stream_spawn("octane") is None
    assert player_state.get_stream_anchor("octane") is None

    player_state.set_stream_spawn("octane", 100.0)
    assert player_state.get_stream_spawn("octane") == 100.0

    player_state.set_stream_anchor(("octane", 500.0, 100.0))
    assert player_state.get_stream_anchor("octane") == (500.0, 100.0)


def test_stream_respawn_voids_the_previous_anchor() -> None:
    """Test PlayerState.set_stream_spawn voiding the previous anchor."""

    # a respawn recreates the stream file, so the old file's radio-time
    # position 0 no longer holds and the anchor must not survive it
    player_state = PlayerState()
    player_state.set_stream_spawn("octane", 100.0)
    player_state.set_stream_anchor(("octane", 500.0, 100.0))

    player_state.set_stream_spawn("octane", 200.0)

    assert player_state.get_stream_spawn("octane") == 200.0
    assert player_state.get_stream_anchor("octane") is None


def test_clear_stream_timing_drops_spawn_and_anchor_per_channel() -> None:
    """Test PlayerState.clear_stream_timing dropping one channel's spawn and anchor."""

    player_state = PlayerState()
    player_state.set_stream_spawn("octane", 100.0)
    player_state.set_stream_anchor(("octane", 500.0, 100.0))
    player_state.set_stream_spawn("nitro", 150.0)

    player_state.clear_stream_timing("octane")

    assert player_state.get_stream_spawn("octane") is None
    assert player_state.get_stream_anchor("octane") is None
    assert player_state.get_stream_spawn("nitro") == 150.0


def test_update_live(state: PlayerState, xm_live_channel: Dict[str, Any]) -> None:
    """Test PlayerState.update_live with a live channel payload."""

    state.update_live(xm_live_channel)

    assert state.live is not None
    assert state.live.guid == "0fed9647-cc82-24d7-526d-98762e8a52cd"
    # edge live updates carry no wall-clock render time, so the radio
    # clock anchors on the first update's shifted wall clock
    now = datetime.now(timezone.utc)
    assert state.start_time is not None
    assert abs((state.start_time - now).total_seconds()) < 5
    assert state.radio_time is not None
    assert abs((state.radio_time - now).total_seconds()) < 5


def test_update_live_preserves_start_time(
    state: PlayerState, xm_live_channel: Dict[str, Any]
) -> None:
    """Test PlayerState.update_live keeping the start time once running."""

    # once running, a fresh metadata payload must not reset the start time
    sentinel = datetime(2021, 7, 15, tzinfo=timezone.utc)
    state.set_raw_live((sentinel, timedelta(0), xm_live_channel, None))

    state.update_live(xm_live_channel)

    assert state.start_time == sentinel


def test_raw_live_roundtrip(
    state: PlayerState, xm_live_channel: Dict[str, Any]
) -> None:
    """Test PlayerState.get_raw_live round-tripping through set_raw_live."""

    state.update_live(xm_live_channel)
    raw_live = state.get_raw_live()

    restored = PlayerState()
    restored.set_raw_live(raw_live)

    assert restored.get_raw_live() == raw_live

    restored_live = restored.live
    original_live = state.live
    assert restored_live is not None
    assert original_live is not None
    assert restored_live.guid == original_live.guid
    assert restored.start_time == state.start_time


def test_mark_attempt_backoff(clock: FakeClock) -> None:
    """Test PlayerState.mark_attempt gating retries behind the cooldown."""

    # first failure allows an immediate retry, the cooldown then gates
    # further attempts
    logger = logging.getLogger("sxm.player.test")
    player_state = PlayerState()

    assert player_state.mark_attempt(logger) is True
    assert player_state.mark_attempt(logger) is False

    clock.now += 60

    assert player_state.mark_attempt(logger) is True


def test_mark_attempt_announces_cooldown_once(
    clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    """Test PlayerState.mark_attempt announcing the cooldown once per window."""

    # attempts log the plain connect message; skipped attempts announce
    # the retry wait once per cooldown window instead of on every spin
    caplog.set_level(logging.INFO)
    logger = logging.getLogger("sxm.player.test")
    player_state = PlayerState()

    assert player_state.mark_attempt(logger) is True
    assert "Attempting to connect SXM Client" in caplog.text

    assert player_state.mark_attempt(logger) is False
    assert player_state.mark_attempt(logger) is False
    assert caplog.text.count("retrying in 1 seconds") == 1

    clock.now += 2
    assert player_state.mark_attempt(logger) is True

    # the fresh window announced its own wait
    assert player_state.mark_attempt(logger) is False
    assert caplog.text.count("retrying in 2 seconds") == 1


def test_cooldown_ladder(clock: FakeClock) -> None:
    """Test PlayerState.increase_cooldown walking the retry schedule."""

    # consecutive failures walk the retry schedule rung by rung, then
    # clamp at the 600s tail
    player_state = PlayerState()

    for expected in COOLDOWN_SCHEDULE:
        player_state.mark_failure()
        assert player_state.increase_cooldown() == expected

    # past the last rung every retry waits 10 minutes
    player_state.mark_failure()
    assert player_state.increase_cooldown() == 600

    # the last cooldown was set at now=100, so it expires at 700
    clock.now += 599
    assert player_state.can_connect is False

    clock.now += 2
    assert player_state.can_connect is True


def test_failures_reset_after_quiet_period(
    clock: FakeClock, xm_channels_response: List[dict]
) -> None:
    """Test PlayerState resetting its failure count after a quiet period."""

    # after 5 minutes without a failure the failure counter drops to 0,
    # so the next cooldown starts at the short tier again
    player_state = PlayerState()
    player_state.update_channels(xm_channels_response)

    for _ in range(5):
        player_state.mark_failure()
    assert player_state.increase_cooldown() == COOLDOWN_SCHEDULE[4]

    clock.now += 301
    assert player_state.is_connected

    player_state.mark_failure()
    assert player_state.increase_cooldown() == COOLDOWN_SCHEDULE[0]


def test_update_live_without_payload_resets_clock(
    state: PlayerState, xm_live_channel: Dict[str, Any]
) -> None:
    """Test PlayerState.update_live resetting the clock without a payload."""

    state.update_live(xm_live_channel)
    assert state.start_time is not None

    # `update_live` handles `None`, which its `dict` annotation leaves out
    state.update_live(None)  # type: ignore[ty:invalid-argument-type]

    assert state.live is None
    assert state.start_time is None


def test_radio_time_uses_wall_clock_without_offset(
    state: PlayerState, xm_live_channel: Dict[str, Any]
) -> None:
    """Test PlayerState.radio_time using the wall clock without an offset."""

    # seeded without a time offset, the radio clock falls back to the wall clock
    state.set_raw_live((None, None, xm_live_channel, None))

    now = datetime.now(timezone.utc)
    assert state.radio_time is not None
    assert abs((state.radio_time - now).total_seconds()) < 5


def test_update_live_reset_returns_clean_tuple(
    state: PlayerState, xm_live_channel: Dict[str, Any]
) -> None:
    """Test PlayerState.update_live reset leaving a clean raw live tuple."""

    # the reset branch must leave a tuple that survives the trip to a worker
    # process: a None offset, never a zero of the wrong type. The server
    # offset is a clock measurement, not live data, so it survives the reset
    state.update_offset(timedelta(seconds=12))
    state.update_live(xm_live_channel)

    # `update_live` handles `None`, which its `dict` annotation leaves out
    state.update_live(None)  # type: ignore[ty:invalid-argument-type]

    assert state.get_raw_live() == (None, None, None, timedelta(seconds=12))


def test_update_live_reset_returns_clean_tuple_without_offset(
    state: PlayerState, xm_live_channel: Dict[str, Any]
) -> None:
    """Test PlayerState.update_live reset leaving a clean tuple without an offset."""

    state.update_live(xm_live_channel)

    # `update_live` handles `None`, which its `dict` annotation leaves out
    state.update_live(None)  # type: ignore[ty:invalid-argument-type]

    assert state.get_raw_live() == (None, None, None, None)


def test_set_raw_live_none_clears_live_state(
    state: PlayerState, xm_live_channel: Dict[str, Any]
) -> None:
    """Test PlayerState.set_raw_live clearing the live state for an empty tuple."""

    # a worker restoring `(None, None, None)` must not keep reporting the
    # previous stream's live data
    state.update_live(xm_live_channel)
    assert state.live is not None

    state.set_raw_live((None, None, None, None))

    assert state.live is None
    assert state.start_time is None
    assert state.radio_time is None


def test_set_raw_live_accumulates_xtra_incremental_items(state: PlayerState) -> None:
    """Test PlayerState.set_raw_live accumulating incremental XTRA items."""

    # XTRA payloads only carry clips appended since the previous
    # notification, so a worker must merge them into its timeline or
    # cuts turn over before the processor ever sees them
    state.set_raw_live(
        (None, None, _xtra_payload(XTRA_CHANNEL_GUID, [_xtra_item("cut-1", 0)]), None)
    )
    state.set_raw_live(
        (None, None, _xtra_payload(XTRA_CHANNEL_GUID, [_xtra_item("cut-2", 3)]), None)
    )

    assert state.live is not None
    assert [cut.guid for cut in state.live.cut_markers] == ["cut-1", "cut-2"]


def test_set_raw_live_accumulation_deduplicates_clips(state: PlayerState) -> None:
    """Test PlayerState.set_raw_live deduplicating re-sent XTRA clips."""

    # a re-sent clip (same id) is a refresh of a clip already in the
    # timeline, not a second copy
    state.set_raw_live(
        (None, None, _xtra_payload(XTRA_CHANNEL_GUID, [_xtra_item("cut-1", 0)]), None)
    )
    state.set_raw_live(
        (None, None, _xtra_payload(XTRA_CHANNEL_GUID, [_xtra_item("cut-1", 0)]), None)
    )

    assert state.live is not None
    assert [cut.guid for cut in state.live.cut_markers] == ["cut-1"]


def test_update_live_accumulates_xtra_incremental_items(state: PlayerState) -> None:
    """Test PlayerState.update_live accumulating incremental XTRA items."""

    # the runner-side path accumulates too, so a restarted worker's
    # spawn snapshot keeps the timeline the previous worker built
    state.update_live(_xtra_payload(XTRA_CHANNEL_GUID, [_xtra_item("cut-1", 0)]))
    state.update_live(_xtra_payload(XTRA_CHANNEL_GUID, [_xtra_item("cut-2", 3)]))

    assert state.live is not None
    assert [cut.guid for cut in state.live.cut_markers] == ["cut-1", "cut-2"]


def test_xtra_accumulation_caps_the_timeline(state: PlayerState) -> None:
    """Test PlayerState.update_live capping the accumulated XTRA timeline."""

    # the accumulated timeline keeps only the newest clips, bounding the
    # merge's memory however long the channel runs
    first = [_xtra_item(f"cut-{i:03d}", i) for i in range(XTRA_ITEMS_CAP // 2)]
    second = [
        _xtra_item(f"cut-{i:03d}", i)
        for i in range(XTRA_ITEMS_CAP // 2, XTRA_ITEMS_CAP + XTRA_ITEMS_CAP // 2)
    ]
    state.update_live(_xtra_payload(XTRA_CHANNEL_GUID, first))
    state.update_live(_xtra_payload(XTRA_CHANNEL_GUID, second))

    assert state.live is not None
    guids = [cut.guid for cut in state.live.cut_markers]
    assert len(guids) == XTRA_ITEMS_CAP
    # the newest clips survive the cap; the oldest half is dropped
    assert guids[-1] == f"cut-{len(first) + len(second) - 1:03d}"
    assert guids[0] == f"cut-{len(first):03d}"


def test_xtra_accumulation_resets_when_the_channel_changes(state: PlayerState) -> None:
    """Test PlayerState.set_raw_live resetting the XTRA timeline on a new channel."""

    # a payload for a different channel starts a fresh timeline instead
    # of mixing two channels' clips
    state.set_raw_live(
        (None, None, _xtra_payload(XTRA_CHANNEL_GUID, [_xtra_item("cut-1", 0)]), None)
    )
    state.set_raw_live(
        (
            None,
            None,
            _xtra_payload("another-channel", [_xtra_item("cut-2", 3)]),
            None,
        )
    )

    assert state.live is not None
    assert [cut.guid for cut in state.live.cut_markers] == ["cut-2"]


def test_linear_payloads_replace_the_timeline(
    state: PlayerState, xm_live_channel: Dict[str, Any]
) -> None:
    """Test PlayerState.update_live replacing the timeline for linear payloads."""

    # linear payloads carry the full live window, so they replace the
    # timeline whole; no accumulation means no duplicated cuts
    state.update_live(xm_live_channel)
    state.update_live(xm_live_channel)

    payload_cuts = len(
        [item for item in xm_live_channel["items"] if item.get("timestamp")]
    )
    assert state.live is not None
    assert len(state.live.cut_markers) == payload_cuts


def test_update_offset_shifts_both_clock_reads_equally(
    state: PlayerState, xm_live_channel: Dict[str, Any]
) -> None:
    """Test PlayerState.update_offset shifting both clock reads equally."""

    # the offset converts wall-clock reads into the radio's time base;
    # both the update_live anchor and radio_time's read shift, so the
    # elapsed-time relationship between them cancels the offset out
    offset = timedelta(seconds=30)
    state.update_offset(offset)
    state.update_live(xm_live_channel)

    now = datetime.now(timezone.utc)
    # the anchor lands on the shifted wall clock
    assert state.start_time is not None
    assert abs((state.start_time - (now + offset)).total_seconds()) < 5
    # radio_time's read shifts identically, so it tracks the anchor
    assert state.radio_time is not None
    assert abs((state.radio_time - state.start_time).total_seconds()) < 5
    # edge payloads carry no wall-clock render time, so no time offset
    assert state.get_raw_live()[1] is None


def test_raw_live_roundtrip_ships_server_offset(
    state: PlayerState, xm_live_channel: Dict[str, Any]
) -> None:
    """Test PlayerState.get_raw_live carrying the server offset."""

    state.update_offset(timedelta(seconds=12))
    state.update_live(xm_live_channel)
    raw_live = state.get_raw_live()

    restored = PlayerState()
    restored.set_raw_live(raw_live)

    assert restored.get_raw_live() == raw_live


def test_set_raw_live_accepts_legacy_three_slot_tuple(
    state: PlayerState, xm_live_channel: Dict[str, Any]
) -> None:
    """Test PlayerState.set_raw_live accepting a legacy three-slot tuple."""

    # sxm-discord's default worker args still ship 3-tuples; a missing
    # fourth slot means "no offset known", not a crash
    state.set_raw_live((None, None, xm_live_channel))  # type: ignore[ty:invalid-argument-type]

    assert state.live is not None
    assert state.get_raw_live()[3] is None


def test_update_offset_is_read_into_radio_time(
    state: PlayerState, xm_live_channel: Dict[str, Any]
) -> None:
    """Test PlayerState.radio_time applying an offset set after the anchor."""

    # an offset arriving after the anchor (the 15-minute metronome cadence
    # can postdate a stream) applies to radio_time's clock read too
    state.update_live(xm_live_channel)
    before = state.radio_time
    assert before is not None

    state.update_offset(timedelta(seconds=5))

    after = state.radio_time
    assert after is not None
    # radio_time slid by the full offset: its read is corrected, the
    # already-set anchor is not
    assert abs((after - before - timedelta(seconds=5)).total_seconds()) < 5
    assert state.get_raw_live()[3] == timedelta(seconds=5)


def test_state_db_lazily_created_under_processed_folder(tmp_path: Path) -> None:
    """Test PlayerState creating its database lazily under the processed folder."""

    state = PlayerState()

    # without a processed folder there is no database session
    assert state.db is None

    state.processed_folder = str(tmp_path)
    db = state.db

    assert isinstance(db, Session)
    assert (tmp_path / "songs.db").exists()
    # the session is created once and reused
    assert state.db is db

    db.close()


def _song_kwargs(**overrides: datetime) -> Dict[str, Any]:
    kwargs = {
        "guid": "song-guid",
        "title": "Test Song",
        "artist": "Test Artist",
        "album": "Test Album",
        "air_time": datetime(2021, 7, 15, tzinfo=timezone.utc),
        "channel": "octane",
        "file_path": "/tmp/test song.mp3",
        "image_url": None,
    }
    kwargs.update(overrides)
    return kwargs


def _episode_kwargs(**overrides: datetime) -> Dict[str, Any]:
    kwargs = {
        "guid": "episode-guid",
        "title": "Test Episode",
        "show": "Test Show",
        "air_time": datetime(2021, 7, 15, tzinfo=timezone.utc),
        "channel": "octane",
        "file_path": "/tmp/test episode.mp3",
        "image_url": None,
    }
    kwargs.update(overrides)
    return kwargs


def test_song_pretty_names() -> None:
    """Test Song pretty names."""

    song = Song(**_song_kwargs())

    assert song.pretty_name == '"Test Song" by Test Artist'
    assert song.bold_name == '**"Test Song"** by **Test Artist**'


def test_song_get_pretty_name_handles_missing_parts() -> None:
    """Test Song.get_pretty_name with missing parts."""

    assert Song.get_pretty_name(None, None) == '"" by '
    assert Song.get_pretty_name("T", "A", bold=True) == '**"T"** by **A**'


def test_song_air_time_smart_adds_utc() -> None:
    """Test Song.air_time_smart adding the UTC timezone."""

    song = Song(**_song_kwargs(air_time=datetime(2021, 7, 15)))

    assert song.air_time.tzinfo is None
    assert song.air_time_smart == datetime(2021, 7, 15, tzinfo=timezone.utc)


def test_archive_table_schemas() -> None:
    """Test the DBSong and DBEpisode table schemas."""

    # DBSong/DBEpisode are the public schema of the archive database
    assert DBSong.__tablename__ == "songs"
    assert DBEpisode.__tablename__ == "episodes"

    assert {column.key for column in DBSong.__table__.columns} == {
        "guid",
        "title",
        "artist",
        "album",
        "air_time",
        "channel",
        "file_path",
        "image_url",
    }
    assert {column.key for column in DBEpisode.__table__.columns} == {
        "guid",
        "title",
        "show",
        "air_time",
        "channel",
        "file_path",
        "image_url",
    }


def test_song_from_db_row() -> None:
    """Test Song.model_validate from a DBSong row."""

    # archive rows convert to their pydantic view via model_validate
    db_song = DBSong(**_song_kwargs())

    song = Song.model_validate(db_song)

    assert song.guid == "song-guid"
    assert song.pretty_name == '"Test Song" by Test Artist'


def test_episode_from_db_row() -> None:
    """Test Episode.model_validate from a DBEpisode row."""

    db_episode = DBEpisode(**_episode_kwargs())

    episode = Episode.model_validate(db_episode)

    assert episode.guid == "episode-guid"
    assert episode.show == "Test Show"


def test_episode_pretty_names() -> None:
    """Test Episode pretty names."""

    episode = Episode(**_episode_kwargs())

    assert (
        episode.pretty_name
        == '"Test Episode" (Test Show) from 2021-07-15 00:00:00+00:00'
    )
    # the show title stays unbolded even in the bold variant
    assert (
        episode.bold_name
        == '**"Test Episode"** (Test Show) from 2021-07-15 00:00:00+00:00'
    )


def test_episode_pretty_name_without_air_time() -> None:
    """Test Episode.get_pretty_name without an air time."""

    # episodes whose air time is unknown drop the "from ..." suffix instead
    # of rendering it as "from None"
    assert Episode.get_pretty_name("T", "S", None) == '"T" (S)'
    assert Episode.get_pretty_name("T", "S", None, bold=True) == '**"T"** (S)'
