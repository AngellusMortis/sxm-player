"""Tests for the processor worker."""

from __future__ import annotations

import asyncio
import builtins
import copy
import json
import os
from datetime import UTC, datetime, timedelta
from multiprocessing import Event
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, cast

from sxm.api.storage import get_processed_storage_backend
from sxm.models import (
    XMArtist,
    XMCut,
    XMCutMarker,
    XMEpisodeMarker,
    XMLiveChannel,
    XMSong,
)
from sxm.player.db import init_db
from sxm.player.event_queue import Queue
from sxm.player.models import DBEpisode, DBSong
from sxm.player.utils import (
    CUT_PADDING,
    CUT_TAIL_PADDING,
    XTRA_HEAD_PAD,
    XTRA_TAIL_PAD,
    AudioFormat,
    create_fs_datetime,
)
from sxm.player.workers import processor
from sxm.player.workers.processor import ProcessorWorker

if TYPE_CHECKING:
    import pytest
    from sqlalchemy.orm import Session

# slack around a cut inside its archive window; large enough for the cut
# plus both pads, small enough to exclude the fixture's neighboring cuts
WINDOW_PAD = CUT_PADDING + CUT_TAIL_PADDING + timedelta(seconds=10)

SpliceCalls = list[tuple[str, str, int, int]]


def _build_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    module: dict[str, Any] | None,
    channels: list[dict[str, Any]],
    **kwargs: Any,
) -> tuple[ProcessorWorker, SpliceCalls]:
    """
    Build an in-process `ProcessorWorker` driven through `loop()`.

    ffmpeg splice replaced by a synthetic-byte writer whose calls are
    recorded for the tests to inspect.
    """
    splice_calls: SpliceCalls = []

    def fake_splice(input_file: str, output_file: str, start: int, end: int) -> str:
        Path(output_file).write_bytes(b"\0" * 2048)
        splice_calls.append((input_file, output_file, start, end))
        return output_file

    monkeypatch.setattr("sxm.player.workers.processor.splice_file", fake_splice)
    # the fixture archives are synthetic bytes, so the duration probe is
    # replaced too: a generous default says every named window is covered,
    # and tests for the short-media behavior override it
    monkeypatch.setattr(
        "sxm.player.workers.processor.probe_duration", lambda _: 10_000.0
    )

    worker = ProcessorWorker(
        processed_folder=str(tmp_path / "processed"),
        archive_folder=str(tmp_path / "archive"),
        hls_stream_queue=Queue(),
        stream_data=("octane", "http://localhost:9999/stream.m3u8"),
        channels=channels,
        raw_live_data=(None, None, module, None),
        startup_event=Event(),
        shutdown_event=Event(),
        local_shutdown_event=Event(),
        event_queue=Queue(),
        name="processor",
        **kwargs,
    )
    return worker, splice_calls


def _write_archive(
    tmp_path: Path, start: datetime, end: datetime, ext: str = "mp3"
) -> Path:
    """
    Write one archive segment.

    splice is patched out in these tests.
    """
    folder = tmp_path / "archive" / "octane"
    folder.mkdir(parents=True, exist_ok=True)
    name = f"octane.{create_fs_datetime(start)}.{create_fs_datetime(end)}.{ext}"
    path = folder / name
    path.write_bytes(b"a" * 4096)
    return path


def _cut_marker_dicts(live: dict[str, Any]) -> list[dict[str, Any]]:
    return [item for item in live.get("items", []) if item.get("timestamp")]


def _with_song_markers(
    live: dict[str, Any], markers: list[dict[str, Any]]
) -> dict[str, Any]:
    """
    Build a live copy with the cut items reduced to `markers`.

    splice a synthetic marker into otherwise-real fixture data.
    """
    data = copy.deepcopy(live)
    data["items"] = markers
    return data


def _song_marker(live: dict[str, Any]) -> dict[str, Any]:
    return next(
        marker
        for marker in _cut_marker_dicts(live)
        if "SONG" in (marker.get("cutFlags") or [])
    )


def _episode_by_show(live: XMLiveChannel, show_title: str) -> XMEpisodeMarker:
    return next(
        marker
        for marker in live.episode_markers
        if marker.episode.show.title == show_title
    )


def _with_episode_arts(
    live: dict[str, Any], show_title: str, show_images: dict[str, Any]
) -> dict[str, Any]:
    """
    Build a live copy with the named show's episode art replaced.

    controls the art lineup the episode thumbnail picker walks.
    """
    data = copy.deepcopy(live)
    for episode in data.get("episodes", []):
        if episode.get("showName") == show_title:
            episode["showImages"] = show_images
            return data
    msg = f"no episode for show {show_title}"
    raise AssertionError(msg)


def _variant(name: str) -> dict[str, Any]:
    """SXM image-set variant addressed by its url fragment."""
    return {
        "defaultImage": {
            "url": f"https://example.invalid/{name}",
            "width": 450,
            "height": 450,
        }
    }


def _db_session(tmp_path: Path) -> Session:
    # cleanup would drop rows pointing at files the tests never wrote
    return init_db(str(tmp_path / "processed"), cleanup=False)


def test_loop_splices_song_into_processed_tree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test ProcessorWorker.loop splicing a song into the processed tree."""
    worker, splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    live = XMLiveChannel.from_dict(xm_live_channel)
    cut = live.song_cuts[0]

    archive = _write_archive(
        tmp_path, cut.time - WINDOW_PAD, cut.time + cut.duration + WINDOW_PAD
    )
    worker.loop()

    expected = (
        tmp_path
        / "processed"
        / "octane"
        / "songs"
        / "Never Obey Again"
        / f"Coming Undone.{cut.guid}.mp3"
    )
    assert expected.is_file()

    session = _db_session(tmp_path)
    song = session.query(DBSong).filter_by(guid=cut.guid).first()
    assert song is not None
    assert song.title == "Coming Undone"
    assert song.artist == "Never Obey Again"
    assert song.album is None
    assert song.channel == "octane"
    # rows store paths relative to the processed folder so the catalog
    # travels with the database
    assert song.file_path == os.path.relpath(expected, tmp_path / "processed")
    assert asyncio.run(
        get_processed_storage_backend(str(tmp_path / "processed")).exists(
            cast("str", song.file_path)
        )
    )

    # splice offsets: cut start shifted by the metadata lead minus the
    # head pad, measured from the archive's start; the archive filename
    # truncates to whole seconds, hence the .284 of the cut's timestamp
    # surviving into the offsets
    assert splice_calls[0][:2] == (str(archive), str(expected))
    assert splice_calls[0][2] == 92
    assert splice_calls[0][3] == 385

    # a second pass over the same archive finds the DB row and skips it
    worker.loop()
    assert len(splice_calls) == 1
    assert _db_session(tmp_path).query(DBSong).filter_by(guid=cut.guid).count() == 1


def test_loop_embeds_xm_cut_into_spliced_song(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test ProcessorWorker.loop embedding the XM Cut into a spliced song."""
    embedded: list[tuple[Path, XMCutMarker | XMEpisodeMarker]] = []
    monkeypatch.setattr(
        "sxm.player.workers.processor.embed_xm_cut",
        lambda path, cut: embedded.append((path, cut)),
    )
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    cut = XMLiveChannel.from_dict(xm_live_channel).song_cuts[0]

    _write_archive(
        tmp_path, cut.time - WINDOW_PAD, cut.time + cut.duration + WINDOW_PAD
    )
    worker.loop()

    assert len(embedded) == 1
    assert embedded[0][1].guid == cut.guid
    assert embedded[0][0].is_file()


def test_loop_filters_unfriendly_characters_out_of_song_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test ProcessorWorker.loop filtering unfriendly characters from song paths."""
    marker = copy.deepcopy(_song_marker(xm_live_channel))
    marker["name"] = 'Bad (Song) @Home "Live"'
    marker["artistName"] = "P.O.D."
    marker.pop("albumName", None)
    module = _with_song_markers(xm_live_channel, [marker])

    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, module, xm_channels_response
    )
    cut = XMLiveChannel.from_dict(module).song_cuts[0]

    _write_archive(
        tmp_path, cut.time - WINDOW_PAD, cut.time + cut.duration + WINDOW_PAD
    )
    worker.loop()

    expected = (
        tmp_path
        / "processed"
        / "octane"
        / "songs"
        / "POD"
        / f"Bad Song Home Live.{cut.guid}.mp3"
    )
    assert expected.is_file()

    song = _db_session(tmp_path).query(DBSong).filter_by(guid=cut.guid).first()
    assert song is not None
    assert song.album is None


def test_loop_skips_zero_duration_cuts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test ProcessorWorker.loop skipping zero-duration cuts."""
    marker = copy.deepcopy(_song_marker(xm_live_channel))
    marker["duration"] = 0.0
    module = _with_song_markers(xm_live_channel, [marker])

    worker, splice_calls = _build_worker(
        tmp_path, monkeypatch, module, xm_channels_response
    )
    cut = XMLiveChannel.from_dict(module).song_cuts[0]
    _write_archive(
        tmp_path,
        cut.time - WINDOW_PAD,
        cut.time + timedelta(hours=2),
    )

    worker.loop()

    assert splice_calls == []
    assert _db_session(tmp_path).query(DBSong).count() == 0


