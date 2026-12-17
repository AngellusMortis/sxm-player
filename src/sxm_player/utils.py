import contextlib
import logging
import os
import select
import shlex
import subprocess  # nosec
import sys
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import List, Optional, Union, cast

import psutil
import structlog
from rich.logging import RichHandler
from rich.text import Text
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.orm.session import Session
from sxm.models import XMArt, XMImage

from sxm_player.models import DBEpisode, DBSong

ACTIVE_PROCESS_STATUSES = [
    psutil.STATUS_RUNNING,
    psutil.STATUS_SLEEPING,
    psutil.STATUS_DISK_SLEEP,
]
FS_DATETIME_FORMAT = "%Y%m%d-%H%M%S%z"


# third-party loggers that are noisier than the player's INFO root level,
# keyed by the level each logger is capped at. Routine chatter stays hidden
# (httpx logs one line per HTTP request at INFO) while warnings and errors
# remain visible
unrelated_loggers = {
    "httpx": logging.WARNING,
    "httpcore": logging.INFO,
    "urllib3.connectionpool": logging.INFO,
}

logger = logging.getLogger("sxm_player.utils")


def init_db(
    base_folder: str,
    cleanup: Optional[bool] = True,
    reset: Optional[bool] = False,
) -> Session:
    """Initializes song database connection"""

    from .models import Base

    Path(base_folder).mkdir(exist_ok=True, parents=True)

    song_db = os.path.join(base_folder, "songs.db")

    if reset and Path(song_db).exists():
        logger.info("Reseting database...")
        Path(song_db).unlink()

    db_engine = create_engine(f"sqlite:///{song_db}")
    Base.metadata.create_all(db_engine)
    db_session = sessionmaker(bind=db_engine)()

    if cleanup:
        removed = 0
        for song in db_session.query(DBSong).all():
            # cast: ty sees the declarative Column descriptor type, not the
            # attribute's runtime value type
            if not Path(cast(str, song.file_path)).exists():
                removed += 1
                db_session.delete(song)

        for show in db_session.query(DBEpisode).all():
            if not Path(cast(str, show.file_path)).exists():
                removed += 1
                db_session.delete(show)

        if removed > 0:
            logger.warning(f"deleted missing songs/shows: {removed}")
            db_session.commit()

    logger.info("Database initalized")
    return db_session


def get_art_url_by_size(arts: List[XMArt], size: str) -> Optional[str]:
    for art in arts:
        if isinstance(art, XMImage) and art.size is not None and art.size == size:
            return art.url
    return None


def get_art_thumb_url(arts: List[XMArt]) -> Optional[str]:
    thumb: Optional[str] = None

    for art in arts:
        if (
            isinstance(art, XMImage)
            and art.height is not None
            and art.height > 100
            and art.height < 200
            and art.height == art.width
        ):
            # logo on dark is what we really want
            if art.name == "show logo on dark":
                thumb = art.url
                break
            # but it is not always there, so fallback image
            if art.name == "image":
                thumb = art.url

    return thumb


def get_files(folder: str) -> List[str]:
    """Gets list of files in a folder"""

    dir_list = os.listdir(folder)

    files = []
    for dir_item in dir_list:
        abs_path = os.path.join(folder, dir_item)
        if Path(abs_path).is_file():
            files.append(dir_item)

    return files


def splice_file(
    input_file: str, output_file: str, start_time: int, end_time: int
) -> Union[str, None]:
    """Splices a chunk off of the input file and saves it"""

    ffmpeg_command = 'ffmpeg -y -i "{}" -acodec copy -ss {} -to {} -loglevel fatal "{}"'
    args = shlex.split(
        ffmpeg_command.format(input_file, start_time, end_time, output_file)
    )

    Path(os.path.dirname(output_file)).mkdir(exist_ok=True, parents=True)

    try:
        subprocess.run(args, check=True)  # nosec
    except (subprocess.CalledProcessError, OSError):
        # CalledProcessError: ffmpeg rejected the input. OSError: ffmpeg is
        # not installed or could not be launched — skip this splice instead
        # of letting the failure kill the worker
        logger.exception("failed to split file")
        return None
    else:
        logger.info(f"spliced file: {output_file}")
        return output_file


def create_fs_datetime(dt):
    return dt.strftime(FS_DATETIME_FORMAT)


def from_fs_datetime(dt_string):
    return datetime.strptime(dt_string, FS_DATETIME_FORMAT)


# log line shape shared by the plain console and file handlers: timestamp,
# the process's worker name (set by the runner when spawning), logger name,
# pid, level, message. The worker name replaces the machine's hostname —
# which worker spoke matters more than which host it ran on
LOG_FORMAT = (
    "%(asctime)s %(processName)s %(name)s[%(process)d] %(levelname)s %(message)s"
)


class LogHandlerChoice(str, Enum):
    """Console log format the root logger emits."""

    AUTO = "auto"
    RICH = "rich"
    JSON = "json"
    PLAIN = "plain"


# column width for the rich console's worker name, matched to the widest
# built-in worker name so every line lines up; longer names push their own
# line wider instead of being truncated
RICH_WORKER_WIDTH = len("status_check")
# green/yellow/red/blue are taken by rich's time, warning, error and path
# styling, so the worker column gets cyan
RICH_WORKER_STYLE = "cyan"


