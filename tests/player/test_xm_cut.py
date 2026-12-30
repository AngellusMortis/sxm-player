"""Tests for embedding XM Cut metadata into spliced files."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path  # noqa: TC003  (used at runtime for Path(path))

import av
import pytest
from av.audio.stream import AudioStream

from sxm.models import (
    XMAlbum,
    XMArtist,
    XMCutMarker,
    XMEpisode,
    XMEpisodeMarker,
    XMShow,
    XMSong,
)
from sxm.player.xm_cut import embed_xm_cut, read_xm_cut


def _song_cut() -> XMCutMarker:
    """Build a synthetic song cut with a stable air time and duration."""
    when = datetime(2026, 1, 2, 3, tzinfo=UTC)
    return XMCutMarker(
        guid="song-guid",
        time=when,
        time_seconds=int(when.timestamp()),
        duration=timedelta(seconds=180),
        cut=XMSong(
            title="Test Song",
            artists=[XMArtist(name="Test Artist")],
            album=XMAlbum(title="Test Album", arts=[]),
        ),
    )


def _episode_cut() -> XMEpisodeMarker:
    """Build a synthetic episode marker with a stable air time."""
    when = datetime(2026, 1, 2, 3, tzinfo=UTC)
    return XMEpisodeMarker(
        guid="episode-guid",
        time=when,
        time_seconds=int(when.timestamp()),
        duration=timedelta(seconds=180),
        episode=XMEpisode(
            guid="episode-1",
            title="Test Episode",
            show=XMShow(guid="show-1", title="Test Show", arts=[]),
        ),
    )


def _write_audio(path: Path, codec: str, container: str) -> Path:
    """Write one silent audio frame to `path` with PyAV."""
    with av.open(str(path), "w", format=container) as out:
        stream = out.add_stream(codec, rate=44100)
        assert isinstance(stream, AudioStream)
        stream.cctx.bit_rate = 128_000
        frame = av.AudioFrame(format="s16", layout="stereo", samples=1024)
        frame.pts = 0
        frame.sample_rate = 44100
        frame.planes[0].update(b"\x00" * 4096)
        for packet in stream.encode(frame):
            out.mux(packet)
        for packet in stream.drain():
            out.mux(packet)
    return path


@pytest.fixture(name="m4a_file")
def m4a_file_fixture(tmp_path: Path) -> Path:
    """Provide a real `.m4a` file for embed tests."""
    return _write_audio(tmp_path / "song.m4a", "aac", "ipod")


@pytest.fixture(name="mp3_file")
def mp3_file_fixture(tmp_path: Path) -> Path:
    """Provide a real `.mp3` file for embed tests."""
    return _write_audio(tmp_path / "song.mp3", "libmp3lame", "mp3")


@pytest.fixture(name="aac_file")
def aac_file_fixture(tmp_path: Path) -> Path:
    """Provide a real `.aac` (ADTS) file for embed tests."""
    return _write_audio(tmp_path / "stream.aac", "aac", "adts")


def test_embed_xm_cut_round_trips_m4a(m4a_file: Path) -> None:
    """Test embed_xm_cut round-trips a song cut through an .m4a file."""
    cut = _song_cut()
    embed_xm_cut(m4a_file, cut)
    assert read_xm_cut(m4a_file) == cut.model_dump(mode="json")


def test_embed_xm_cut_round_trips_mp3(mp3_file: Path) -> None:
    """Test embed_xm_cut round-trips a song cut through an .mp3 file."""
    cut = _song_cut()
    embed_xm_cut(mp3_file, cut)
    assert read_xm_cut(mp3_file) == cut.model_dump(mode="json")


def test_embed_xm_cut_round_trips_episode(m4a_file: Path) -> None:
    """Test embed_xm_cut round-trips an episode marker through an .m4a file."""
    cut = _episode_cut()
    embed_xm_cut(m4a_file, cut)
    assert read_xm_cut(m4a_file) == cut.model_dump(mode="json")


def test_embed_xm_cut_overwrites_not_duplicates(m4a_file: Path) -> None:
    """Test a second embed overwrites the first instead of duplicating it."""
    first = _song_cut()
    second = _song_cut()
    second.guid = "second-guid"
    embed_xm_cut(m4a_file, first)
    embed_xm_cut(m4a_file, second)
    assert read_xm_cut(m4a_file) == second.model_dump(mode="json")


def test_embed_xm_cut_aac_is_a_no_op(aac_file: Path) -> None:
    """Test embed_xm_cut leaves an .aac file unchanged and readable."""
    before = aac_file.read_bytes()
    embed_xm_cut(aac_file, _song_cut())
    assert aac_file.read_bytes() == before
    assert read_xm_cut(aac_file) is None


def test_read_xm_cut_miss_returns_none(m4a_file: Path) -> None:
    """Test read_xm_cut returns None for a file with no embed."""
    assert read_xm_cut(m4a_file) is None


def test_embed_xm_cut_bad_file_does_not_raise(tmp_path: Path) -> None:
    """Test embed_xm_cut swallows a tag-write error on a bogus file."""
    path = tmp_path / "bogus.m4a"
    path.write_bytes(b"not an mp4")
    embed_xm_cut(path, _song_cut())
    assert read_xm_cut(path) is None