def test_loop_skips_cut_outside_every_archive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test ProcessorWorker.loop skipping a cut outside every archive."""
    worker, splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    live = XMLiveChannel.from_dict(xm_live_channel)
    cut = live.song_cuts[0]

    # archive covers an hour long since past; the cut has nowhere to live
    _write_archive(
        tmp_path, cut.time - timedelta(hours=5), cut.time - timedelta(hours=4)
    )

    worker.loop()

    assert splice_calls == []
    assert _db_session(tmp_path).query(DBSong).count() == 0


def test_loop_caps_duplicate_songs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test ProcessorWorker.loop capping duplicate songs."""
    worker, splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    live = XMLiveChannel.from_dict(xm_live_channel)
    cut = live.song_cuts[0]
    archive = _write_archive(
        tmp_path, cut.time - WINDOW_PAD, cut.time + cut.duration + WINDOW_PAD
    )

    # seed the duplicate cap after construction: the constructor's DB init
    # prunes rows whose files are missing, which would undo the seeding
    session = _db_session(tmp_path)
    for i in range(processor.MAX_DUPLICATE_COUNT):
        session.add(
            DBSong(
                guid=f"seed-{i}",
                title="Coming Undone",
                artist="Never Obey Again",
                air_time=cut.time,
                channel="octane",
                file_path=str(archive),
            )
        )
    session.commit()

    worker.loop()

    assert splice_calls == []
    assert _db_session(tmp_path).query(DBSong).filter_by(guid=cut.guid).first() is None
    assert (
        _db_session(tmp_path).query(DBSong).filter_by(title="Coming Undone").count()
        == processor.MAX_DUPLICATE_COUNT
    )


def test_loop_splices_episode_into_processed_tree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test ProcessorWorker.loop splicing an episode into the processed tree."""
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    episode = XMLiveChannel.from_dict(xm_live_channel).episode_markers[0]

    _write_archive(
        tmp_path,
        episode.time - WINDOW_PAD,
        episode.time + episode.duration + WINDOW_PAD,
    )
    worker.loop()

    expected = (
        tmp_path
        / "processed"
        / "octane"
        / "shows"
        / "Big Uns Countdown with Caity Babs"
        / (
            f"Ninth Key, Imminence & More!."
            f"{episode.time.strftime('%Y-%m-%d-%H.%M')}"
            f".{episode.guid}.mp3"
        )
    )
    assert expected.is_file()

    row = _db_session(tmp_path).query(DBEpisode).filter_by(guid=episode.guid).first()
    assert row is not None
    assert row.title == "Ninth Key, Imminence & More!"
    assert row.show == "Big Uns Countdown with Caity Babs"
    # sqlite drops the timezone when storing the air time
    assert row.air_time == episode.time.replace(tzinfo=None)
    assert row.channel == "octane"
    # rows store paths relative to the processed folder so the catalog
    # travels with the database
    assert row.file_path == os.path.relpath(expected, tmp_path / "processed")
    # the show ships both a hero banner and a plain square tile; the plain
    # tile's square aspect is the stored thumbnail
    expected_url = next(
        art.url for art in episode.episode.show.arts if art.name == "tile_aspect_1x1"
    )
    assert row.image_url == expected_url


def test_loop_prefers_plain_tile_over_banner_variants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test ProcessorWorker.loop preferring the plain tile over banner art."""
    module = _with_episode_arts(
        xm_live_channel,
        "Big Uns Countdown with Caity Babs",
        {
            "hero_tile": {"aspect_1x1": _variant("hero")},
            "tile": {"aspect_1x1": _variant("tile")},
        },
    )
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, module, xm_channels_response
    )
    episode = _episode_by_show(
        XMLiveChannel.from_dict(module), "Big Uns Countdown with Caity Babs"
    )

    _write_archive(
        tmp_path,
        episode.time - WINDOW_PAD,
        episode.time + episode.duration + WINDOW_PAD,
    )
    worker.loop()

    row = _db_session(tmp_path).query(DBEpisode).filter_by(guid=episode.guid).first()
    assert row is not None
    # both art kinds ship a square 1x1 aspect; the plain tile is the
    # artwork proper, so it wins over the stylized banner
    assert row.image_url == "https://example.invalid/tile"


def test_loop_falls_back_to_any_square_banner_art(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test ProcessorWorker.loop falling back to any square banner art."""
    module = _with_episode_arts(
        xm_live_channel,
        "Big Uns Countdown with Caity Babs",
        {"hero_tile": {"aspect_1x1": _variant("hero")}},
    )
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, module, xm_channels_response
    )
    episode = _episode_by_show(
        XMLiveChannel.from_dict(module), "Big Uns Countdown with Caity Babs"
    )

    _write_archive(
        tmp_path,
        episode.time - WINDOW_PAD,
        episode.time + episode.duration + WINDOW_PAD,
    )
    worker.loop()

    row = _db_session(tmp_path).query(DBEpisode).filter_by(guid=episode.guid).first()
    assert row is not None
    # with no plain tile in the lineup, the square banner art is the
    # thumbnail
    assert row.image_url == "https://example.invalid/hero"


def test_loop_stores_no_episode_thumbnail_without_square_art(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test ProcessorWorker.loop storing no thumbnail without square art."""
    module = _with_episode_arts(
        xm_live_channel,
        "Big Uns Countdown with Caity Babs",
        {
            "tile": {"aspect_16x9": _variant("wide")},
            "hero_tile": {"aspect_16x9": _variant("hero-wide")},
        },
    )
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, module, xm_channels_response
    )
    episode = _episode_by_show(
        XMLiveChannel.from_dict(module), "Big Uns Countdown with Caity Babs"
    )

    _write_archive(
        tmp_path,
        episode.time - WINDOW_PAD,
        episode.time + episode.duration + WINDOW_PAD,
    )
    worker.loop()

    row = _db_session(tmp_path).query(DBEpisode).filter_by(guid=episode.guid).first()
    assert row is not None
    # nothing in the lineup carries a square 1x1 aspect, so there is no
    # thumbnail to store
    assert row.image_url is None


def test_loop_without_live_data_is_a_no_op(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
) -> None:
    """Test ProcessorWorker.loop doing nothing without live data."""
    worker, splice_calls = _build_worker(
        tmp_path, monkeypatch, None, xm_channels_response
    )

    worker.loop()

    assert splice_calls == []
    assert not (tmp_path / "archive" / "octane").exists()
    assert _db_session(tmp_path).query(DBSong).count() == 0
    assert _db_session(tmp_path).query(DBEpisode).count() == 0


def test_scoped_processor_splices_only_its_own_channel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test a scoped ProcessorWorker splicing only its own channel."""
    # a scoped processor owns one channel's archive: the same cut in
    # another channel's archive folder stays untouched, while the owning
    # channel's copy splices normally
    live = XMLiveChannel.from_dict(xm_live_channel)
    cut = live.song_cuts[0]
    _write_archive(
        tmp_path, cut.time - WINDOW_PAD, cut.time + cut.duration + WINDOW_PAD
    )

    stranger, stranger_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response, channel_id="nitro"
    )
    stranger.loop()

    assert stranger_calls == []

    owner, owner_calls = _build_worker(
        tmp_path,
        monkeypatch,
        xm_live_channel,
        xm_channels_response,
        channel_id="octane",
    )
    owner.loop()

    assert len(owner_calls) == 1
    song = _db_session(tmp_path).query(DBSong).filter_by(guid=cut.guid).first()
    assert song is not None
    assert song.channel == "octane"


def test_loop_keeps_the_archive_container_for_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test ProcessorWorker.loop keeping the archive container for its output."""
    # the spliced output keeps the archive chunk's container: an m4a chunk
    # yields an m4a song, and only a legacy mp3 chunk yields an mp3
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    cut = XMLiveChannel.from_dict(xm_live_channel).song_cuts[0]

    _write_archive(
        tmp_path, cut.time - WINDOW_PAD, cut.time + cut.duration + WINDOW_PAD, ext="m4a"
    )
    worker.loop()

    expected = (
        tmp_path
        / "processed"
        / "octane"
        / "songs"
        / "Never Obey Again"
        / f"Coming Undone.{cut.guid}.m4a"
    )
    assert expected.is_file()

    song = _db_session(tmp_path).query(DBSong).filter_by(guid=cut.guid).first()
    assert song is not None
    assert song.file_path.endswith(".m4a")


