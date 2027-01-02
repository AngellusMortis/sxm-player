"""Tests for the song database operations in `sxm.player.db`."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, cast

from sxm.player.db import _all_missing, init_db, merge_db, search_db
from sxm.player.models import DBEpisode, DBSong

if TYPE_CHECKING:
    from sxm.api.storage import StorageBackend


def _seed(processed: Path, rows: list[DBSong | DBEpisode]) -> None:
    """Create a database at `processed` holding `rows`."""
    session = init_db(str(processed), cleanup=False)
    for row in rows:
        session.add(row)
    session.commit()
    session.close()


def _song(
    guid: str,
    *,
    title: str = "",
    artist: str = "",
    album: str | None = None,
    channel: str = "octane",
    air_time: datetime | None = None,
    file_path: str = "",
) -> DBSong:
    """Build a DBSong row, defaulting fields to the guid."""
    return DBSong(
        guid=guid,
        title=title or guid,
        artist=artist or guid,
        album=album,
        channel=channel,
        air_time=air_time or datetime(2019, 5, 13, 13, 0, 0),
        file_path=file_path or str(Path("octane") / f"{guid}.mp3"),
    )


def _episode(
    guid: str,
    *,
    title: str = "",
    show: str = "",
    channel: str = "octane",
    air_time: datetime | None = None,
    file_path: str = "",
) -> DBEpisode:
    """Build a DBEpisode row, defaulting fields to the guid."""
    return DBEpisode(
        guid=guid,
        title=title or guid,
        show=show or guid,
        channel=channel,
        air_time=air_time or datetime(2019, 5, 13, 13, 0, 0),
        file_path=file_path or str(Path("octane") / f"{guid}.mp3"),
    )


def test_search_db_matches_case_insensitively_across_tables(tmp_path: Path) -> None:
    """Test search_db matching both tables case-insensitively."""
    processed = tmp_path / "processed"
    _seed(
        processed,
        [
            _song(
                "song-1", title="Song One", artist="The Artist", album="Greatest Hits"
            ),
            _episode("episode-1", title="Show One", show="The Daily Show"),
            _song("song-2", title="Other Song", artist="Someone Else"),
        ],
    )

    results = search_db(str(processed), "artist")
    assert [result["guid"] for result in results] == ["song-1"]

    results = search_db(str(processed), "show")
    assert [result["guid"] for result in results] == ["episode-1"]

    results = search_db(str(processed), "song")
    assert {result["guid"] for result in results} == {"song-1", "song-2"}


def test_search_db_matches_exact_guid(tmp_path: Path) -> None:
    """Test search_db matching an exact guid only."""
    processed = tmp_path / "processed"
    _seed(
        processed,
        [
            _song("song-1", title="Untitled", artist="Unknown"),
            _song("song-12", title="Other", artist="Unknown"),
        ],
    )

    results = search_db(str(processed), "song-1")
    assert [result["guid"] for result in results] == ["song-1"]


def test_search_db_escapes_like_wildcards(tmp_path: Path) -> None:
    """Test search_db treating % and _ as literals."""
    processed = tmp_path / "processed"
    _seed(
        processed,
        [_song("pct", title="100% Real"), _song("under", title="Under_score")],
    )

    assert [result["guid"] for result in search_db(str(processed), "100%")] == ["pct"]
    assert [result["guid"] for result in search_db(str(processed), "Under_score")] == [
        "under"
    ]
    assert search_db(str(processed), "%") == list(search_db(str(processed), "100%"))


def test_search_db_filters_channel_kind_and_limit(tmp_path: Path) -> None:
    """Test search_db filtering by channel, kind, and limit."""
    processed = tmp_path / "processed"
    _seed(
        processed,
        [
            _song("octane-song", channel="octane", air_time=datetime(2019, 5, 13)),
            _song("nitro-song", channel="nitro", air_time=datetime(2019, 5, 14)),
            _episode(
                "octane-episode", channel="octane", air_time=datetime(2019, 5, 15)
            ),
        ],
    )

    assert [
        result["guid"] for result in search_db(str(processed), "song", channel="nitro")
    ] == ["nitro-song"]
    assert [
        result["guid"] for result in search_db(str(processed), "song", kind="episode")
    ] == []
    results = search_db(str(processed), "song")
    assert results[0]["guid"] == "nitro-song"  # newest first
    assert len(search_db(str(processed), "song", limit=1)) == 1


def test_search_db_missing_database_raises(tmp_path: Path) -> None:
    """Test search_db raising when no songs.db exists."""
    try:
        search_db(str(tmp_path / "processed"), "song")
    except FileNotFoundError:
        return
    msg = "expected FileNotFoundError"
    raise AssertionError(msg)


def test_merge_db_moves_rows_and_files(tmp_path: Path) -> None:
    """Test merge_db moving rows and files into the destination."""
    source = tmp_path / "source" / "processed"
    dest = tmp_path / "dest" / "processed"
    (source / "octane").mkdir(parents=True)
    (source / "octane" / "song-1.mp3").write_bytes(b"audio")
    _seed(
        source,
        [
            _song(
                "song-1", title="Song One", file_path=str(Path("octane") / "song-1.mp3")
            ),
            _episode(
                "episode-1",
                title="Show One",
                file_path=str(Path("octane") / "show-1.mp3"),
            ),
        ],
    )
    (source / "octane" / "show-1.mp3").write_bytes(b"show")

    result = merge_db(str(dest), source / "songs.db")

    assert result.moved == 2
    assert result.duplicates == 0
    assert result.dropped == 0
    assert (dest / "octane" / "song-1.mp3").read_bytes() == b"audio"
    assert not (source / "octane" / "song-1.mp3").exists()

    reopened = init_db(str(dest), cleanup=False)
    assert {cast("str", song.guid) for song in reopened.query(DBSong).all()} == {
        "song-1"
    }
    assert {
        cast("str", episode.guid) for episode in reopened.query(DBEpisode).all()
    } == {"episode-1"}
    song = reopened.query(DBSong).first()
    assert song is not None
    assert song.file_path == str(Path("octane") / "song-1.mp3")
    reopened.close()

    source_reopened = init_db(str(source), cleanup=False)
    assert source_reopened.query(DBSong).count() == 0
    assert source_reopened.query(DBEpisode).count() == 0
    source_reopened.close()


def test_merge_db_recovers_absolute_paths_after_relocation(tmp_path: Path) -> None:
    """Test merge_db recovering absolute paths rooted at the old processed folder."""
    source = tmp_path / "source" / "processed"
    dest = tmp_path / "dest" / "processed"
    old_root = tmp_path / "old" / "processed"
    (source / "octane").mkdir(parents=True)
    (source / "octane" / "song-1.mp3").write_bytes(b"audio")
    _seed(
        source,
        [
            _song(
                "song-1",
                title="Song One",
                file_path=str(old_root / "octane" / "song-1.mp3"),
            ),
        ],
    )

    result = merge_db(str(dest), source / "songs.db")

    assert result.moved == 1
    assert (dest / "octane" / "song-1.mp3").exists()
    reopened = init_db(str(dest), cleanup=False)
    song = reopened.query(DBSong).first()
    assert song is not None
    assert song.file_path == str(Path("octane") / "song-1.mp3")
    reopened.close()


def test_merge_db_skips_duplicates_and_drops_missing(tmp_path: Path) -> None:
    """Test merge_db skipping duplicate guids and dropping missing files."""
    source = tmp_path / "source" / "processed"
    dest = tmp_path / "dest" / "processed"
    (source / "octane").mkdir(parents=True)
    (source / "octane" / "song-1.mp3").write_bytes(b"source")
    (dest / "octane").mkdir(parents=True)
    (dest / "octane" / "song-1.mp3").write_bytes(b"destination")
    _seed(
        source,
        [
            _song(
                "song-1", title="Song One", file_path=str(Path("octane") / "song-1.mp3")
            ),
            _song("gone", title="Gone", file_path=str(Path("octane") / "gone.mp3")),
        ],
    )
    _seed(
        dest,
        [
            _song(
                "song-1", title="Song One", file_path=str(Path("octane") / "song-1.mp3")
            )
        ],
    )

    result = merge_db(str(dest), source / "songs.db")

    assert result.moved == 0
    assert result.duplicates == 1
    assert result.dropped == 1
    assert (dest / "octane" / "song-1.mp3").read_bytes() == b"destination"


def test_merge_db_disambiguates_destination_collisions(tmp_path: Path) -> None:
    """Test merge_db renaming an incoming file on a destination collision."""
    source = tmp_path / "source" / "processed"
    dest = tmp_path / "dest" / "processed"
    (source / "octane").mkdir(parents=True)
    (source / "octane" / "song.mp3").write_bytes(b"incoming")
    (dest / "octane").mkdir(parents=True)
    (dest / "octane" / "song.mp3").write_bytes(b"existing")
    _seed(
        source,
        [
            _song(
                "new-guid", title="New Song", file_path=str(Path("octane") / "song.mp3")
            )
        ],
    )
    _seed(
        dest,
        [
            _song(
                "old-guid", title="Old Song", file_path=str(Path("octane") / "song.mp3")
            )
        ],
    )

    result = merge_db(str(dest), source / "songs.db")

    assert result.moved == 1
    assert (dest / "octane" / "song.new-guid.mp3").read_bytes() == b"incoming"
    assert (dest / "octane" / "song.mp3").read_bytes() == b"existing"
    reopened = init_db(str(dest), cleanup=False)
    rows = {
        cast("str", song.guid): cast("str", song.file_path)
        for song in reopened.query(DBSong).all()
    }
    assert rows["new-guid"] == str(Path("octane") / "song.new-guid.mp3")
    reopened.close()


def test_init_db_migrates_absolute_file_paths_to_keys(tmp_path: Path) -> None:
    """Test init_db rewriting absolute file paths to storage keys."""
    processed = tmp_path / "processed"
    old_root = tmp_path / "old" / "processed"
    _seed(
        processed,
        [
            _song(
                "song-1",
                file_path=str(old_root / "octane" / "song-1.mp3"),
            ),
            _episode(
                "episode-1",
                file_path=str(old_root / "octane" / "show-1.mp3"),
            ),
            _song("song-2", file_path=str(Path("octane") / "song-2.mp3")),
        ],
    )

    session = init_db(str(processed), cleanup=False)
    song = session.query(DBSong).filter_by(guid="song-1").first()
    assert song is not None
    assert song.file_path == "octane/song-1.mp3"
    episode = session.query(DBEpisode).filter_by(guid="episode-1").first()
    assert episode is not None
    assert episode.file_path == "octane/show-1.mp3"
    session.close()

    reopened = init_db(str(processed), cleanup=False)
    song = reopened.query(DBSong).filter_by(guid="song-1").first()
    assert song is not None
    assert song.file_path == "octane/song-1.mp3"
    reopened.close()


def test_init_db_cleanup_deletes_rows_with_missing_keys(tmp_path: Path) -> None:
    """Test init_db cleanup deleting rows whose key is absent from the backend."""
    processed = tmp_path / "processed"
    (processed / "octane").mkdir(parents=True)
    (processed / "octane" / "present.mp3").write_bytes(b"audio")
    _seed(
        processed,
        [
            _song("present", file_path="octane/present.mp3"),
            _song("absent", file_path="octane/absent.mp3"),
        ],
    )

    session = init_db(str(processed), cleanup=True)
    assert {cast("str", song.guid) for song in session.query(DBSong).all()} == {
        "present"
    }
    session.close()


def test_search_db_reports_exists_from_backend(tmp_path: Path) -> None:
    """Test search_db reporting exists from the storage backend."""
    processed = tmp_path / "processed"
    (processed / "octane").mkdir(parents=True)
    (processed / "octane" / "present.mp3").write_bytes(b"audio")
    _seed(
        processed,
        [
            _song("present", file_path="octane/present.mp3"),
            _song("absent", file_path="octane/absent.mp3"),
        ],
    )

    results = search_db(str(processed), "present")
    assert results[0]["exists"] is True
    assert results[0]["path"] == str(processed / "octane" / "present.mp3")
    absent = search_db(str(processed), "absent")
    assert absent[0]["exists"] is False


def test_merge_db_is_idempotent(tmp_path: Path) -> None:
    """Test merge_db being a no-op on a second run."""
    source = tmp_path / "source" / "processed"
    dest = tmp_path / "dest" / "processed"
    (source / "octane").mkdir(parents=True)
    (source / "octane" / "song-1.mp3").write_bytes(b"audio")
    _seed(
        source,
        [
            _song(
                "song-1", title="Song One", file_path=str(Path("octane") / "song-1.mp3")
            )
        ],
    )

    assert merge_db(str(dest), source / "songs.db").moved == 1
    second = merge_db(str(dest), source / "songs.db")
    assert second.moved == 0
    assert second.duplicates == 0


class _FakeBackend:
    """A storage backend stub whose `exists` answers from a fixed set."""

    def __init__(self, present: set[str]) -> None:
        """Initialize the stub with the keys whose files exist."""
        self._present = present
        self.checked: list[str] = []

    async def exists(self, key: str) -> bool:
        """Record the key and answer from the present set."""
        self.checked.append(key)
        return key in self._present


def test_all_missing_reports_missing_keys_for_both_tables() -> None:
    """Test _all_missing reporting the missing file paths across songs and episodes."""
    backend = _FakeBackend({"octane/song-1.mp3", "octane/song-2.mp3"})
    songs = [_song("song-1"), _song("song-2")]
    shows = [_episode("episode-1")]

    missing = asyncio.run(_all_missing(cast("StorageBackend", backend), songs, shows))

    assert missing == {"octane/episode-1.mp3"}
    assert backend.checked == [
        "octane/song-1.mp3",
        "octane/song-2.mp3",
        "octane/episode-1.mp3",
    ]


def test_all_missing_empty_inputs() -> None:
    """Test _all_missing handling empty song and episode lists."""
    backend = _FakeBackend(set())

    assert asyncio.run(_all_missing(cast("StorageBackend", backend), [], [])) == set()
    assert backend.checked == []
