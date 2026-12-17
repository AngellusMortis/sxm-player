import copy
from datetime import timedelta
from multiprocessing import Event
from pathlib import Path
from typing import List, Optional, Tuple

from sxm.models import XMEpisodeMarker, XMLiveChannel

from sxm_player.models import DBEpisode, DBSong
from sxm_player.queue import Queue
from sxm_player.utils import create_fs_datetime, init_db
from sxm_player.workers.processor import CUT_PADDING, ProcessorWorker

# slack around a cut inside its archive window; large enough for the cut
# plus its pad, small enough to exclude the fixture's neighboring cuts
WINDOW_PAD = CUT_PADDING * 3

SpliceCalls = List[Tuple[str, str, int, int]]


def _build_worker(
    tmp_path: Path, monkeypatch, module: Optional[dict], channels: List[dict]
) -> Tuple[ProcessorWorker, SpliceCalls]:
    """In-process `ProcessorWorker` driven through `loop()` with the
    ffmpeg splice replaced by a synthetic-byte writer whose calls are
    recorded for the tests to inspect."""

    splice_calls: SpliceCalls = []

    def fake_splice(input_file: str, output_file: str, start: int, end: int) -> str:
        Path(output_file).write_bytes(b"\0" * 2048)
        splice_calls.append((input_file, output_file, start, end))
        return output_file

    monkeypatch.setattr("sxm_player.workers.processor.splice_file", fake_splice)

    worker = ProcessorWorker(
        processed_folder=str(tmp_path / "processed"),
        archive_folder=str(tmp_path / "archive"),
        reset_songs=True,
        hls_stream_queue=Queue(),
        stream_data=("octane", "http://localhost:9999/stream.m3u8"),
        channels=channels,
        raw_live_data=(None, None, module, None),
        startup_event=Event(),
        shutdown_event=Event(),
        local_shutdown_event=Event(),
        event_queue=Queue(),
        name="processor",
    )
    return worker, splice_calls


def _write_archive(tmp_path: Path, start, end) -> Path:
    """One archive segment; content is irrelevant because the ffmpeg
    splice is patched out in these tests."""

    folder = tmp_path / "archive" / "octane"
    folder.mkdir(parents=True, exist_ok=True)
    name = f"octane.{create_fs_datetime(start)}.{create_fs_datetime(end)}.mp3"
    path = folder / name
    path.write_bytes(b"a" * 4096)
    return path


def _cut_marker_dicts(module: dict) -> List[dict]:
    for marker_list in module["moduleResponse"]["liveChannelData"]["markerLists"]:
        if marker_list["layer"] == "cut":
            return marker_list["markers"]
    return []


def _with_song_markers(module: dict, markers: List[dict]) -> dict:
    """Module copy with the cut layer reduced to `markers`, so a test can
    splice a synthetic marker into otherwise-real fixture data."""

    data = copy.deepcopy(module)
    for marker_list in data["moduleResponse"]["liveChannelData"]["markerLists"]:
        if marker_list["layer"] == "cut":
            marker_list["markers"] = markers
    return data


def _song_marker(module: dict) -> dict:
    return next(
        marker
        for marker in _cut_marker_dicts(module)
        if marker.get("cut", {}).get("cutContentType") == "Song"
    )


def _episode_by_show(live: XMLiveChannel, show_title: str) -> XMEpisodeMarker:
    return next(
        marker
        for marker in live.episode_markers
        if marker.episode.show.long_title == show_title
    )


def _with_episode_arts(module: dict, show_title: str, arts: List[dict]) -> dict:
    """Module copy with the named show's episode art replaced, so a test
    controls the art lineup the episode thumbnail picker walks."""

    data = copy.deepcopy(module)
    for marker_list in data["moduleResponse"]["liveChannelData"]["markerLists"]:
        if marker_list["layer"] != "episode":
            continue
        for marker in marker_list["markers"]:
            if marker["episode"]["show"]["longTitle"] == show_title:
                marker["episode"]["show"]["creativeArts"] = arts
                return data
    raise AssertionError(f"no episode for show {show_title}")