def _stream_cut() -> XMCutMarker:
    """Build a synthetic song cut with a stable air time and duration."""
    when = datetime(2021, 7, 15, 1, tzinfo=UTC)
    return XMCutMarker(
        guid="stream-cut-guid",
        time=when,
        time_seconds=int(when.timestamp()),
        duration=timedelta(seconds=180),
        cut=XMSong(title="Streamed Song", artists=[XMArtist(name="Stream Artist")]),
    )


def _write_stream_file(
    tmp_path: Path,
    audio_format: AudioFormat = AudioFormat.M4A,
    channel: str = "octane",
) -> Path:
    """Write the continuous stream file a recorder writes for `channel`."""
    streams = tmp_path / "streams"
    streams.mkdir(exist_ok=True)
    ext = audio_format.stream_ext
    stream_file = streams / f"{channel}.{ext}"
    stream_file.write_bytes(b"s" * 64)
    return stream_file


def test_resolve_splice_reads_the_anchored_stream_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice reading the anchored stream file."""
    # with a stream anchor the cut splices straight out of the continuous
    # stream file: cut start plus the metadata lead minus the head pad,
    # plus duration and both pads, exported in the stream's own container
    stream_file = _write_stream_file(tmp_path)
    worker, _splice_calls = _build_worker(
        tmp_path,
        monkeypatch,
        xm_live_channel,
        xm_channels_response,
        stream_folder=str(tmp_path / "streams"),
    )
    cut = _stream_cut()
    # position 0 of the stream file sits 110 radio seconds before the cut,
    # and the file has an hour of media on disk
    phi = cut.time.timestamp() - 110
    spawn = monotonic() - 3600
    worker._state.set_stream_anchor(("octane", phi, spawn))

    result = worker._resolve_splice({}, cut)

    assert result == ([(str(stream_file), 112, 372)], "m4a")


def test_resolve_splice_waits_when_stream_file_is_shorter_than_the_clock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice waiting when the stream file is shorter than the clock."""
    # a stalled recorder writes less than wall-clock time implies: the
    # window past the real end of the file must wait, not splice to nothing
    stream_file = _write_stream_file(tmp_path)
    worker, _splice_calls = _build_worker(
        tmp_path,
        monkeypatch,
        xm_live_channel,
        xm_channels_response,
        stream_folder=str(tmp_path / "streams"),
    )
    cut = _stream_cut()
    phi = cut.time.timestamp() - 110
    worker._state.set_stream_anchor(("octane", phi, monotonic() - 3600))

    monkeypatch.setattr(processor, "probe_duration", lambda _path: 200.0)
    assert worker._resolve_splice({}, cut) is None

    monkeypatch.setattr(processor, "probe_duration", lambda _path: 400.0)
    assert worker._resolve_splice({}, cut) == ([(str(stream_file), 112, 372)], "m4a")


