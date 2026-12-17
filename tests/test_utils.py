import json
import logging
from datetime import datetime
from multiprocessing import current_process
from pathlib import Path

import structlog
from rich.logging import RichHandler

from sxm_player.models import DBEpisode, DBSong
from sxm_player.utils import (
    LOG_FORMAT,
    RICH_WORKER_STYLE,
    RICH_WORKER_WIDTH,
    LogHandlerChoice,
    configure_root_logger,
    init_db,
    unrelated_loggers,
)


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


def test_configure_root_logger_caps_noisy_third_party_loggers():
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


def test_log_format_carries_the_process_name():
    # every log line names the speaking process -- the runner labels itself
    # "runner" and each worker process carries its worker name -- instead of
    # the machine's hostname, so lines from parallel workers are
    # distinguishable without memorizing pids
    assert "%(processName)s" in LOG_FORMAT
    assert "%(hostname)s" not in LOG_FORMAT

    line = logging.Formatter(LOG_FORMAT).format(
        logging.LogRecord("sxm_player.sxm", logging.INFO, __file__, 1, "hi", None, None)
    )

    assert current_process().name in line
    assert "sxm_player.sxm" in line
    assert line.endswith("INFO hi")


class _FakeStream:
    """Stand-in terminal/pipe for testing TTY detection."""

    def __init__(self, tty: bool):
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


def _isolated_root():
    """Detaches the root logger's handlers so configure_root_logger installs its own."""

    root = logging.getLogger()
    saved = root.handlers[:]
    root.handlers[:] = []
    return root, saved


def test_json_console_handler_renders_machine_readable_lines():
    # piped output goes to JSON so log tools can consume the lines; each
    # line carries the event, level, logger and which worker process spoke
    root, saved = _isolated_root()

    try:
        configure_root_logger("INFO", log_handler=LogHandlerChoice.JSON)
        console = root.handlers[-1]

        record = logging.LogRecord(
            "sxm_player.sxm", logging.INFO, __file__, 1, "hello", None, None
        )
        line = json.loads(console.format(record))

        assert line["event"] == "hello"
        assert line["level"] == "info"
        assert line["logger"] == "sxm_player.sxm"
        assert line["worker"] == current_process().name
        assert isinstance(line["process"], int)
        assert "timestamp" in line
    finally:
        root.handlers[:] = saved


def test_plain_console_handler_keeps_the_log_format():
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
            "sxm_player.sxm", logging.INFO, __file__, 1, "hi", None, None
        )
        assert console.format(record) == logging.Formatter(LOG_FORMAT).format(record)
    finally:
        root.handlers[:] = saved


def test_rich_console_handler_renders_worker_name_column():
    # rich's line shows the caller's file:line but not which worker
    # process logged, so the handler renders the process name as a
    # padded, styled column ahead of the message
    root, saved = _isolated_root()

    try:
        configure_root_logger("INFO", log_handler=LogHandlerChoice.RICH)
        console = root.handlers[-1]
        assert isinstance(console, RichHandler)

        record = logging.LogRecord(
            "sxm_player.sxm", logging.INFO, __file__, 1, "hi", None, None
        )
        rendered = console.render_message(record, "hi")

        assert rendered.plain == f"{current_process().name:<{RICH_WORKER_WIDTH}} hi"

        worker_span = next(
            span
            for span in rendered.spans
            if span.start == 0 and span.end == RICH_WORKER_WIDTH
        )
        assert worker_span.style == RICH_WORKER_STYLE
    finally:
        root.handlers[:] = saved


def test_auto_console_follows_the_terminal(monkeypatch):
    # auto renders rich on a terminal and falls back to JSON when piped
    root, saved = _isolated_root()

    try:
        monkeypatch.setattr("sxm_player.utils.sys.stderr", _FakeStream(True))
        configure_root_logger("INFO")
        assert isinstance(root.handlers[-1], RichHandler)
        root.handlers[:] = []

        monkeypatch.setattr("sxm_player.utils.sys.stderr", _FakeStream(False))
        configure_root_logger("INFO")
        assert isinstance(
            root.handlers[-1].formatter, structlog.stdlib.ProcessorFormatter
        )
    finally:
        root.handlers[:] = saved


def test_init_db_reset_drops_existing_database(tmp_path, caplog):
    # reset=True discards an existing songs.db before rebuilding it, so the
    # processed-songs history starts from a clean slate
    caplog.set_level(logging.INFO)
    media = _media(tmp_path)

    first = init_db(str(tmp_path / "db"), cleanup=False)
    first.add(_song("song-1", media))
    first.commit()
    first.close()

    second = init_db(str(tmp_path / "db"), reset=True, cleanup=False)

    assert second.query(DBSong).all() == []
    assert "Reseting database" in caplog.text
    second.close()


def test_init_db_cleanup_prunes_rows_with_missing_files(tmp_path, caplog):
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