class _WorkerRichHandler(RichHandler):
    """
    Rich console handler that renders the speaking process's name.

    Rich's line shows the caller's file:line but not which worker process
    logged, so the name is rendered as a padded, styled column ahead of the
    message — mirroring the identity the other formats carry.
    """

    def render_message(self, record: logging.LogRecord, message: str) -> Text:
        # cast: upstream annotates ConsoleRenderable, but RichHandler always
        # builds the message from a Text internally
        message_text = cast(Text, super().render_message(record, message))
        worker_text = Text.styled(
            # cast: typeshed marks processName optional, but logging always
            # populates it ("MainProcess" for the runner, per-worker otherwise)
            cast(str, record.processName).ljust(RICH_WORKER_WIDTH),
            RICH_WORKER_STYLE,
        )
        return Text.assemble(worker_text, " ", message_text)


def _add_process_metadata(_logger, _method_name, event_dict):
    """structlog processor: stamps pid and worker name on stdlib records."""

    record = event_dict.get("_record")
    if record is not None:
        event_dict["process"] = record.process
        event_dict["worker"] = record.processName
    return event_dict


def _rich_console_handler(level: str) -> logging.Handler:
    handler = _WorkerRichHandler(
        log_time_format="%Y-%m-%d %H:%M:%S",
        rich_tracebacks=True,
    )
    handler.setLevel(level)
    return handler


def _json_console_handler(level: str) -> logging.Handler:
    formatter = structlog.stdlib.ProcessorFormatter(
        processor=structlog.processors.JSONRenderer(),
        foreign_pre_chain=[
            structlog.stdlib.add_log_level,
            structlog.stdlib.add_logger_name,
            structlog.processors.TimeStamper(fmt="iso"),
            _add_process_metadata,
        ],
    )
    handler = logging.StreamHandler()
    handler.setLevel(level)
    handler.setFormatter(formatter)
    return handler


def _plain_console_handler(level: str) -> logging.Handler:
    handler = logging.StreamHandler()
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    return handler


def _default_console_handler(level: str) -> logging.Handler:
    # an attached terminal gets rich's human-friendly rendering; piped
    # output goes to JSON so log tools can consume the lines
    if sys.stderr.isatty():
        return _rich_console_handler(level)
    return _json_console_handler(level)


def configure_root_logger(
    level: str,
    log_file: Optional[Path] = None,
    log_handler: LogHandlerChoice = LogHandlerChoice.AUTO,
):
    root_logger = logging.getLogger()
    if len(root_logger.handlers) == 0:
        # the handler levels only gate what a handler accepts; the root
        # logger's own level must drop below WARNING too or INFO records
        # are dropped before reaching any handler
        root_logger.setLevel(level)
        if log_file is not None:
            fh = logging.FileHandler(log_file)
            formatter = logging.Formatter(LOG_FORMAT)
            fh.setLevel(level)
            fh.setFormatter(formatter)
            root_logger.addHandler(fh)

        # a str mixin keeps the enum member comparable with its plain
        # value, which is what click/click's choice validation checks the
        # option default against
        if log_handler == LogHandlerChoice.AUTO:
            console = _default_console_handler(level)
        elif log_handler == LogHandlerChoice.RICH:
            console = _rich_console_handler(level)
        elif log_handler == LogHandlerChoice.JSON:
            console = _json_console_handler(level)
        else:
            console = _plain_console_handler(level)
        root_logger.addHandler(console)

    for name, cap in unrelated_loggers.items():
        logging.getLogger(name).setLevel(cap)


class FFmpeg:
    command: str
    process: Optional[subprocess.Popen] = None

    _stderr_poll: Optional[select.poll] = None

    # mixed into workers, which own the logger; declaring the attribute
    # here lets the ffmpeg lifecycle log through the worker's logger
    _log: logging.Logger

    def start_ffmpeg(self) -> None:
        self._log.info(f"ffmpeg starting: {self.command}")
        ffmpeg_args = shlex.split(self.command)

        self.process = subprocess.Popen(ffmpeg_args, stderr=subprocess.PIPE)  # nosec

        self._stderr_poll = select.poll()

        if self.process.stderr is not None:
            self._stderr_poll.register(self.process.stderr, select.POLLIN)

    def check_process(self) -> bool:
        if self.process is None:
            return False

        process = psutil.Process(self.process.pid)
        status = process.status()

        return status in ACTIVE_PROCESS_STATUSES

    def stop_ffmpeg(self) -> None:
        if self.process is None:
            return

        self._log.info(f"ffmpeg stopping (pid {self.process.pid})")

        if self._stderr_poll is not None and self.process.stderr is not None:
            # drop the watcher before kill/communicate close the pipe, so
            # the poll object does not hold a dead fd; read_errors already
            # releases it when it drains the pipe to EOF
            with contextlib.suppress(KeyError):
                self._stderr_poll.unregister(self.process.stderr)

        self.process.kill()
        if self.process.poll() is None:
            self.process.communicate()

        self.process = None

    def read_errors(self) -> List[str]:
        if self.process is None or self._stderr_poll is None:
            return []

        lines: List[str] = []
        while self._stderr_poll.poll(0.1):
            stderr = self.process.stderr
            if stderr is None:
                break

            line = stderr.readline().decode("utf8")
            if not line:
                # EOF: ffmpeg died and closed the pipe. keep watching the
                # fd and poll reports a permanent hangup event, spinning
                # this loop forever — so stop watching it instead
                self._log.info(f"ffmpeg exited (pid {self.process.pid})")
                self._stderr_poll.unregister(stderr)
                break
            lines.append(line)

        return lines