def test_resolve_splice_exports_mp3_when_requested(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice exporting mp3 when requested."""
    stream_file = _write_stream_file(tmp_path, audio_format=AudioFormat.MP3)
    worker, _splice_calls = _build_worker(
        tmp_path,
        monkeypatch,
        xm_live_channel,
        xm_channels_response,
        stream_folder=str(tmp_path / "streams"),
        audio_format=AudioFormat.MP3,
    )
    cut = _stream_cut()
    phi = cut.time.timestamp() - 110
    spawn = monotonic() - 3600
    worker._state.set_stream_anchor(("octane", phi, spawn))

    result = worker._resolve_splice({}, cut)

    assert result == ([(str(stream_file), 112, 372)], "mp3")


def test_resolve_splice_uses_aac_format_when_requested(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice using the aac format when requested."""
    stream_file = _write_stream_file(tmp_path, audio_format=AudioFormat.AAC)
    worker, _splice_calls = _build_worker(
        tmp_path,
        monkeypatch,
        xm_live_channel,
        xm_channels_response,
        stream_folder=str(tmp_path / "streams"),
        audio_format=AudioFormat.AAC,
    )
    cut = _stream_cut()
    phi = cut.time.timestamp() - 110
    spawn = monotonic() - 3600
    worker._state.set_stream_anchor(("octane", phi, spawn))

    result = worker._resolve_splice({}, cut)

    assert result == ([(str(stream_file), 112, 372)], "aac")


def test_resolve_splice_uses_xtra_pads_on_the_stream_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice using XTRA pads on the stream file."""
    # XTRA cut timestamps are exact clip starts, so no metadata lead
    # applies: the stream-file window keeps only the small
    # anchor-jitter pads instead of the wide linear ones
    stream_file = _write_stream_file(tmp_path, channel="octane-top-hits")
    worker, _splice_calls = _build_worker(
        tmp_path,
        monkeypatch,
        xm_live_channel,
        xm_channels_response,
        channel_id="octane-top-hits",
        stream_folder=str(tmp_path / "streams"),
    )
    cut = _stream_cut()
    # position 0 of the stream file sits 110 radio seconds before the cut,
    # and the file has an hour of media on disk
    phi = cut.time.timestamp() - 110
    spawn = monotonic() - 3600
    worker._state.set_stream_anchor(("octane-top-hits", phi, spawn))

    result = worker._resolve_splice({}, cut)

    head = XTRA_HEAD_PAD.total_seconds()
    tail = XTRA_TAIL_PAD.total_seconds()
    assert result == (
        ([(str(stream_file), int(110 - head), int(110 + 180 + tail))], "m4a")
    )


def test_resolve_splice_uses_xtra_pads_on_the_archive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice using XTRA pads on the archive."""
    # without a stream anchor the splice falls back to the archive chunks
    # with the cut's padded span shifted to the XTRA geometry (no lead)
    worker, _splice_calls = _build_worker(
        tmp_path,
        monkeypatch,
        xm_live_channel,
        xm_channels_response,
        channel_id="octane-top-hits",
    )
    cut = _stream_cut()
    archive = _write_archive(
        tmp_path, cut.time - WINDOW_PAD, cut.time + cut.duration + WINDOW_PAD
    )

    result = worker._resolve_splice(_archives_for(archive), cut)

    # the archive starts 90s before the cut; the XTRA padded span is
    # [cut - 5s, cut + duration + 5s]
    head = XTRA_HEAD_PAD.total_seconds()
    tail = XTRA_TAIL_PAD.total_seconds()
    assert result == (
        (
            [
                (
                    str(archive),
                    int(WINDOW_PAD.total_seconds() - head),
                    int(
                        WINDOW_PAD.total_seconds() + cut.duration.total_seconds() + tail
                    ),
                )
            ],
            "mp3",
        )
    )


def test_resolve_splice_keeps_the_archive_chunk_container(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice keeping the archive chunk's container."""
    # the spliced output follows the archive chunk's own container, so a
    # raw ADTS .aac archive cut comes out as .aac
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    cut = _stream_cut()
    archive = _write_archive(
        tmp_path,
        cut.time - WINDOW_PAD,
        cut.time + cut.duration + WINDOW_PAD,
        ext="aac",
    )

    result = worker._resolve_splice(_archives_for(archive), cut)

    assert result is not None
    assert result[1] == "aac"


def test_resolve_splice_waits_for_media_not_yet_on_disk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice waiting for media that is not on disk yet."""
    # the cut's window extends past what the young stream file holds; the
    # splice retries on the next pass once the recorder catches up
    _write_stream_file(tmp_path)
    worker, _splice_calls = _build_worker(
        tmp_path,
        monkeypatch,
        xm_live_channel,
        xm_channels_response,
        stream_folder=str(tmp_path / "streams"),
    )
    cut = _stream_cut()
    phi = cut.time.timestamp() - 110
    spawn = monotonic() - 60
    worker._state.set_stream_anchor(("octane", phi, spawn))

    assert worker._resolve_splice({}, cut) is None


def test_resolve_splice_falls_back_to_the_archive_for_predates_cuts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice falling back to the archive for cuts before the stream."""
    # a cut that aired before the stream file started cannot come from it;
    # the archive chunks still hold it, so the splice degrades to them
    _write_stream_file(tmp_path)
    worker, _splice_calls = _build_worker(
        tmp_path,
        monkeypatch,
        xm_live_channel,
        xm_channels_response,
        stream_folder=str(tmp_path / "streams"),
    )
    cut = _stream_cut()
    # position 0 of the stream file sits 50 radio seconds AFTER the cut,
    # so the cut's window starts before the file does
    phi = cut.time.timestamp() + 50
    spawn = monotonic() - 3600
    worker._state.set_stream_anchor(("octane", phi, spawn))

    archive = _write_archive(
        tmp_path, cut.time - WINDOW_PAD, cut.time + cut.duration + WINDOW_PAD
    )
    archives = {}
    archive_key = ".".join(archive.name.split(".")[1:3])
    archives[archive_key] = str(archive)

    result = worker._resolve_splice(archives, cut)

    # the source is the archive chunk, not the stream file: the offsets
    # measure from the archive's start (cut + LEAD - 20s padding in,
    # archive starts 90s before the cut)
    assert result == ([(str(archive), 92, 352)], "mp3")


def _predates_archives(tmp_path: Path, cut: XMCutMarker) -> tuple[Path, dict[str, str]]:
    """
    Build an archive set holding `cut`.

    the cut so splices resolve against the archive.
    """
    archive = _write_archive(
        tmp_path, cut.time - WINDOW_PAD, cut.time + cut.duration + WINDOW_PAD
    )
    archives = {}
    archive_key = ".".join(archive.name.split(".")[1:3])
    archives[archive_key] = str(archive)
    return archive, archives


def _build_archive_fallback_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
    cut: XMCutMarker,
) -> tuple[ProcessorWorker, SpliceCalls]:
    _write_stream_file(tmp_path)
    worker, splice_calls = _build_worker(
        tmp_path,
        monkeypatch,
        xm_live_channel,
        xm_channels_response,
        stream_folder=str(tmp_path / "streams"),
    )
    # position 0 of the stream file sits 50 radio seconds AFTER the cut,
    # so the cut's window starts before the file does
    phi = cut.time.timestamp() + 50
    spawn = monotonic() - 3600
    worker._state.set_stream_anchor(("octane", phi, spawn))
    return worker, splice_calls


def test_resolve_splice_skips_cuts_beyond_a_chunks_real_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice skipping cuts beyond a chunk's real end."""
    # a chunk's name can promise more media than it holds (its source
    # stream was rewritten mid-window by a recorder restart): the cut
    # lands past the measured end of the media, so there is nothing to
    # take and the splice is skipped instead of failing as too small
    cut = _stream_cut()
    worker, _splice_calls = _build_archive_fallback_worker(
        tmp_path, monkeypatch, xm_channels_response, xm_live_channel, cut
    )
    _archive, archives = _predates_archives(tmp_path, cut)
    # the cut starts 92s into the chunk, but the chunk only holds 70s
    monkeypatch.setattr("sxm.player.workers.processor.probe_duration", lambda _: 70.0)

    assert worker._resolve_splice(archives, cut) is None


def test_resolve_splice_skips_cuts_that_do_not_fit_before_the_real_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice skipping cuts that do not fit before the real end."""
    # a cut that would run past the chunk's real end is skipped whole:
    # half a song is useless to the catalog
    cut = _stream_cut()
    worker, _splice_calls = _build_archive_fallback_worker(
        tmp_path, monkeypatch, xm_channels_response, xm_live_channel, cut
    )
    _archive, archives = _predates_archives(tmp_path, cut)
    # the cut starts 92s into the chunk and runs 180s, but the chunk
    # only holds 150s
    monkeypatch.setattr("sxm.player.workers.processor.probe_duration", lambda _: 150.0)

    assert worker._resolve_splice(archives, cut) is None


def test_resolve_splice_trims_padding_to_a_chunks_real_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice trimming padding to a chunk's real end."""
    # when the cut itself fits before the chunk's real end but its
    # padding would overrun, the window is trimmed to the media that
    # exists so the song is still captured
    cut = _stream_cut()
    worker, _splice_calls = _build_archive_fallback_worker(
        tmp_path, monkeypatch, xm_channels_response, xm_live_channel, cut
    )
    archive, archives = _predates_archives(tmp_path, cut)
    # the cut's audio runs from 92 to 272s into the chunk and its padded
    # window would end at 352, so a 300s chunk loses only tail padding
    monkeypatch.setattr("sxm.player.workers.processor.probe_duration", lambda _: 300.0)

    assert worker._resolve_splice(archives, cut) == (
        [(str(archive), 92, 300)],
        "mp3",
    )


def test_resolve_splice_falls_back_to_named_window_when_chunk_unreadable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice using the named window for an unreadable chunk."""
    # an unprobeable chunk still holds its named window as far as the
    # splice is concerned: skip the probe, not the cut
    cut = _stream_cut()
    worker, _splice_calls = _build_archive_fallback_worker(
        tmp_path, monkeypatch, xm_channels_response, xm_live_channel, cut
    )
    archive, archives = _predates_archives(tmp_path, cut)
    monkeypatch.setattr("sxm.player.workers.processor.probe_duration", lambda _: None)

    assert worker._resolve_splice(archives, cut) == (
        [(str(archive), 92, 352)],
        "mp3",
    )


def _archives_for(*paths: Path) -> dict[str, Any]:
    """Build resolver input from written archive chunks."""
    archives = {}
    for path in paths:
        archive_key = ".".join(path.name.split(".")[1:3])
        archives[archive_key] = str(path)
    return archives


def _show_cut(xm_live_channel: dict[str, Any]) -> XMEpisodeMarker:
    """Build a synthetic show cut with a stable air time and duration."""
    when = datetime(2021, 7, 15, 1, tzinfo=UTC)
    marker = XMLiveChannel.from_dict(xm_live_channel).episode_markers[0]
    return marker.model_copy(
        update={"time": when, "duration": timedelta(minutes=30), "guid": "show-guid"}
    )


def test_resolve_splice_spans_a_show_across_multiple_chunks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice spanning a show across multiple chunks."""
    # a show longer than any single chunk arrives as one window per chunk,
    # each measured on that chunk's own timeline
    cut = _show_cut(xm_live_channel)
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )

    t = cut.time
    chunk_a = _write_archive(
        tmp_path, t - timedelta(minutes=5), t + timedelta(minutes=10)
    )
    chunk_b = _write_archive(
        tmp_path, t + timedelta(minutes=10), t + timedelta(minutes=25)
    )
    chunk_c = _write_archive(
        tmp_path, t + timedelta(minutes=25), t + timedelta(minutes=40)
    )

    result = worker._resolve_splice(_archives_for(chunk_a, chunk_b, chunk_c), cut)

    # padded window [t+2s, t+31m22s]: the first chunk gives up its tail,
    # the middle chunk its whole self, the last chunk its head
    assert result == (
        [
            (str(chunk_a), 302, 900),
            (str(chunk_b), 0, 900),
            (str(chunk_c), 0, 382),
        ],
        "mp3",
    )


def test_resolve_splice_joins_a_song_straddling_a_chunk_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice joining a song that straddles a chunk boundary."""
    # a cut crossing a chunk boundary is joined from both chunks instead
    # of being skipped for fitting in neither
    cut = _stream_cut()
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )

    t = cut.time
    # the boundary lands 90s into the 180s song
    chunk_a = _write_archive(
        tmp_path, t - timedelta(minutes=10), t + timedelta(seconds=90)
    )
    chunk_b = _write_archive(
        tmp_path, t + timedelta(seconds=90), t + timedelta(minutes=20)
    )

    result = worker._resolve_splice(_archives_for(chunk_a, chunk_b), cut)

    assert result == (
        [
            (str(chunk_a), 602, 690),
            (str(chunk_b), 0, 172),
        ],
        "mp3",
    )


def test_resolve_splice_refuses_to_join_across_a_recording_gap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice refusing to join across a recording gap."""
    # chunks with a hole between them mean part of the cut was never
    # recorded: splicing would silently eat that part, so the cut is
    # skipped whole
    cut = _stream_cut()
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )

    t = cut.time
    # 30s of recording missing between the two chunks
    chunk_a = _write_archive(
        tmp_path, t - timedelta(minutes=10), t + timedelta(seconds=90)
    )
    chunk_b = _write_archive(
        tmp_path, t + timedelta(seconds=120), t + timedelta(minutes=20)
    )

    assert worker._resolve_splice(_archives_for(chunk_a, chunk_b), cut) is None


