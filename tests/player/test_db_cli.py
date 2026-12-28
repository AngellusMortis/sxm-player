"""Tests for the `sxm db` CLI."""

from __future__ import annotations

import io
import json
import sys
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path

from sxm.player.db import init_db
from sxm.player.db_cli import db_app
from sxm.player.models import DBSong


def _run(tokens: list[str]) -> tuple[int, str]:
    """Run the db CLI, returning (exit code, combined output)."""
    out, err = io.StringIO(), io.StringIO()
    old_stdin = sys.stdin
    sys.stdin = io.StringIO("")
    try:
        with redirect_stdout(out), redirect_stderr(err):
            try:
                db_app(tokens, result_action="return_value")
                return 0, out.getvalue() + err.getvalue()
            except SystemExit as exc:
                return exc.code if isinstance(
                    exc.code, int
                ) else 0, out.getvalue() + err.getvalue()
    finally:
        sys.stdin = old_stdin


def _seed(processed: Path, rows: list[DBSong]) -> None:
    """Create a database at `processed` holding `rows`."""
    session = init_db(str(processed), cleanup=False)
    for row in rows:
        session.add(row)
    session.commit()
    session.close()


def test_db_help_lists_subcommands() -> None:
    """Test `sxm db --help` listing the subcommands."""
    code, output = _run(["--help"])
    assert code == 0
    for name in ("search", "reset", "rebase", "merge"):
        assert name in output


def test_db_search_json(tmp_path: Path) -> None:
    """Test `sxm db search` printing JSON when piped."""
    processed = tmp_path / "output" / "processed"
    (processed / "octane").mkdir(parents=True)
    (processed / "octane" / "song-1.mp3").write_bytes(b"x")
    _seed(
        processed,
        [
            DBSong(
                guid="song-1",
                title="Song One",
                artist="The Artist",
                channel="octane",
                air_time=datetime(2019, 5, 13, 13, 0, 0),
                file_path=str(Path("octane") / "song-1.mp3"),
            )
        ],
    )

    code, output = _run(
        ["search", "Song", "-o", str(tmp_path / "output"), "--format", "json"]
    )

    assert code == 0
    payload = json.loads(output)
    assert payload[0]["guid"] == "song-1"
    assert payload[0]["exists"] is True
    assert payload[0]["path"] == str(processed / "octane" / "song-1.mp3")


def test_db_search_missing_database_exits_2(tmp_path: Path) -> None:
    """Test `sxm db search` without a songs.db exiting 2."""
    code, _output = _run(["search", "Song", "-o", str(tmp_path / "output")])
    assert code == 2


def test_db_reset_drops_database_and_recreates_schema(tmp_path: Path) -> None:
    """Test `sxm db reset` dropping the database and recreating its schema."""
    processed = tmp_path / "output" / "processed"
    (processed / "octane").mkdir(parents=True)
    (processed / "octane" / "song-1.mp3").write_bytes(b"x")
    _seed(
        processed,
        [
            DBSong(
                guid="song-1",
                title="Song One",
                artist="The Artist",
                channel="octane",
                air_time=datetime(2019, 5, 13, 13, 0, 0),
                file_path=str(Path("octane") / "song-1.mp3"),
            )
        ],
    )
    (processed / "songs.db-wal").touch()
    (processed / "songs.db-shm").touch()

    code, _output = _run(["reset", "-o", str(tmp_path / "output")])

    assert code == 0
    reopened = init_db(str(processed), cleanup=False)
    assert reopened.query(DBSong).all() == []
    reopened.close()
    # audio files are left alone
    assert (processed / "octane" / "song-1.mp3").exists()


def test_db_rebase_rewrites_rows_and_exits(tmp_path: Path) -> None:
    """Test `sxm db rebase` rewriting rows under the old root."""
    output = tmp_path / "output"
    processed = output / "processed"
    old_root = tmp_path / "old" / "processed"
    (processed / "octane").mkdir(parents=True)
    (processed / "octane" / "song-1.mp3").write_bytes(b"x")
    _seed(
        processed,
        [
            DBSong(
                guid="song-1",
                title="song-1",
                artist="song-1",
                channel="octane",
                air_time=datetime(2019, 5, 13, 13, 0, 0),
                file_path=str(old_root / "octane" / "song-1.mp3"),
            )
        ],
    )

    code, output_text = _run(["rebase", str(old_root), "-o", str(output)])

    assert code == 0
    assert "rebased 1" in output_text
    reopened = init_db(str(processed), cleanup=False)
    song = reopened.query(DBSong).first()
    assert song is not None
    assert song.file_path == str(Path("octane") / "song-1.mp3")
    reopened.close()


def test_db_merge_end_to_end(tmp_path: Path) -> None:
    """Test `sxm db merge` moving rows and files into the current tree."""
    source = tmp_path / "source" / "processed"
    (source / "octane").mkdir(parents=True)
    (source / "octane" / "song-1.mp3").write_bytes(b"audio")
    _seed(
        source,
        [
            DBSong(
                guid="song-1",
                title="Song One",
                artist="The Artist",
                channel="octane",
                air_time=datetime(2019, 5, 13, 13, 0, 0),
                file_path=str(Path("octane") / "song-1.mp3"),
            )
        ],
    )
    dest = tmp_path / "dest"

    code, output_text = _run(["merge", str(source / "songs.db"), "-o", str(dest)])

    assert code == 0
    assert "merged 1 rows" in output_text
    assert (dest / "processed" / "octane" / "song-1.mp3").exists()
    reopened = init_db(str(dest / "processed"), cleanup=False)
    assert reopened.query(DBSong).count() == 1
    reopened.close()


def test_db_requires_output_folder(tmp_path: Path) -> None:
    """Test `sxm db` commands without -o exiting 2."""
    code, _output = _run(["reset"])
    assert code == 2
