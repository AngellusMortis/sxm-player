import logging
from datetime import datetime
from multiprocessing import current_process
from pathlib import Path

from sxm_player.models import DBEpisode, DBSong
from sxm_player.utils import (
    LOG_FORMAT,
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