def _art(name: str, height: Optional[int], width: Optional[int]) -> dict:
    """Creative-art dict shaped like the SXM API returns it, with the
    dimensions left out when unknown."""

    art: dict = {
        "name": name,
        "type": "IMAGE",
        "url": f"https://example.invalid/{name.replace(' ', '-')}",
    }
    if height is not None and width is not None:
        art["height"] = height
        art["width"] = width
    return art


def _db_session(tmp_path: Path):
    # cleanup would drop rows pointing at files the tests never wrote
    return init_db(str(tmp_path / "processed"), cleanup=False)


def test_loop_splices_song_into_processed_tree(
    tmp_path, monkeypatch, xm_channels_response, xm_live_channel
):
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
        / "Avoid"
        / "Burner"
        / f"HostAge At A BeAch House PArty.{cut.guid}.mp3"
    )
    assert expected.is_file()

    session = _db_session(tmp_path)
    song = session.query(DBSong).filter_by(guid=cut.guid).first()
    assert song is not None
    assert song.title == "HostAge At A BeAch House PArty"
    assert song.artist == "Avoid"
    assert song.album == "Burner"
    assert song.channel == "octane"
    assert song.file_path == str(expected)

    # splice offsets: cut start + pad measured from the archive's start;
    # the archive filename truncates to whole seconds, hence the .945 of
    # the cut's timestamp surviving into the offsets
    assert splice_calls[0][:2] == (str(archive), str(expected))
    assert splice_calls[0][2] == 80
    assert splice_calls[0][3] == 337

    # a second pass over the same archive finds the DB row and skips it
    worker.loop()
    assert len(splice_calls) == 1
    assert _db_session(tmp_path).query(DBSong).filter_by(guid=cut.guid).count() == 1


def test_loop_filters_unfriendly_characters_out_of_song_paths(
    tmp_path, monkeypatch, xm_channels_response, xm_live_channel
):
    marker = copy.deepcopy(_song_marker(xm_live_channel))
    marker["cut"]["title"] = "Bad (Song) @Home"
    marker["cut"]["artists"][0]["name"] = "P.O.D."
    marker["cut"].pop("album", None)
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
        / f"Bad Song Home.{cut.guid}.mp3"
    )
    assert expected.is_file()

    song = _db_session(tmp_path).query(DBSong).filter_by(guid=cut.guid).first()
    assert song is not None
    assert song.album is None


def test_loop_skips_zero_duration_cuts(
    tmp_path, monkeypatch, xm_channels_response, xm_live_channel
):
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
    tmp_path, monkeypatch, xm_channels_response, xm_live_channel
):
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
    tmp_path, monkeypatch, xm_channels_response, xm_live_channel
):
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
    for i in range(3):
        session.add(
            DBSong(
                guid=f"seed-{i}",
                title="HostAge At A BeAch House PArty",
                artist="Avoid",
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
        _db_session(tmp_path)
        .query(DBSong)
        .filter_by(title="HostAge At A BeAch House PArty")
        .count()
        == 3
    )


def test_loop_splices_episode_into_processed_tree(
    tmp_path, monkeypatch, xm_channels_response, xm_live_channel
):
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    episode = XMLiveChannel.from_dict(xm_live_channel).episode_markers[0]

    _write_archive(
        tmp_path,
        episode.time - WINDOW_PAD,
        episode.time + timedelta(seconds=21600) + WINDOW_PAD,
    )
    worker.loop()

    expected = (
        tmp_path
        / "processed"
        / "octane"
        / "shows"
        / "Octane with Caity Babs"
        / (
            f"Octane with Caity Babs.{episode.time.strftime('%Y-%m-%d-%H.%M')}"
            f".{episode.guid}.mp3"
        )
    )
    assert expected.is_file()

    row = _db_session(tmp_path).query(DBEpisode).filter_by(guid=episode.guid).first()
    assert row is not None
    assert row.title == "Octane with Caity Babs"
    assert row.show == "Octane with Caity Babs"
    # sqlite drops the timezone when storing the air time
    assert row.air_time == episode.time.replace(tzinfo=None)
    assert row.channel == "octane"
    assert row.file_path == str(expected)
    # the show ships no creative art, so there is no thumbnail to store
    assert row.image_url is None


def test_loop_writes_show_logo_on_dark_as_episode_thumbnail(
    tmp_path, monkeypatch, xm_channels_response, xm_live_channel
):
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, xm_live_channel, xm_channels_response
    )
    episode = _episode_by_show(
        XMLiveChannel.from_dict(xm_live_channel), "Big Uns Countdown"
    )

    _write_archive(
        tmp_path,
        episode.time - WINDOW_PAD,
        episode.time + episode.duration + WINDOW_PAD,
    )
    worker.loop()

    row = _db_session(tmp_path).query(DBEpisode).filter_by(guid=episode.guid).first()
    assert row is not None
    # the show ships several square 150px logos (on dark, on light,
    # white); the on-dark one is the stored thumbnail
    assert row.image_url == (
        "http://pri.art.prod.streaming.siriusxm.com/images/chan/ff/"
        "370868-47a2-f1f3-2048-77741d089dd3.png"
    )


