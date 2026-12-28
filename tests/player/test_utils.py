"""Tests for the player utilities."""

from __future__ import annotations

import json
import logging
import socket
import sqlite3
import subprocess
from datetime import datetime
from multiprocessing import current_process
from pathlib import Path
from typing import Any, cast

import pytest
import structlog
from rich.logging import RichHandler
from rich.text import Text
from sqlalchemy import text

from sxm.player.models import DBEpisode, DBSong
from sxm.player.utils import (
    LOG_FORMAT,
    MP3_BITRATE,
    RICH_WORKER_STYLE,
    RICH_WORKER_WIDTH,
    LogFileHandlerChoice,
    LogHandlerChoice,
    configure_root_logger,
    ffmpeg_audio_options,
    find_free_port,
    init_db,
    is_port_in_use,
    keep_previous_log,
    path_uri,
    prepare_db,
    probe_duration,
    rebase_db_paths,
    rotate_log,
    splice_file,
    splice_files,
    unrelated_loggers,
)


def test_path_uri_builds_an_absolute_linkable_uri() -> None:
    """Test path_uri building an absolute, linkable URI."""
    # logged paths render as file:// URIs so terminals hyperlink them;
    # a bare name resolves against the cwd like the tools around it
    uri = path_uri(Path("tmp") / "out.aac")

    assert uri == (Path.cwd() / "tmp" / "out.aac").as_uri()
    assert uri.startswith("file:///")

    # only spaces are escaped: terminal URL sniffers stop at `%`, so a
    # fully-quoted URI never becomes a clickable link
    assert path_uri("/tmp/my songs/x.m4a") == "file:///tmp/my%20songs/x.m4a"
    assert path_uri("/tmp/chunk.+0000.m4a") == "file:///tmp/chunk.+0000.m4a"


def test_find_free_port_returns_bindable_tcp_port(socket_enabled: None) -> None:
    """Test find_free_port returning a bindable TCP port."""
    # --port 0 coexistence: the probe returns a concrete port the proxy can
    # actually bind moments later
    port = find_free_port("127.0.0.1")

    assert 0 < port < 65536
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", port))  # no OSError -> really free


def test_find_free_port_udp_returns_bindable_port(socket_enabled: None) -> None:
    """Test find_free_port returning a bindable UDP port."""
    port = find_free_port("127.0.0.1", udp=True)

    assert 0 < port < 65536
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", port))


def test_is_port_in_use_reports_a_live_listener(socket_enabled: None) -> None:
    """Test is_port_in_use reporting a live listener."""
    # the preflight warns (instead of failing) when a fixed --port is held
    assert not is_port_in_use("127.0.0.1", find_free_port("127.0.0.1"))

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        held_port = sock.getsockname()[1]

        assert is_port_in_use("127.0.0.1", held_port)


def _song(guid: str, media: Path, exists: bool = True) -> DBSong:
    """Processed-song row whose file path may never be written to disk."""
    path = media / f"{guid}.mp3"
    if exists:
        path.write_bytes(b"x")
    return DBSong(
        guid=guid,
        title=guid,
        artist=guid,
        channel="octane",
        air_time=datetime.now(),
        file_path=str(path),
    )


def _episode(guid: str, media: Path, exists: bool = True) -> DBEpisode:
    """Processed-episode row whose file path may never be written to disk."""
    path = media / f"{guid}.mp3"
    if exists:
        path.write_bytes(b"x")
    return DBEpisode(
        guid=guid,
        title=guid,
        show=guid,
        channel="radio classics",
        air_time=datetime.now(),
        file_path=str(path),
    )


def _media(tmp_path: Path) -> Path:
    folder = tmp_path / "media"
    folder.mkdir()
    return folder


def test_configure_root_logger_caps_noisy_third_party_loggers() -> None:
    """Test configure_root_logger capping noisy third-party loggers."""
    # httpx logs one line per HTTP request at INFO, so it is capped below the
    # root level; transport-level loggers keep only their warnings visible
    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_levels = {name: logging.getLogger(name).level for name in unrelated_loggers}

    try:
        configure_root_logger("INFO")

        assert logging.getLogger("httpx").level == logging.WARNING
        assert logging.getLogger("httpcore").level == logging.INFO
        assert logging.getLogger("urllib3.connectionpool").level == logging.INFO
    finally:
        for name, level in saved_levels.items():
            logging.getLogger(name).setLevel(level)
        root.handlers[:] = saved_handlers