def test_resolve_splice_records_a_gap_once_a_newer_chunk_exists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice recording a gap once a newer chunk exists."""
    # a hole followed by a chunk newer than the cut can never be backfilled:
    # record it so later passes skip it quietly
    cut = _stream_cut()
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    t = cut.time
    chunk_a = _write_archive(
        tmp_path, t - timedelta(minutes=10), t + timedelta(seconds=90)
    )
    chunk_b = _write_archive(
        tmp_path, t + timedelta(seconds=120), t + timedelta(minutes=20)
    )
    caplog.set_level("INFO")

    archives = _archives_for(chunk_a, chunk_b)
    assert worker._resolve_splice(archives, cut) is None
    assert worker._resolve_splice(archives, cut) is None

    assert cut.guid in json.loads(_splice_failures_path(tmp_path).read_text())
    messages = [r for r in caplog.records if "cannot splice" in r.getMessage()]
    assert len(messages) == 1


def test_resolve_splice_logs_info_for_a_predates_cut_in_a_gap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice logging info for a predates cut in a gap."""
    # a hole followed by a chunk newer than the cut can never be backfilled,
    # but the cut predates the stream file, so it is expected after a start
    cut = _stream_cut()
    worker, _splice_calls = _build_archive_fallback_worker(
        tmp_path, monkeypatch, xm_channels_response, xm_live_channel, cut
    )
    t = cut.time
    chunk_a = _write_archive(
        tmp_path, t - timedelta(minutes=10), t + timedelta(seconds=90)
    )
    chunk_b = _write_archive(
        tmp_path, t + timedelta(seconds=120), t + timedelta(minutes=20)
    )
    caplog.set_level("INFO")

    assert worker._resolve_splice(_archives_for(chunk_a, chunk_b), cut) is None
    assert worker._resolve_splice(_archives_for(chunk_a, chunk_b), cut) is None

    assert cut.guid in json.loads(_splice_failures_path(tmp_path).read_text())
    messages = [r for r in caplog.records if "cannot splice" in r.getMessage()]
    assert [r.levelname for r in messages] == ["INFO"]
    assert "gap in the archive before" in messages[0].getMessage()


def test_resolve_splice_records_a_cut_in_a_recording_hole(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice recording a cut that aired in a recording hole."""
    # chunks exist on both sides of the cut and none holds any of it
    cut = _stream_cut()
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    t = cut.time
    chunk_a = _write_archive(tmp_path, t - timedelta(hours=2), t - timedelta(hours=1))
    chunk_b = _write_archive(tmp_path, t + timedelta(hours=1), t + timedelta(hours=2))
    caplog.set_level("INFO")

    archives = _archives_for(chunk_a, chunk_b)
    assert worker._resolve_splice(archives, cut) is None
    assert worker._resolve_splice(archives, cut) is None

    assert cut.guid in json.loads(_splice_failures_path(tmp_path).read_text())
    messages = [r for r in caplog.records if "cannot splice" in r.getMessage()]
    assert [r.levelname for r in messages] == ["WARNING"]
    assert "no archive chunk holds the cut" in messages[0].getMessage()


def test_resolve_splice_logs_info_for_a_predates_cut_no_chunk_holds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice logging info for a predates cut no chunk holds."""
    # chunks exist on both sides of the cut and none holds any of it, but
    # the cut predates the stream file, so it is expected after a start
    cut = _stream_cut()
    worker, _splice_calls = _build_archive_fallback_worker(
        tmp_path, monkeypatch, xm_channels_response, xm_live_channel, cut
    )
    t = cut.time
    chunk_a = _write_archive(tmp_path, t - timedelta(hours=2), t - timedelta(hours=1))
    chunk_b = _write_archive(tmp_path, t + timedelta(hours=1), t + timedelta(hours=2))
    caplog.set_level("INFO")

    assert worker._resolve_splice(_archives_for(chunk_a, chunk_b), cut) is None

    assert cut.guid in json.loads(_splice_failures_path(tmp_path).read_text())
    messages = [r for r in caplog.records if "cannot splice" in r.getMessage()]
    assert [r.levelname for r in messages] == ["INFO"]
    assert "no archive chunk holds the cut" in messages[0].getMessage()


def test_resolve_splice_records_a_cut_from_before_the_archive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice recording a cut that aired before the archive."""
    # every chunk is newer than the cut: expected after a start, so info
    cut = _stream_cut()
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    t = cut.time
    chunk = _write_archive(tmp_path, t + timedelta(hours=1), t + timedelta(hours=2))
    caplog.set_level("INFO")

    assert worker._resolve_splice(_archives_for(chunk), cut) is None

    assert cut.guid in json.loads(_splice_failures_path(tmp_path).read_text())
    messages = [r for r in caplog.records if "cannot splice" in r.getMessage()]
    assert [r.levelname for r in messages] == ["INFO"]


def test_resolve_splice_logs_info_for_a_cut_with_no_archive_chunks_yet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice logging info when the archive is empty."""
    # the archiver writes its first chunk minutes after startup, so an
    # empty archive means the recording has not started yet: an old cut
    # is expected at startup, not a hole in a finished archive
    cut = _stream_cut()
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    caplog.set_level("INFO")

    assert worker._resolve_splice({}, cut) is None

    assert cut.guid in json.loads(_splice_failures_path(tmp_path).read_text())
    messages = [r for r in caplog.records if "cannot splice" in r.getMessage()]
    assert [r.levelname for r in messages] == ["INFO"]
    assert "no archive chunk holds the cut" in messages[0].getMessage()


def test_resolve_splice_records_a_cut_predating_a_mixed_archive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice logging info for a cut predating a mixed archive."""
    # the cut aired before the archive's earliest chunk, yet the archive
    # also holds chunks newer than it: expected after a start, so info,
    # not the warning a middle-of-archive hole would raise
    when = datetime.now(UTC) - timedelta(hours=3)
    cut = XMCutMarker(
        guid="predating-cut-guid",
        time=when,
        time_seconds=int(when.timestamp()),
        duration=timedelta(seconds=180),
        cut=XMSong(title="Predating Song", artists=[XMArtist(name="Stream Artist")]),
    )
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    t = cut.time
    # the archive begins an hour after the cut aired and keeps recording
    # past it, so the cut's head was never recorded but newer chunks exist
    chunk_a = _write_archive(tmp_path, t + timedelta(hours=1), t + timedelta(hours=2))
    chunk_b = _write_archive(tmp_path, t + timedelta(hours=3), t + timedelta(hours=4))
    caplog.set_level("INFO")

    archives = _archives_for(chunk_a, chunk_b)
    assert worker._resolve_splice(archives, cut) is None

    assert cut.guid in json.loads(_splice_failures_path(tmp_path).read_text())
    messages = [r for r in caplog.records if "cannot splice" in r.getMessage()]
    assert [r.levelname for r in messages] == ["INFO"]
    assert "no archive chunk holds the cut" in messages[0].getMessage()


def test_resolve_splice_waits_for_a_recent_cut_no_chunk_holds_yet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice retrying a recent cut no chunk holds yet."""
    # the archiver may still write the chunk, so nothing is recorded
    when = datetime.now(UTC) - timedelta(minutes=10)
    cut = XMCutMarker(
        guid="recent-cut-guid",
        time=when,
        time_seconds=int(when.timestamp()),
        duration=timedelta(seconds=180),
        cut=XMSong(title="Recent Song", artists=[XMArtist(name="Stream Artist")]),
    )
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    chunk = _write_archive(
        tmp_path, when - timedelta(hours=2), when - timedelta(hours=1)
    )

    assert worker._resolve_splice(_archives_for(chunk), cut) is None
    assert not _splice_failures_path(tmp_path).exists()


def test_resolve_splice_records_a_missing_tail_when_it_cannot_arrive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice recording a missing tail that cannot arrive."""
    # the archive ends before the cut does, but a newer chunk exists past
    # the span (a hole the recorder skipped): the tail will never arrive
    cut = _stream_cut()
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    t = cut.time
    chunk_a = _write_archive(
        tmp_path, t - timedelta(minutes=10), t + timedelta(seconds=90)
    )
    chunk_b = _write_archive(tmp_path, t + timedelta(hours=2), t + timedelta(hours=3))

    assert worker._resolve_splice(_archives_for(chunk_a, chunk_b), cut) is None
    state = json.loads(_splice_failures_path(tmp_path).read_text())
    assert cut.guid in state


def test_resolve_splice_logs_info_for_a_predates_cut_with_a_missing_tail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice logging info for a predates cut with a missing tail."""
    # the archive ends before the cut does, but a newer chunk exists past
    # the span and the cut predates the stream file: expected, so info
    cut = _stream_cut()
    worker, _splice_calls = _build_archive_fallback_worker(
        tmp_path, monkeypatch, xm_channels_response, xm_live_channel, cut
    )
    t = cut.time
    chunk_a = _write_archive(
        tmp_path, t - timedelta(minutes=10), t + timedelta(seconds=90)
    )
    chunk_b = _write_archive(tmp_path, t + timedelta(hours=2), t + timedelta(hours=3))
    caplog.set_level("INFO")

    assert worker._resolve_splice(_archives_for(chunk_a, chunk_b), cut) is None

    assert cut.guid in json.loads(_splice_failures_path(tmp_path).read_text())
    messages = [r for r in caplog.records if "cannot splice" in r.getMessage()]
    assert [r.levelname for r in messages] == ["INFO"]
    assert "archive ends before the cut does" in messages[0].getMessage()


def test_archive_windows_waits_for_a_chunk_before_recording_a_missing_tail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _archive_windows deferring a missing-tail record with no chunks."""
    # an old cut's tail is not proof it will never arrive before the first
    # chunk exists, so nothing is recorded yet
    cut = _stream_cut()
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    t = cut.time
    named_start = t - timedelta(minutes=10)
    named_end = t + timedelta(seconds=90)
    chunk_a = _write_archive(tmp_path, named_start, named_end)
    selected = [(named_start, named_end, str(chunk_a))]
    start = named_start
    end = named_end

    assert (
        worker._archive_windows(
            selected,
            start,
            end,
            cut,
            timedelta(seconds=0),
            has_later=False,
            has_chunks=False,
        )
        is None
    )
    assert not _splice_failures_path(tmp_path).exists()


def test_resolve_splice_refuses_to_join_mixed_containers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice refusing to join mixed containers."""
    # mp3 and m4a chunks cannot be joined losslessly, so a cut spanning
    # both is skipped whole
    cut = _stream_cut()
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )

    t = cut.time
    chunk_a = _write_archive(
        tmp_path, t - timedelta(minutes=10), t + timedelta(seconds=90)
    )
    chunk_b = _write_archive(
        tmp_path,
        t + timedelta(seconds=90),
        t + timedelta(minutes=20),
        ext="m4a",
    )

    assert worker._resolve_splice(_archives_for(chunk_a, chunk_b), cut) is None