def test_loop_prefers_show_logo_on_dark_over_plain_image(
    tmp_path, monkeypatch, xm_channels_response, xm_live_channel
):
    module = _with_episode_arts(
        xm_live_channel,
        "Big Uns Countdown",
        [_art("image", 160, 160), _art("show logo on dark", 160, 160)],
    )
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, module, xm_channels_response
    )
    episode = _episode_by_show(XMLiveChannel.from_dict(module), "Big Uns Countdown")

    _write_archive(
        tmp_path,
        episode.time - WINDOW_PAD,
        episode.time + episode.duration + WINDOW_PAD,
    )
    worker.loop()

    row = _db_session(tmp_path).query(DBEpisode).filter_by(guid=episode.guid).first()
    assert row is not None
    # between two qualifying square thumbnails, the show logo on dark
    # wins over the plain image regardless of order
    assert row.image_url == "https://example.invalid/show-logo-on-dark"


def test_loop_falls_back_to_plain_image_thumbnail(
    tmp_path, monkeypatch, xm_channels_response, xm_live_channel
):
    module = _with_episode_arts(
        xm_live_channel, "Big Uns Countdown", [_art("image", 120, 120)]
    )
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, module, xm_channels_response
    )
    episode = _episode_by_show(XMLiveChannel.from_dict(module), "Big Uns Countdown")

    _write_archive(
        tmp_path,
        episode.time - WINDOW_PAD,
        episode.time + episode.duration + WINDOW_PAD,
    )
    worker.loop()

    row = _db_session(tmp_path).query(DBEpisode).filter_by(guid=episode.guid).first()
    assert row is not None
    # with no logo on dark in the lineup, the plain image is the thumbnail
    assert row.image_url == "https://example.invalid/image"


def test_loop_stores_no_episode_thumbnail_without_qualifying_art(
    tmp_path, monkeypatch, xm_channels_response, xm_live_channel
):
    module = _with_episode_arts(
        xm_live_channel,
        "Big Uns Countdown",
        [
            _art("show logo on dark", 100, 100),
            _art("image", 200, 200),
            _art("image", 120, 160),
            _art("image", None, None),
            {"name": "image", "type": "LOGO", "url": "https://example.invalid/logo"},
        ],
    )
    worker, _splice_calls = _build_worker(
        tmp_path, monkeypatch, module, xm_channels_response
    )
    episode = _episode_by_show(XMLiveChannel.from_dict(module), "Big Uns Countdown")

    _write_archive(
        tmp_path,
        episode.time - WINDOW_PAD,
        episode.time + episode.duration + WINDOW_PAD,
    )
    worker.loop()

    row = _db_session(tmp_path).query(DBEpisode).filter_by(guid=episode.guid).first()
    assert row is not None
    # thumbnails must be image art, square, and strictly inside 100-200
    # px; the non-image art is dropped before the picker even runs
    assert row.image_url is None


def test_loop_without_live_data_is_a_no_op(tmp_path, monkeypatch, xm_channels_response):
    worker, splice_calls = _build_worker(
        tmp_path, monkeypatch, None, xm_channels_response
    )

    worker.loop()

    assert splice_calls == []
    assert not (tmp_path / "archive" / "octane").exists()
    assert _db_session(tmp_path).query(DBSong).count() == 0
    assert _db_session(tmp_path).query(DBEpisode).count() == 0