def test_log_format_carries_the_process_name() -> None:
    """Test LOG_FORMAT carrying the process name."""
    # every log line names the speaking process -- the runner labels itself
    # "runner" and each worker process carries its worker name -- instead of
    # the machine's hostname, so lines from parallel workers are
    # distinguishable without memorizing pids
    assert "%(processName)s" in LOG_FORMAT
    assert "%(hostname)s" not in LOG_FORMAT

    line = logging.Formatter(LOG_FORMAT).format(
        logging.LogRecord("sxm.player.sxm", logging.INFO, __file__, 1, "hi", None, None)
    )

    assert current_process().name in line
    assert "sxm.player.sxm" in line
    assert line.endswith("INFO hi")


class _FakeStream:
    """Stand-in terminal/pipe for testing TTY detection."""

    def __init__(self, tty: bool) -> None:
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


def _isolated_root() -> tuple[logging.Logger, list[logging.Handler]]:
    """Detaches the root logger's handlers so configure_root_logger installs its own."""
    root = logging.getLogger()
    saved = root.handlers[:]
    root.handlers[:] = []
    return root, saved


def test_json_console_handler_renders_machine_readable_lines() -> None:
    """Test configure_root_logger rendering JSON lines on the console."""
    # piped output goes to JSON so log tools can consume the lines; each
    # line carries the event, level, logger and which worker process spoke
    root, saved = _isolated_root()

    try:
        configure_root_logger("INFO", log_handler=LogHandlerChoice.JSON)
        console = root.handlers[-1]

        record = logging.LogRecord(
            "sxm.player.sxm", logging.INFO, __file__, 1, "hello", None, None
        )
        line = json.loads(console.format(record))

        assert line["event"] == "hello"
        assert line["level"] == "info"
        assert line["logger"] == "sxm.player.sxm"
        assert line["worker"] == current_process().name
        assert isinstance(line["process"], int)
        assert "timestamp" in line
    finally:
        root.handlers[:] = saved


@pytest.mark.parametrize(
    ("name", "previous"),
    [
        ("player.log", "player.previous.log"),
        ("player", "player.previous"),
        ("player.run.log", "player.run.previous.log"),
    ],
)
def test_keep_previous_log_renames_the_earlier_log(
    tmp_path: Path, name: str, previous: str
) -> None:
    """Test keep_previous_log renaming the log an earlier run left."""
    log_file = tmp_path / name
    log_file.write_text("last run")
    (tmp_path / previous).write_text("the run before")

    keep_previous_log(log_file)

    assert not log_file.exists()
    assert (tmp_path / previous).read_text() == "last run"


def test_keep_previous_log_ignores_a_missing_log(tmp_path: Path) -> None:
    """Test keep_previous_log doing nothing when there is no log file."""
    keep_previous_log(tmp_path / "player.log")

    assert list(tmp_path.iterdir()) == []


def test_rotate_log_numbers_the_files_and_keeps_five(tmp_path: Path) -> None:
    """Test rotate_log numbering rotated files and keeping the newest five."""
    log_file = tmp_path / "player.log"
    for day in range(1, 8):
        log_file.write_text(f"day {day}")
        rotate_log(log_file)

    assert sorted(path.name for path in tmp_path.iterdir()) == [
        f"player.{number}.log" for number in range(1, 6)
    ]
    assert (tmp_path / "player.1.log").read_text() == "day 7"
    assert (tmp_path / "player.5.log").read_text() == "day 3"


def test_rotate_log_handles_a_name_without_an_extension(tmp_path: Path) -> None:
    """Test rotate_log numbering a log file that has no extension."""
    log_file = tmp_path / "player"
    log_file.write_text("day 1")

    rotate_log(log_file)

    assert [path.name for path in tmp_path.iterdir()] == ["player.1"]


def test_log_file_handler_follows_a_rotation(tmp_path: Path) -> None:
    """Test configure_root_logger's file handler writing on after a rotation."""
    # each process holds the file open itself, and only the runner rotates
    root, saved = _isolated_root()
    log_file = tmp_path / "player.log"

    try:
        configure_root_logger("INFO", log_file=log_file, log_handler=None)
        logging.getLogger("sxm.player.sxm").info("before")
        rotate_log(log_file)
        logging.getLogger("sxm.player.sxm").info("after")

        assert "before" in (tmp_path / "player.1.log").read_text()
        current = log_file.read_text()
        assert "after" in current
        assert "before" not in current
    finally:
        for handler in root.handlers:
            handler.close()
        root.handlers[:] = saved