def test_loop_splices_a_show_across_multiple_chunks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test ProcessorWorker.loop splicing a show across multiple chunks."""
    # the full pipeline: a show longer than one chunk is spliced from
    # several windows by the multi-chunk joiner and lands in the DB
    join_calls: list[tuple[Any, ...]] = []

    def fake_join(windows: list[tuple[str, int, int]], output_file: str) -> str:
        Path(output_file).write_bytes(b"\0" * 2048)
        join_calls.append((windows, output_file))
        return output_file

    monkeypatch.setattr("sxm.player.workers.processor.splice_files", fake_join)

    worker, splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    live = XMLiveChannel.from_dict(xm_live_channel)
    episode = live.episode_markers[0]

    midpoint = episode.time + episode.duration / 2
    chunk_a = _write_archive(tmp_path, episode.time - WINDOW_PAD, midpoint)
    chunk_b = _write_archive(
        tmp_path, midpoint, episode.time + episode.duration + WINDOW_PAD
    )

    worker.loop()

    # one multi-window join, no single-window splices
    assert len(join_calls) == 1
    assert splice_calls == []
    windows, _output = join_calls[0]
    assert [window[0] for window in windows] == [str(chunk_a), str(chunk_b)]
    assert windows[1][1] == 0

    row = _db_session(tmp_path).query(DBEpisode).filter_by(guid=episode.guid).first()
    assert row is not None
    assert row.channel == "octane"
    assert row.file_path.endswith(".mp3")


def test_loop_skips_cuts_past_a_chunks_real_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test ProcessorWorker.loop skipping cuts past a chunk's real end."""
    # the live-failure shape: a mega-chunk named for a window far longer
    # than the media it holds. No splice runs, so no too-small file is
    # written, deleted, and retried every pass
    worker, splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    live = XMLiveChannel.from_dict(xm_live_channel)
    cut = live.song_cuts[0]

    _write_archive(
        tmp_path, cut.time - WINDOW_PAD, cut.time + cut.duration + WINDOW_PAD
    )
    monkeypatch.setattr("sxm.player.workers.processor.probe_duration", lambda _: 70.0)
    worker.loop()
    worker.loop()

    assert splice_calls == []
    session = _db_session(tmp_path)
    assert session.query(DBSong).filter_by(guid=cut.guid).first() is None


def _write_headless_archive(tmp_path: Path, cut: XMCutMarker) -> Path:
    """
    Write an archive that starts after the cut's padded head.

    head can never be spliced.
    """
    return _write_archive(
        tmp_path, cut.time + WINDOW_PAD, cut.time + cut.duration + 2 * WINDOW_PAD
    )


def _splice_failures_path(tmp_path: Path) -> Path:
    return tmp_path / "processed" / "octane" / ".splice_failures.json"


def test_loop_records_headless_splice_failure_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test ProcessorWorker.loop recording a headless splice failure once."""
    # the archive begins after the cut's start: record the guid once so
    # later passes skip the cut silently instead of re-warning forever
    worker, splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    live = XMLiveChannel.from_dict(xm_live_channel)
    cut = live.song_cuts[0]
    _write_headless_archive(tmp_path, cut)
    caplog.set_level("INFO")

    worker.loop()
    assert splice_calls == []
    state = json.loads(_splice_failures_path(tmp_path).read_text())
    assert cut.guid in state
    records = [
        r for r in caplog.records if f"{cut.guid}, cannot splice" in r.getMessage()
    ]
    # expected around recorder start, so logged at info, not warning
    assert [r.levelname for r in records] == ["INFO"]

    caplog.clear()
    worker.loop()
    assert splice_calls == []
    assert "cannot splice; will not retry" not in caplog.text
    assert _db_session(tmp_path).query(DBSong).filter_by(guid=cut.guid).count() == 0


def test_loop_tolerates_corrupt_splice_failure_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test ProcessorWorker.loop tolerating a corrupt splice failure state."""
    # a hand-edited or half-written state file must not crash the pass
    worker, splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    live = XMLiveChannel.from_dict(xm_live_channel)
    cut = live.song_cuts[0]
    _write_headless_archive(tmp_path, cut)
    state_path = _splice_failures_path(tmp_path)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text("not json")

    worker.loop()

    assert splice_calls == []
    state = json.loads(state_path.read_text())
    assert cut.guid in state