def test_json_log_line_carries_the_traceback() -> None:
    """Test configure_root_logger rendering a traceback in a JSON line."""
    root, saved = _isolated_root()

    try:
        configure_root_logger("INFO", log_handler=LogHandlerChoice.JSON)
        console = root.handlers[-1]

        def _boom() -> None:
            msg = "boom"
            raise ValueError(msg)

        exc_info: tuple[type[BaseException], BaseException, object | None] | None = None
        try:
            _boom()
        except ValueError as ex:
            exc_info = (type(ex), ex, ex.__traceback__)
        record = logging.LogRecord(
            "sxm.player.sxm", logging.ERROR, __file__, 1, "failed", None, exc_info
        )
        line = json.loads(console.format(record))

        assert line["event"] == "failed"
        assert "exc_info" not in line
        assert line["exception"].startswith("Traceback (most recent call last):")
        assert "test_json_log_line_carries_the_traceback" in line["exception"]
        assert line["exception"].endswith("ValueError: boom")
    finally:
        root.handlers[:] = saved


def test_log_file_gets_json_lines_alongside_any_console_handler(tmp_path: Path) -> None:
    """Test configure_root_logger writing a JSON log file beside the console."""
    # --log-file writes an additional JSON-lines file next to whatever the
    # console emits, so a long-lived run's records stay machine-parseable
    # regardless of --log-handler
    root, saved = _isolated_root()
    log_file = tmp_path / "player.logs"

    try:
        configure_root_logger(
            "INFO", log_file=log_file, log_handler=LogHandlerChoice.RICH
        )

        # the file handler rides alongside the console handler, not instead
        # of it
        assert len(root.handlers) == 2
        file_handler, console = root.handlers
        assert isinstance(file_handler, logging.FileHandler)
        assert isinstance(console, RichHandler)

        record = logging.LogRecord(
            "sxm.player.sxm", logging.INFO, __file__, 1, "hello", None, None
        )
        line = json.loads(file_handler.format(record))

        assert line["event"] == "hello"
        assert line["level"] == "info"
        assert line["worker"] == current_process().name
        assert "timestamp" in line
    finally:
        for handler in root.handlers:
            # the temporary log file must be released before teardown
            handler.close()
        root.handlers[:] = saved


def test_plain_console_handler_keeps_the_log_format() -> None:
    """Test configure_root_logger keeping LOG_FORMAT on the plain console."""
    # the plain handler keeps the classic log line, minus the color
    root, saved = _isolated_root()

    try:
        configure_root_logger("INFO", log_handler=LogHandlerChoice.PLAIN)
        console = root.handlers[-1]

        # the logger's own level must drop below WARNING too, or INFO records
        # are dropped before reaching any handler (regression: a missing
        # root setLevel made a healthy startup look blank)
        assert root.level == logging.INFO

        assert isinstance(console, logging.StreamHandler)
        assert not isinstance(console, logging.FileHandler)

        record = logging.LogRecord(
            "sxm.player.sxm", logging.INFO, __file__, 1, "hi", None, None
        )
        assert console.format(record) == logging.Formatter(LOG_FORMAT).format(record)
    finally:
        root.handlers[:] = saved


def test_rich_console_handler_renders_worker_name_column() -> None:
    """Test configure_root_logger rendering the worker name on the rich console."""
    # rich's line shows the caller's file:line but not which worker
    # process logged, so the handler renders the process name as a
    # padded, styled column ahead of the message
    root, saved = _isolated_root()

    try:
        configure_root_logger("INFO", log_handler=LogHandlerChoice.RICH)
        console = root.handlers[-1]
        assert isinstance(console, RichHandler)

        record = logging.LogRecord(
            "sxm.player.sxm", logging.INFO, __file__, 1, "hi", None, None
        )
        rendered = console.render_message(record, "hi")

        assert isinstance(rendered, Text)
        assert rendered.plain == f"{current_process().name:<{RICH_WORKER_WIDTH}} hi"

        worker_span = next(
            span
            for span in rendered.spans
            if span.start == 0 and span.end == RICH_WORKER_WIDTH
        )
        assert worker_span.style == RICH_WORKER_STYLE
    finally:
        root.handlers[:] = saved


def test_plain_log_file_handler_keeps_the_log_format(tmp_path: Path) -> None:
    """Test configure_root_logger keeping LOG_FORMAT in a plain log file."""
    # --log-file-handler plain writes the classic log line to the file while
    # the console renders whatever --log-handler picked
    root, saved = _isolated_root()
    log_file = tmp_path / "player.logs"

    try:
        configure_root_logger(
            "INFO",
            log_file=log_file,
            log_handler=LogHandlerChoice.RICH,
            log_file_handler=LogFileHandlerChoice.PLAIN,
        )

        file_handler = root.handlers[0]
        assert isinstance(file_handler, logging.FileHandler)

        record = logging.LogRecord(
            "sxm.player.sxm", logging.INFO, __file__, 1, "hi", None, None
        )
        assert file_handler.format(record) == logging.Formatter(LOG_FORMAT).format(
            record
        )
    finally:
        for handler in root.handlers:
            handler.close()
        root.handlers[:] = saved


def test_quiet_suppresses_the_console_handler(tmp_path: Path) -> None:
    """Test configure_root_logger installing no console handler when quiet."""
    # --quiet with no --log-file installs nothing: nothing is emitted anywhere
    root, saved = _isolated_root()

    try:
        configure_root_logger("INFO", log_handler=None)

        assert root.handlers == []
    finally:
        root.handlers[:] = saved


def test_quiet_with_log_file_writes_only_the_file(tmp_path: Path) -> None:
    """Test configure_root_logger writing only the log file when quiet."""
    # --quiet --log-file leaves the file as the only destination; the root
    # level follows it (not the suppressed console)
    root, saved = _isolated_root()
    log_file = tmp_path / "player.logs"

    try:
        configure_root_logger("INFO", log_file=log_file, log_handler=None)

        assert len(root.handlers) == 1
        assert isinstance(root.handlers[0], logging.FileHandler)
        assert root.level == logging.INFO
    finally:
        for handler in root.handlers:
            handler.close()
        root.handlers[:] = saved


def test_file_level_can_out_verbosity_the_console(tmp_path: Path) -> None:
    """Test configure_root_logger with a log file more verbose than the console."""
    # --log-file-verbose gives the file DEBUG while the console stays at
    # INFO; only the existing destinations contribute to the root level
    root, saved = _isolated_root()
    log_file = tmp_path / "player.logs"

    try:
        configure_root_logger(
            "INFO",
            log_file=log_file,
            log_handler=LogHandlerChoice.PLAIN,
            file_level="DEBUG",
        )

        file_handler, console = root.handlers
        assert file_handler.level == logging.DEBUG
        assert console.level == logging.INFO
        # DEBUG records must survive the root logger to reach the file
        assert root.level == logging.DEBUG
    finally:
        for handler in root.handlers:
            handler.close()
        root.handlers[:] = saved


def test_no_log_file_verbosity_leaves_console_only_at_debug(tmp_path: Path) -> None:
    """Test configure_root_logger with a console more verbose than the log file."""
    # --verbose --no-log-file-verbose gives an info file under a debug
    # console; the console's debug records never reach the quieter file
    root, saved = _isolated_root()
    log_file = tmp_path / "player.logs"

    try:
        configure_root_logger(
            "DEBUG",
            log_file=log_file,
            log_handler=LogHandlerChoice.PLAIN,
            file_level="INFO",
        )

        file_handler, console = root.handlers
        assert file_handler.level == logging.INFO
        assert console.level == logging.DEBUG
        assert root.level == logging.DEBUG
    finally:
        for handler in root.handlers:
            handler.close()
        root.handlers[:] = saved


def test_auto_console_follows_the_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test configure_root_logger auto mode following the terminal."""
    # auto renders rich on a terminal and falls back to JSON when piped
    root, saved = _isolated_root()

    try:
        monkeypatch.setattr("sxm.player.utils.sys.stderr", _FakeStream(True))
        configure_root_logger("INFO")
        assert isinstance(root.handlers[-1], RichHandler)
        root.handlers[:] = []

        monkeypatch.setattr("sxm.player.utils.sys.stderr", _FakeStream(False))
        configure_root_logger("INFO")
        assert isinstance(
            root.handlers[-1].formatter, structlog.stdlib.ProcessorFormatter
        )
    finally:
        root.handlers[:] = saved


def test_init_db_reset_drops_existing_database(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test init_db dropping an existing database on reset."""
    # reset=True discards an existing songs.db before rebuilding it, so the
    # processed-songs history starts from a clean slate; WAL mode leaves
    # companion -wal/-shm files that must come off with it
    caplog.set_level(logging.INFO)
    media = _media(tmp_path)

    first = init_db(str(tmp_path / "db"), cleanup=False)
    first.add(_song("song-1", media))
    first.commit()
    # committing in WAL mode leaves the write-ahead log and shared-memory
    # companions next to songs.db
    (tmp_path / "db" / "songs.db-wal").touch()
    (tmp_path / "db" / "songs.db-shm").touch()
    first.close()

    # watching the unlinks directly: freshly freed inodes are often reused
    # on the same filestem, so an inode turnover cannot prove removal
    unlinked: list[Any] = []
    real_unlink = Path.unlink

    def _unlinked(self: Path, missing_ok: bool = False) -> None:
        unlinked.append(self.name)
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _unlinked)
    second = init_db(str(tmp_path / "db"), reset=True, cleanup=False)

    assert second.query(DBSong).all() == []
    assert "Reseting database" in caplog.text
    assert set(unlinked) >= {"songs.db", "songs.db-wal", "songs.db-shm"}
    second.close()