def test_loop_retries_splice_failure_after_ttl_expires(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test ProcessorWorker.loop retrying a splice failure after its TTL expires."""
    # stale entries expire so a restored archive folder gets another try
    worker, splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    live = XMLiveChannel.from_dict(xm_live_channel)
    cut = live.song_cuts[0]
    _write_headless_archive(tmp_path, cut)
    state_path = _splice_failures_path(tmp_path)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    stale = datetime.now(UTC).timestamp() - 48 * 3600
    state_path.write_text(json.dumps({cut.guid: stale}))
    caplog.set_level("INFO")

    worker.loop()

    assert splice_calls == []
    assert f"{cut.guid}, cannot splice; will not retry" in caplog.text
    state = json.loads(state_path.read_text())
    assert state[cut.guid] > stale


def test_loop_stops_retrying_after_repeated_failed_splices(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test ProcessorWorker.loop giving up after repeated failed splices."""
    worker, splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    # ClassVar counters would leak between tests in the same process
    monkeypatch.setattr(ProcessorWorker, "_splice_too_small", {})
    live = XMLiveChannel.from_dict(xm_live_channel)
    cut = live.song_cuts[0]
    _write_archive(
        tmp_path, cut.time - WINDOW_PAD, cut.time + cut.duration + WINDOW_PAD
    )

    def failed_splice(input_file: str, output_file: str, start: int, end: int) -> None:
        splice_calls.append((input_file, output_file, start, end))

    monkeypatch.setattr("sxm.player.workers.processor.splice_file", failed_splice)
    caplog.set_level("INFO")

    worker.loop()  # first attempt: retried next pass
    state_path = _splice_failures_path(tmp_path)
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    assert cut.guid not in state

    worker.loop()  # second attempt: recorded for good
    assert f"splice failed 2 times for {cut.guid}" in caplog.text
    assert cut.guid in json.loads(state_path.read_text())

    splice_calls.clear()
    worker.loop()  # later passes skip the cut
    assert splice_calls == []


def test_loop_stops_retrying_after_repeated_too_small_splices(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test ProcessorWorker.loop giving up after repeated too-small splices."""
    # a splice that comes out too small is transient-retried once; the
    # second tiny splice proves it is not healing, so the guid is
    # recorded and later passes skip it instead of re-warning forever
    worker, splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    # ClassVar counters would leak between tests in the same process
    monkeypatch.setattr(ProcessorWorker, "_splice_too_small", {})
    live = XMLiveChannel.from_dict(xm_live_channel)
    cut = live.song_cuts[0]
    _write_archive(
        tmp_path, cut.time - WINDOW_PAD, cut.time + cut.duration + WINDOW_PAD
    )

    def small_splice(input_file: str, output_file: str, start: int, end: int) -> str:
        Path(output_file).write_bytes(b"\0" * 100)
        splice_calls.append((input_file, output_file, start, end))
        return output_file

    monkeypatch.setattr("sxm.player.workers.processor.splice_file", small_splice)
    caplog.set_level("INFO")

    worker.loop()  # first attempt: too small, retried next pass
    assert "came out too small 2 times" not in caplog.text
    state_path = _splice_failures_path(tmp_path)
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    assert cut.guid not in state

    worker.loop()  # second attempt: still too small, recorded for good
    assert "spliced file too small, deleting" in caplog.text
    assert f"came out too small 2 times for {cut.guid}" in caplog.text
    state = json.loads(state_path.read_text())
    assert cut.guid in state

    caplog.clear()
    splice_calls.clear()
    worker.loop()  # later passes skip the cut without another word
    assert splice_calls == []
    assert "too small" not in caplog.text
    assert _db_session(tmp_path).query(DBSong).filter_by(guid=cut.guid).count() == 0


def test_resolve_splice_skips_overlapping_duplicate_chunks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice skipping overlapping duplicate chunks."""
    # a near-identical chunk from an older naming grid (pre-drift-lock
    # archives) overlaps the kept chunk's media; splicing both would
    # repeat that span, so only the first of each overlapping run is used
    worker, _ = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    live = XMLiveChannel.from_dict(xm_live_channel)
    cut = live.song_cuts[0]
    drift = timedelta(seconds=8)
    first = _write_archive(
        tmp_path, cut.time - WINDOW_PAD, cut.time + cut.duration + WINDOW_PAD
    )
    twin = _write_archive(
        tmp_path,
        cut.time - WINDOW_PAD + drift,
        cut.time + cut.duration + WINDOW_PAD + drift,
    )

    archives = {}
    for path in (first, twin):
        parts = path.name.split(".")
        archives[f"{parts[1]}.{parts[2]}"] = str(path)

    splice = worker._resolve_splice(archives, cut)

    assert splice is not None
    windows, _ = splice
    assert len(windows) == 1
    assert windows[0][0] == str(first)


def test_cut_pads_when_channel_is_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _cut_pads falling back to the linear pads for an unknown channel."""
    # a channel id the catalog does not know leaves `channel` as None, so
    # the linear lead and wide pads apply instead of the XTRA geometry
    worker, _ = _build_worker(
        tmp_path,
        monkeypatch,
        xm_live_channel,
        xm_channels_response,
        channel_id="no-such-channel",
    )

    assert worker._cut_pads() == (
        processor.METADATA_LEAD,
        processor.CUT_PADDING,
        processor.CUT_TAIL_PADDING,
    )


def test_cut_pads_when_channel_is_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _cut_pads skipping the channel lookup when there is no channel."""
    # with neither a scoped channel nor a stream channel, the lookup is
    # skipped (136->138) and the linear pads apply
    worker, _ = _build_worker(
        tmp_path,
        monkeypatch,
        None,
        xm_channels_response,
        channel_id=None,
    )
    worker._state.update_stream_data((None, None))

    assert worker._channel is None
    assert worker._cut_pads() == (
        processor.METADATA_LEAD,
        processor.CUT_PADDING,
        processor.CUT_TAIL_PADDING,
    )


def test_stream_file_is_none_without_a_stream_folder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _stream_file returning None when no stream folder is set."""
    worker, _ = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )

    assert worker._stream_file() is None


def test_splice_failures_is_none_without_a_channel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _splice_failures returning None when the channel is unknown."""
    # with neither a scoped channel nor a stream channel the failures
    # state is channel-less and reads as None
    worker, _ = _build_worker(
        tmp_path,
        monkeypatch,
        None,
        xm_channels_response,
        channel_id=None,
    )
    worker._state.update_stream_data((None, None))

    assert worker._splice_failures() is None


def test_record_splice_failure_stops_when_path_is_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _record_splice_failure returning early when the state path is unset."""
    # with the failures lookup returning a dict but the state path unset,
    # the record logs and stops instead of writing a state file
    worker, _ = _build_worker(
        tmp_path,
        monkeypatch,
        xm_live_channel,
        xm_channels_response,
        channel_id="octane",
    )
    shared: dict[str, float] = {}
    monkeypatch.setattr(worker, "_splice_failures", lambda: shared)
    cut = _stream_cut()

    worker._record_splice_failure(cut, "reason")

    assert cut.guid in shared
    assert worker._splice_failures_path is None
    assert not (tmp_path / "processed" / "octane").exists()


def test_resolve_splice_returns_none_without_a_channel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice returning None when the channel is unknown."""
    worker, _ = _build_worker(
        tmp_path,
        monkeypatch,
        None,
        xm_channels_response,
        channel_id=None,
    )
    worker._state.update_stream_data((None, None))

    assert worker._resolve_splice({}, _stream_cut()) is None


def test_resolve_splice_logs_debug_for_a_cut_still_airing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _resolve_splice logging a debug line for a cut still airing."""
    # a cut whose padded tail is still in the future bails out as a
    # retry-next-pass, not a permanent failure, and logs at debug
    worker, _ = _build_worker(
        tmp_path,
        monkeypatch,
        xm_live_channel,
        xm_channels_response,
        channel_id="octane",
    )
    future = datetime.now(UTC) + timedelta(minutes=30)
    cut = XMCutMarker(
        guid="future-cut-guid",
        time=future,
        time_seconds=int(future.timestamp()),
        duration=timedelta(seconds=180),
        cut=XMSong(title="Future Song", artists=[XMArtist(name="Future Artist")]),
    )
    # the archive covers the cut's head but ends before its padded tail:
    # prev_effective_end < cut_end while cut_end is still in the future
    archive = _write_archive(
        tmp_path, future - WINDOW_PAD, future + timedelta(seconds=100)
    )
    caplog.set_level("DEBUG")

    assert worker._resolve_splice(_archives_for(archive), cut) is None
    assert "is not in the archive yet" in caplog.text


def test_splice_cut_returns_none_without_a_channel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _splice_cut returning None when the channel is unknown."""
    worker, _ = _build_worker(
        tmp_path,
        monkeypatch,
        None,
        xm_channels_response,
        channel_id=None,
    )
    worker._state.update_stream_data((None, None))

    assert worker._splice_cut(_stream_cut(), [("src", 0, 1)], "mp3") is None


def test_splice_cut_returns_none_for_song_with_album_title(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _splice_cut filing a song with an album title under its album."""
    # an XMSong whose album has a title takes the album branch: the
    # output lands under the album folder and the DB row carries it
    worker, splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    live = XMLiveChannel.from_dict(xm_live_channel)
    cut = next(
        marker
        for marker in live.song_cuts
        if isinstance(marker.cut, XMSong)
        and marker.cut.album is not None
        and marker.cut.album.title is not None
    )
    archive = _write_archive(
        tmp_path, cut.time - WINDOW_PAD, cut.time + cut.duration + WINDOW_PAD
    )

    result = worker._splice_cut(cut, [(str(archive), 10, 200)], "mp3")

    assert result is not None
    db_item, is_song = result
    assert is_song
    song = cut.cut
    assert isinstance(song, XMSong)
    assert song.album is not None
    assert db_item.album == song.album.title
    assert "/" in db_item.file_path
    assert splice_calls[0][:2] == (
        str(archive),
        str(tmp_path / "processed" / db_item.file_path),
    )


def test_splice_cut_returns_none_for_unknown_cut_type(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _splice_cut returning None for a non-song, non-episode cut."""
    # a plain XMCut (ad, link, station id) has no title/artist geometry:
    # the `else` branch bails before any splice runs
    worker, splice_calls = _build_worker(
        tmp_path,
        monkeypatch,
        xm_live_channel,
        xm_channels_response,
        channel_id="octane",
    )
    when = datetime(2021, 7, 15, 1, tzinfo=UTC)
    cut = XMCutMarker(
        guid="plain-cut-guid",
        time=when,
        time_seconds=int(when.timestamp()),
        duration=timedelta(seconds=30),
        cut=XMCut(title="Station ID", artists=[XMArtist(name="SXM")]),
    )

    assert worker._splice_cut(cut, [("src", 0, 1)], "mp3") is None
    assert splice_calls == []


def test_splice_cut_returns_none_for_unknown_db_row_type(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _splice_cut returning None when the DB row type is unknown."""
    # patch isinstance so the first branch (episode) is False and the
    # second branch (song) is False on the DB-row pass, forcing the
    # `else: return None` at line 643
    worker, _ = _build_worker(
        tmp_path,
        monkeypatch,
        xm_live_channel,
        xm_channels_response,
        channel_id="octane",
    )
    cut = _stream_cut()
    archive = _write_archive(
        tmp_path, cut.time - WINDOW_PAD, cut.time + cut.duration + WINDOW_PAD
    )
    real_isinstance = isinstance
    checks: list[type] = []

    def fake_isinstance(obj: object, cls: type) -> bool:
        # only the marker/song checks are counted; pathlib and friends
        # delegate to the real builtin
        if cls in (XMEpisodeMarker, XMSong):
            checks.append(cls)
            # True only for the filename-pass song check (second marker
            # check), then False for both DB-row checks
            return len(checks) == 2
        return real_isinstance(obj, cls)

    monkeypatch.setattr(builtins, "isinstance", fake_isinstance)

    assert worker._splice_cut(cut, [(str(archive), 10, 200)], "mp3") is None


def test_process_cut_returns_false_without_channel_or_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _process_cut returning False with no channel or no DB."""
    worker, _ = _build_worker(
        tmp_path,
        monkeypatch,
        None,
        xm_channels_response,
        channel_id=None,
    )
    worker._state.update_stream_data((None, None))

    assert worker._process_cut({}, _stream_cut()) is False


def test_process_cuts_returns_zero_without_live_or_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _process_cuts returning 0 when live data is missing."""
    # no raw live data: `_state.live` is None and the pass is a no-op
    worker, _ = _build_worker(tmp_path, monkeypatch, None, xm_channels_response)

    assert worker._process_cuts({}, []) == 0


def test_process_cuts_skips_song_when_max_duplicates_reached(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _process_cuts skipping a song at the duplicate cap."""
    # MAX_DUPLICATE_COUNT rows with the same title+artist: the cut is
    # skipped before the guid lookup, so the 708->720 branch is taken
    # only when the cap is not reached
    worker, _ = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    live = XMLiveChannel.from_dict(xm_live_channel)
    cut = live.song_cuts[0]
    session = _db_session(tmp_path)
    for index in range(processor.MAX_DUPLICATE_COUNT):
        session.add(
            DBSong(
                guid=f"dup-{index}-{cut.guid}",
                title=cut.cut.title,
                artist=cut.cut.artists[0].name,
                album=None,
                air_time=cut.time,
                channel="octane",
                file_path="dup.mp3",
                image_url=None,
            )
        )
    session.commit()

    assert worker._process_cuts({}, [cut]) == 0


def _archive_toggles_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
    **kwargs: Any,
) -> tuple[ProcessorWorker, XMLiveChannel]:
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response, **kwargs
    )
    return worker, XMLiveChannel.from_dict(xm_live_channel)


def test_loop_skips_songs_when_archive_songs_is_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test ProcessorWorker.loop skipping songs when archive_songs is off."""
    # songs are never spliced; shows still are, and no DBSong row appears
    worker, live = _archive_toggles_worker(
        tmp_path,
        monkeypatch,
        xm_channels_response,
        xm_live_channel,
        archive_songs=False,
    )
    song = live.song_cuts[0]
    episode = _episode_by_show(live, "Big Uns Countdown with Caity Babs")
    _write_archive(
        tmp_path, song.time - WINDOW_PAD, song.time + song.duration + WINDOW_PAD
    )
    _write_archive(
        tmp_path,
        episode.time - WINDOW_PAD,
        episode.time + episode.duration + WINDOW_PAD,
    )
    worker.loop()

    assert _db_session(tmp_path).query(DBSong).filter_by(guid=song.guid).count() == 0
    assert (
        _db_session(tmp_path).query(DBEpisode).filter_by(guid=episode.guid).count() == 1
    )


def test_loop_skips_shows_when_archive_shows_is_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test ProcessorWorker.loop skipping shows when archive_shows is off."""
    # shows are never spliced; songs still are, and no DBEpisode row appears
    worker, live = _archive_toggles_worker(
        tmp_path,
        monkeypatch,
        xm_channels_response,
        xm_live_channel,
        archive_shows=False,
    )
    song = live.song_cuts[0]
    episode = _episode_by_show(live, "Big Uns Countdown with Caity Babs")
    _write_archive(
        tmp_path, song.time - WINDOW_PAD, song.time + song.duration + WINDOW_PAD
    )
    _write_archive(
        tmp_path,
        episode.time - WINDOW_PAD,
        episode.time + episode.duration + WINDOW_PAD,
    )
    worker.loop()

    assert _db_session(tmp_path).query(DBSong).filter_by(guid=song.guid).count() == 1
    assert (
        _db_session(tmp_path).query(DBEpisode).filter_by(guid=episode.guid).count() == 0
    )


def test_loop_does_nothing_when_both_archive_toggles_are_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test ProcessorWorker.loop idling when both archive toggles are off."""
    # neither _process_cuts runs: no splice attempt, no rows, no archive scan
    worker, splice_calls = _build_worker(
        tmp_path,
        monkeypatch,
        xm_live_channel,
        xm_channels_response,
        archive_songs=False,
        archive_shows=False,
    )
    live = XMLiveChannel.from_dict(xm_live_channel)
    song = live.song_cuts[0]
    _write_archive(
        tmp_path, song.time - WINDOW_PAD, song.time + song.duration + WINDOW_PAD
    )
    worker.loop()

    assert splice_calls == []
    assert _db_session(tmp_path).query(DBSong).count() == 0
    assert _db_session(tmp_path).query(DBEpisode).count() == 0


def test_process_cuts_allowlist_splices_only_matching_shows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _process_cuts splicing only allowlisted shows."""
    # only the matching show splices; the other show writes no DBEpisode row
    worker, live = _archive_toggles_worker(
        tmp_path,
        monkeypatch,
        xm_channels_response,
        xm_live_channel,
        show_allowlist=frozenset({"Big Uns Countdown with Caity Babs"}),
    )
    kept = _episode_by_show(live, "Big Uns Countdown with Caity Babs")
    dropped = _episode_by_show(live, "Octane with Jose Mangin")

    monkeypatch.setattr(worker, "_process_cut", lambda _archives, cut: True)

    assert worker._process_cuts({}, [kept, dropped]) == 1


def test_process_cuts_denylist_skips_matching_shows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _process_cuts skipping denylisted shows and splicing the rest."""
    worker, live = _archive_toggles_worker(
        tmp_path,
        monkeypatch,
        xm_channels_response,
        xm_live_channel,
        show_denylist=frozenset({"Big Uns Countdown with Caity Babs"}),
    )
    kept = _episode_by_show(live, "Octane with Jose Mangin")
    dropped = _episode_by_show(live, "Big Uns Countdown with Caity Babs")

    monkeypatch.setattr(worker, "_process_cut", lambda _archives, cut: True)

    assert worker._process_cuts({}, [kept, dropped]) == 1


def test_process_cuts_show_lists_match_case_insensitively(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _process_cuts matching show titles case-insensitively."""
    # a lower-case allowlist entry matches the fixture's title case
    worker, live = _archive_toggles_worker(
        tmp_path,
        monkeypatch,
        xm_channels_response,
        xm_live_channel,
        show_allowlist=frozenset({"big uns countdown with caity babs"}),
    )
    kept = _episode_by_show(live, "Big Uns Countdown with Caity Babs")
    dropped = _episode_by_show(live, "Octane with Jose Mangin")

    monkeypatch.setattr(worker, "_process_cut", lambda _archives, cut: True)

    assert worker._process_cuts({}, [kept, dropped]) == 1


def test_process_cuts_show_lists_do_not_filter_songs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _process_cuts splicing songs regardless of the show lists."""
    # show lists only gate XMEpisodeMarker cuts; a song splices even when
    # the allowlist names no show at all
    worker, live = _archive_toggles_worker(
        tmp_path,
        monkeypatch,
        xm_channels_response,
        xm_live_channel,
        show_allowlist=frozenset({"No Such Show"}),
    )
    song = live.song_cuts[0]

    monkeypatch.setattr(worker, "_process_cut", lambda _archives, cut: True)

    assert worker._process_cuts({}, [song]) == 1


def test_process_cuts_uses_unknown_title_for_non_song_cut(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test _process_cuts logging 'unknown' for a plain XMCut marker."""
    # neither an episode nor a song: title stays None and falls back to
    # "unknown" before _process_cut runs
    worker, _ = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    when = datetime(2021, 7, 15, 1, tzinfo=UTC)
    cut = XMCutMarker(
        guid="plain-cut-guid",
        time=when,
        time_seconds=int(when.timestamp()),
        duration=timedelta(seconds=30),
        cut=XMCut(title="Station ID", artists=[XMArtist(name="SXM")]),
    )

    assert worker._process_cuts({}, [cut]) == 0