def test_init_db_runs_in_wal_mode(tmp_path: Path) -> None:
    """Test init_db running the database in WAL mode."""
    # every connection tunes sqlite the way Home Assistant does; WAL mode
    # is what lets a processor write while other processors keep reading
    session = init_db(str(tmp_path / "db"), cleanup=False)

    journal_mode = session.execute(text("PRAGMA journal_mode")).scalar()
    foreign_keys = session.execute(text("PRAGMA foreign_keys")).scalar()
    synchronous = session.execute(text("PRAGMA synchronous")).scalar()
    cache_size = session.execute(text("PRAGMA cache_size")).scalar()

    assert journal_mode == "wal"
    assert foreign_keys == 1
    assert synchronous == 1
    assert cache_size == -16384
    session.close()


def test_prepare_db_runs_housekeeping_and_closes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Test prepare_db running the reset and cleanup housekeeping."""
    # the parent calls prepare_db once per run: it resets, prunes rows for
    # missing files, and disposes its engine so the spawned processors
    # open their own connections against the finished database
    caplog.set_level(logging.INFO)
    media = _media(tmp_path)

    seed = init_db(str(tmp_path / "db"), cleanup=False)
    seed.add(_song("stale-song", media, exists=False))
    seed.commit()
    seed.close()

    prepare_db(str(tmp_path / "db"), reset=True)

    assert "Reseting database" in caplog.text
    assert (tmp_path / "db" / "songs.db").exists()

    reopened = init_db(str(tmp_path / "db"), cleanup=False)
    assert reopened.query(DBSong).all() == []
    reopened.close()


def test_init_db_cleanup_prunes_rows_with_missing_files(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Test init_db cleanup pruning rows whose files are missing."""
    # the startup cleanup prunes processed rows whose files no longer exist
    # so the database keeps tracking reality on disk
    caplog.set_level(logging.WARNING)
    media = _media(tmp_path)

    session = init_db(str(tmp_path / "db"), cleanup=False)
    session.add(_song("kept-song", media))
    session.add(_song("gone-song", media, exists=False))
    session.add(_episode("kept-episode", media))
    session.add(_episode("gone-episode", media, exists=False))
    session.commit()
    session.close()

    cleaned = init_db(str(tmp_path / "db"), cleanup=True)

    assert [song.guid for song in cleaned.query(DBSong).all()] == ["kept-song"]
    assert [episode.guid for episode in cleaned.query(DBEpisode).all()] == [
        "kept-episode"
    ]
    assert "deleted missing songs/shows: 2" in caplog.text
    cleaned.close()


def test_init_db_adds_columns_missing_from_an_older_database(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Test init_db adding columns missing from an older database."""
    # a restored database predates columns the models gained later;
    # init_db adds them on connect so old rows stay readable without a
    # separate upgrade step
    caplog.set_level(logging.WARNING)
    folder = tmp_path / "db"
    folder.mkdir()

    # hand-build the pre-migration schema: create_all only creates missing
    # tables, so rebuilding it through the ORM would never exercise the gap
    con = sqlite3.connect(folder / "songs.db")
    con.executescript(
        """
        CREATE TABLE songs (
            guid VARCHAR NOT NULL,
            title VARCHAR,
            artist VARCHAR,
            album VARCHAR,
            channel VARCHAR,
            file_path VARCHAR,
            air_time DATETIME,
            PRIMARY KEY (guid)
        );
        CREATE TABLE episodes (
            guid VARCHAR NOT NULL,
            title VARCHAR,
            show VARCHAR,
            air_time DATETIME,
            channel VARCHAR,
            file_path VARCHAR,
            PRIMARY KEY (guid)
        );
        INSERT INTO songs VALUES (
            'song-1', 'Title', 'Artist', NULL, 'octane',
            'octane/song.mp3', '2019-05-13 13:00:00.000000'
        );
        INSERT INTO episodes VALUES (
            'episode-1', 'Title', 'Show',
            '2019-05-13 13:00:00.000000', 'octane', 'octane/show.mp3'
        );
        """
    )
    con.commit()
    con.close()

    session = init_db(str(folder), cleanup=False)

    songs = session.query(DBSong).all()
    assert [song.guid for song in songs] == ["song-1"]
    assert songs[0].image_url is None
    episodes = session.query(DBEpisode).all()
    assert [episode.guid for episode in episodes] == ["episode-1"]
    assert episodes[0].image_url is None

    # writing through the ORM proves the added columns accept values
    songs[0].image_url = "https://example.com/art.jpg"
    session.commit()
    session.close()

    refreshed = init_db(str(folder), cleanup=False)
    assert refreshed.query(DBSong).first().image_url == "https://example.com/art.jpg"
    refreshed.close()

    assert "added missing database column: songs.image_url" in caplog.text
    assert "added missing database column: episodes.image_url" in caplog.text


def test_rebase_db_paths_rewrites_rows_under_the_old_root(tmp_path: Path) -> None:
    """Test rebase_db_paths rewriting rows under the old root."""
    # a restored database points at the folder the previous run stored its
    # files in; rebase rewrites those rows relative to the song database so
    # the catalog resolves wherever the output tree now lives
    processed = tmp_path / "processed"
    old_root = tmp_path / "old" / "processed"

    moved_song = processed / "octane" / "song-1.mp3"
    moved_song.parent.mkdir(parents=True)
    moved_song.write_bytes(b"x")
    moved_episode = processed / "octane" / "shows" / "episode-1.mp3"
    moved_episode.parent.mkdir(parents=True)
    moved_episode.write_bytes(b"x")
    relative_song = processed / "octane" / "relative.mp3"
    relative_song.write_bytes(b"x")
    elsewhere = tmp_path / "elsewhere" / "away.mp3"
    elsewhere.parent.mkdir(parents=True)
    elsewhere.write_bytes(b"x")

    def _air_time() -> datetime:
        return datetime(2019, 5, 13, 13, 0, 0)

    session = init_db(str(processed), cleanup=False)
    session.add(
        DBSong(
            guid="song-1",
            title="song-1",
            artist="song-1",
            channel="octane",
            air_time=_air_time(),
            file_path=str(old_root / "octane" / "song-1.mp3"),
        )
    )
    session.add(
        DBSong(
            guid="relative-song",
            title="relative-song",
            artist="relative-song",
            channel="octane",
            air_time=_air_time(),
            file_path=str(Path("octane") / "relative.mp3"),
        )
    )
    session.add(
        DBSong(
            guid="elsewhere-song",
            title="elsewhere-song",
            artist="elsewhere-song",
            channel="octane",
            air_time=_air_time(),
            file_path=str(elsewhere),
        )
    )
    session.add(
        DBEpisode(
            guid="episode-1",
            title="episode-1",
            show="episode-1",
            channel="octane",
            air_time=_air_time(),
            file_path=str(old_root / "octane" / "shows" / "episode-1.mp3"),
        )
    )
    session.commit()
    session.close()

    rebased = rebase_db_paths(str(processed), str(old_root))

    assert rebased == 2
    reopened = init_db(str(processed), cleanup=False)
    # cast: ty sees the declarative Column descriptor types, not the
    # attribute's runtime value types
    song_paths = {
        cast("str", song.guid): cast("str", song.file_path)
        for song in reopened.query(DBSong).all()
    }
    assert song_paths["song-1"] == str(Path("octane") / "song-1.mp3")
    assert song_paths["relative-song"] == str(Path("octane") / "relative.mp3")
    assert song_paths["elsewhere-song"] == str(elsewhere)
    episode = reopened.query(DBEpisode).first()
    assert episode is not None
    assert episode.file_path == str(Path("octane") / "shows" / "episode-1.mp3")
    reopened.close()

    # rebased rows no longer sit under the old root, so a second run is a
    # no-op
    assert rebase_db_paths(str(processed), str(old_root)) == 0

    # cleanup resolves rebased paths against the database's folder, keeping
    # the rows instead of pruning them as missing files
    cleaned = init_db(str(processed), cleanup=True)
    assert cleaned.query(DBSong).count() == 3
    assert cleaned.query(DBEpisode).count() == 1
    cleaned.close()


@pytest.mark.parametrize(
    ("filename", "options"),
    [
        ("out.aac", "-c:a copy"),
        ("out.ts", "-c:a copy"),
        ("out.m4a", "-c:a copy -bsf:a aac_adtstoasc"),
        ("out.mp3", f"-c:a libmp3lame -b:a {MP3_BITRATE}"),
        ("out.wav", ""),
    ],
)
def test_ffmpeg_audio_options(filename: str, options: str) -> None:
    """Test ffmpeg_audio_options by output extension."""
    # recordings keep SXM's raw ADTS AAC intact: .aac/.ts copy as-is, .m4a
    # repacks the framing for the mp4 container, and only .mp3 re-encodes;
    # an unknown extension leaves the choice to ffmpeg
    assert ffmpeg_audio_options(filename) == options


def test_splice_file_options_follow_the_input_and_output_containers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test splice_file options following the input and output containers."""
    # a splice always copies; repacking ADTS into an mp4-family output only
    # applies to raw .aac input, the same bitstream filter errors on the
    # already-repacked AAC inside an .m4a, and a raw .aac output must stay
    # ADTS unfiltered
    calls = []

    def fake_run(args: list[str], check: bool, stderr: int) -> None:
        calls.append(args)

    monkeypatch.setattr("sxm.player.utils.subprocess.run", fake_run)
    monkeypatch.setattr("sxm.player.utils.probe_duration", lambda _path: 5.0)
    aac_input = tmp_path / "in.aac"
    aac_input.write_bytes(b"x")
    m4a_input = tmp_path / "in.m4a"
    m4a_input.write_bytes(b"x")
    mp3_input = tmp_path / "in.mp3"
    mp3_input.write_bytes(b"x")
    m4a_output = str(tmp_path / "out.m4a")
    aac_output = str(tmp_path / "out.aac")
    mp3_output = str(tmp_path / "out.mp3")

    assert splice_file(str(aac_input), m4a_output, 5, 10) == m4a_output
    assert splice_file(str(aac_input), aac_output, 5, 10) == aac_output
    assert splice_file(str(m4a_input), m4a_output, 5, 10) == m4a_output
    assert splice_file(str(mp3_input), mp3_output, 5, 10) == mp3_output

    aac_to_m4a = " ".join(calls[0])
    assert "-nostdin" in calls[0]
    assert "-c:a copy" in aac_to_m4a
    assert "-bsf:a aac_adtstoasc" in aac_to_m4a

    aac_to_aac = " ".join(calls[1])
    assert "-c:a copy" in aac_to_aac
    assert "-bsf:a aac_adtstoasc" not in aac_to_aac

    m4a_to_m4a = " ".join(calls[2])
    assert "-nostdin" in calls[2]
    assert "-c:a copy" in m4a_to_m4a
    assert "-bsf:a aac_adtstoasc" not in m4a_to_m4a

    mp3_to_mp3 = " ".join(calls[3])
    assert "-c:a copy" in mp3_to_mp3
    assert "-bsf:a aac_adtstoasc" not in mp3_to_mp3


def test_splice_files_joins_pieces_with_the_concat_demuxer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test splice_files joining pieces with the concat demuxer."""
    # one cut spanning several chunks: each window is spliced off its own
    # chunk, then the pieces are joined by a straight copy. The join carries
    # no aac_adtstoasc repack — each piece keeps the framing splice_file
    # gave it — and the scratch pieces land in a temp dir that is cleaned up
    # afterwards
    calls = []
    joins = []

    def fake_run(args: list[str], check: bool, stderr: int) -> None:
        calls.append(args)
        if "concat" in args:
            list_file = args[args.index("-i") + 1]
            with Path(list_file).open() as handle:
                joins.append(handle.read().splitlines())

    monkeypatch.setattr("sxm.player.utils.subprocess.run", fake_run)
    monkeypatch.setattr("sxm.player.utils.probe_duration", lambda _path: 5.0)
    chunk_one = tmp_path / "one.m4a"
    chunk_two = tmp_path / "two.m4a"
    chunk_one.write_bytes(b"x")
    chunk_two.write_bytes(b"x")
    output = str(tmp_path / "out.m4a")

    result = splice_files([(str(chunk_one), 0, 90), (str(chunk_two), 0, 90)], output)

    assert result == output
    # two piece splices plus one join
    assert len(calls) == 3
    join_args = " ".join(calls[2])
    assert "-f concat -safe 0" in join_args
    assert "-c:a copy" in join_args
    assert "aac_adtstoasc" not in join_args
    # the concat list names the two pieces, in order
    assert len(joins) == 1
    pieces = [line.split("'")[1] for line in joins[0]]
    assert [Path(piece).name for piece in pieces] == [
        "piece-0.m4a",
        "piece-1.m4a",
    ]
    # the scratch dir is gone once the join returns
    assert not Path(pieces[0]).parent.exists()


def test_splice_files_returns_none_when_a_piece_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test splice_files returning None when a piece fails."""

    # a failed piece or join surfaces as None, not an exception, and the
    # temp dir still gets cleaned up
    def failing_run(args: list[str], check: bool, stderr: int) -> None:
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr("sxm.player.utils.subprocess.run", failing_run)
    chunk = tmp_path / "one.m4a"
    chunk.write_bytes(b"x")
    output = str(tmp_path / "out.m4a")

    assert splice_files([(str(chunk), 0, 90), (str(chunk), 0, 90)], output) is None


def test_splice_file_passes_a_quoted_path_as_one_argument(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test splice_file passing a quoted path as one argument."""
    # titles like `Turn Me On "Mr. Deadman"` put quotes in the output path;
    # the argv list carries the whole path as a single argument
    calls = []

    def fake_run(args: list[str], check: bool, stderr: int) -> None:
        calls.append(args)

    monkeypatch.setattr("sxm.player.utils.subprocess.run", fake_run)
    monkeypatch.setattr("sxm.player.utils.probe_duration", lambda _path: 5.0)
    source = tmp_path / "in.aac"
    source.write_bytes(b"x")
    output = str(tmp_path / 'Turn Me On "Mr. Deadman".m4a')

    assert splice_file(str(source), output, 5, 10) == output
    assert output in calls[0]
    assert "-c:a" in calls[0]


def test_splice_file_drops_an_output_with_no_media(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Test splice_file deleting an output that holds no media."""

    # ffmpeg exits 0 for a window past the end of its input and leaves
    # a container with no audio in it
    def empty_run(args: list[str], check: bool, stderr: int) -> None:
        Path(args[-1]).write_bytes(b"x" * 258)

    monkeypatch.setattr("sxm.player.utils.subprocess.run", empty_run)
    monkeypatch.setattr("sxm.player.utils.probe_duration", lambda _path: None)
    source = tmp_path / "in.aac"
    source.write_bytes(b"x")
    output = tmp_path / "out.m4a"

    assert splice_file(str(source), str(output), 5000, 5600) is None
    assert not output.exists()
    assert "spliced file holds no media" in caplog.text


def test_splice_file_logs_why_ffmpeg_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Test splice_file logging the reason ffmpeg gave for a failure."""

    def failing_run(args: list[str], check: bool, stderr: int) -> None:
        assert stderr == subprocess.PIPE
        raise subprocess.CalledProcessError(
            1, args, stderr=b"Error opening input: End of file\n"
        )

    monkeypatch.setattr("sxm.player.utils.subprocess.run", failing_run)
    source = tmp_path / "in.aac"
    source.write_bytes(b"x")

    assert splice_file(str(source), str(tmp_path / "out.m4a"), 5, 10) is None
    assert "failed to split file: Error opening input: End of file" in caplog.text


def test_splice_file_logs_a_missing_ffmpeg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Test splice_file logging the launch error when ffmpeg is missing."""

    def failing_run(args: list[str], check: bool, stderr: int) -> None:
        raise FileNotFoundError(2, "No such file or directory", args[0])

    monkeypatch.setattr("sxm.player.utils.subprocess.run", failing_run)
    source = tmp_path / "in.aac"
    source.write_bytes(b"x")

    assert splice_file(str(source), str(tmp_path / "out.m4a"), 5, 10) is None
    assert "failed to split file: [Errno 2] No such file or directory" in caplog.text


def test_probe_duration_passes_a_quoted_path_as_one_argument(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test probe_duration passing a quoted path as one argument."""
    # ffprobe has no `-nostdin` (that is an ffmpeg option); stdin is detached
    # instead, and paths with quotes travel as a single argv entry
    calls = []

    class _Result:
        stdout = b"12.5\n"

    def fake_run(args: list[str], **kwargs: Any) -> _Result:
        calls.append((args, kwargs))
        return _Result()

    monkeypatch.setattr("sxm.player.utils.subprocess.run", fake_run)
    media = str(tmp_path / 'Turn Me On "Mr. Deadman".m4a')

    assert probe_duration(media) == 12.5
    args, kwargs = calls[0]
    assert args == [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "csv=p=0",
        media,
    ]
    assert kwargs["stdin"] is subprocess.DEVNULL
