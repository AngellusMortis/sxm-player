"""Provide utility helpers for the player."""

from __future__ import annotations

import logging
import logging.handlers
import socket
import sys
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast, override

import av
import psutil
import structlog
from rich.logging import RichHandler
from rich.text import Text

from sxm.api.av import probe_duration as _probe_duration
from sxm.api.av import splice as _splice
from sxm.api.av import splice_concat as _splice_concat
from sxm.models import XMImage
from sxm.player.db import init_db, prepare_db, rebase_db_paths

if TYPE_CHECKING:
    from collections.abc import MutableMapping

ACTIVE_PROCESS_STATUSES = [
    psutil.STATUS_RUNNING,
    psutil.STATUS_SLEEPING,
    psutil.STATUS_DISK_SLEEP,
]
FS_DATETIME_FORMAT = "%Y%m%d-%H%M%S%z"


class AudioFormat(StrEnum):
    """Container player recordings and archives are written in."""

    M4A = "m4a"
    AAC = "aac"
    MP3 = "mp3"

    @property
    def stream_ext(self) -> str:
        """
        Extension of the rolling stream buffer.

        The buffer must stay readable while the recorder appends to it, so
        the M4A format keeps a raw ADTS `.aac` buffer (an mp4 container only
        writes its moov atom at shutdown); only MP3 keeps an MP3 buffer.
        """
        return "mp3" if self is AudioFormat.MP3 else "aac"


# bitrate for MP3 transcodes (`--format mp3`); 320k is the highest
# constant bitrate commonly decoded by music players
MP3_BITRATE = "320k"
# padding added before a cut's splice window: over-capture a few seconds
# rather than clip the start of a song/show
CUT_PADDING = timedelta(seconds=20)
# SXM's air_time metadata runs ahead of the actual audio by roughly 22s
# (measured range 20-22.5s), so a cut's media sits this far after its
# stamped time
METADATA_LEAD = timedelta(seconds=22)
# tail padding is deliberately much larger than the head padding: the
# measured lead drifts to ~32s and SXM's duration metadata can
# under-report a track by ~15s, so the tail must absorb both to keep the
# whole song intact; an over-long tail is cheap, a clipped song is lost
CUT_TAIL_PADDING = timedelta(seconds=60)
# XTRA cut timestamps are the exact start of their clip on the stitched
# timeline, so no metadata lead applies; the pads only absorb a couple
# of seconds of stream-anchor jitter around the clip boundary
XTRA_HEAD_PAD = timedelta(seconds=5)
XTRA_TAIL_PAD = timedelta(seconds=5)


def find_free_port(ip: str, *, udp: bool = False) -> int:
    """
    Binds a temporary socket to an OS-assigned port and returns the port.

    Used for ``--port 0`` coexistence: each sxm player instance picks a
    free TCP port for its HTTP proxy (and a free UDP port per playback
    stream) instead of colliding with a concurrently running instance.
    The probe socket is closed before the caller binds for real, so a
    brief race window remains between probe and use.
    """
    sock_type = socket.SOCK_DGRAM if udp else socket.SOCK_STREAM

    with socket.socket(socket.AF_INET, sock_type) as sock:
        sock.bind((ip, 0))
        return int(sock.getsockname()[1])


def is_port_in_use(ip: str, port: int) -> bool:
    """
    Return whether a TCP port already has a listener.

    Advisory preflight for an explicit ``--port``: binding the real
    server port is what actually decides, so a true answer here can
    still lose the race moments later.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            # REUSEADDR ignores a previous instance's TIME_WAIT leftovers
            # but still refuses a port with an active listener
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((ip, port))
    except OSError:
        return True
    return False


# third-party loggers that are noisier than the player's INFO root level,
# keyed by the level each logger is capped at. Routine chatter stays hidden
# (httpx logs one line per HTTP request at INFO) while warnings and errors
# remain visible
unrelated_loggers = {
    "httpx": logging.WARNING,
    "httpcore": logging.INFO,
    "urllib3.connectionpool": logging.INFO,
}

logger = logging.getLogger("sxm.player.utils")


# re-exported here so existing callers keep importing the database
# helpers from utils; they live in sxm.player.db
__all__ = ["init_db", "prepare_db", "rebase_db_paths"]


def get_art_thumb_url(arts: list[XMImage]) -> str | None:
    """
    Return the square `tile_aspect_1x1` artwork url, falling back to.

    any other 1x1 aspect tile if the plain tile is missing.
    """
    fallback: str | None = None

    for art in arts:
        if not isinstance(art, XMImage):  # ty: ignore[redundant-condition-strict]  # arts is list[XMImage] but callers pass Any lists
            continue

        if art.name == "tile_aspect_1x1":
            return art.url
        if fallback is None and art.name.endswith("aspect_1x1"):
            fallback = art.url

    return fallback


def get_files(folder: str) -> list[str]:
    """Get list of files in a folder."""
    dir_list = Path(folder).iterdir()

    files = []
    for dir_item in dir_list:
        abs_path = Path(folder) / dir_item.name
        if abs_path.is_file():
            files.append(dir_item.name)

    return files


def probe_duration(media_file: str) -> float | None:
    """
    Real play time of a media file in seconds, or None if unreadable.

    A file's name can promise more media than it holds (a recorder restart
    truncates its output), so anything mapping a time window onto media on
    disk should measure the media instead of trusting the name.
    """
    try:
        return _probe_duration(media_file)
    except av.error.FFmpegError as ex:
        logger.warning("could not probe duration of %s", path_uri(media_file))
        logger.debug("av error: %s", ex)
        return None


def splice_file(
    input_file: str, output_file: str, start_time: int, end_time: int
) -> str | None:
    """
    Splice a chunk off the input file and save it.

    Stream-copies the audio (no re-encode), rebasing each piece's PTS/DTS
    so the output starts at zero. Returns None on an `av` error or when
    the window lies past the end of the input, instead of letting a
    failure kill the worker.
    """
    try:
        result = _splice(input_file, output_file, start_time, end_time)
    except av.error.FFmpegError:
        logger.exception("failed to split file")
        return None
    if result is None:
        logger.warning("spliced file holds no media: %s", path_uri(output_file))
        return None
    logger.info("spliced file: %s", path_uri(output_file))
    return output_file


def splice_files(windows: list[tuple[str, int, int]], output_file: str) -> str | None:
    """
    Splice one continuous cut out of ordered media chunk windows.

    A cut longer than a single archive chunk arrives as one window per
    chunk, each on that chunk's own timeline. Each window is spliced off
    with a stream copy, then the pieces are stitched with per-piece PTS
    rebasing — a straight copy again, keeping the source audio bit-exact.
    """
    try:
        result = _splice_concat(windows, output_file)
    except av.error.FFmpegError:
        logger.exception("failed to join spliced files")
        return None
    if result is None:
        return None
    logger.info("spliced files: %s (%s chunks)", path_uri(output_file), len(windows))
    return output_file


def path_uri(path: str | Path) -> str:
    """Render a filesystem path as a file:// URI so terminals link it."""
    # only whitespace gets percent-encoded. Terminals sniff URLs out of
    # the rendered text and several (GNOME Terminal/VTE among them) end
    # the match at `%`, so a fully-quoted URI (+ as %2B, space as %20)
    # never turns clickable; a bare space would end the sniffed URL
    # early, so it is the one character that still needs escaping
    raw_path = str(Path(path).resolve())
    encoded = "".join(
        "".join(f"%{byte:02X}" for byte in char.encode()) if char.isspace() else char
        for char in raw_path
    )
    return f"file://{encoded}"


def create_fs_datetime(dt: datetime) -> str:
    """Format a datetime for use in file names."""
    return dt.strftime(FS_DATETIME_FORMAT)


def from_fs_datetime(dt_string: str) -> datetime:
    """Parse a file-name datetime string."""
    return datetime.strptime(dt_string, FS_DATETIME_FORMAT)  # noqa: DTZ007


# log line shape shared by the plain console and file handlers: timestamp,
# the process's worker name (set by the runner when spawning), logger name,
# pid, level, message. The worker name replaces the machine's hostname —
# which worker spoke matters more than which host it ran on
LOG_FORMAT = (
    "%(asctime)s %(processName)s %(name)s[%(process)d] %(levelname)s %(message)s"
)
# the log file is rotated this often, and this many rotated files are kept
LOG_ROTATE_INTERVAL = timedelta(hours=24)
LOG_ROTATE_KEEP = 5


class LogHandlerChoice(StrEnum):
    """Console log format the root logger emits."""

    AUTO = "auto"
    RICH = "rich"
    JSON = "json"
    PLAIN = "plain"


class LogFileHandlerChoice(StrEnum):
    """Format the --log-file destination writes; rich is console-only."""

    PLAIN = "plain"
    JSON = "json"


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

    @override
    def render_message(self, record: logging.LogRecord, message: str) -> Text:
        # cast: upstream annotates ConsoleRenderable, but RichHandler always
        # builds the message from a Text internally
        message_text = cast("Text", super().render_message(record, message))
        worker_text = Text.styled(
            # cast: typeshed marks processName optional, but logging always
            # populates it ("MainProcess" for the runner, per-worker otherwise)
            cast("str", record.processName).ljust(RICH_WORKER_WIDTH),
            RICH_WORKER_STYLE,
        )
        return Text.assemble(worker_text, " ", message_text)


def _add_process_metadata(
    _logger: object, _method_name: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """Structlog processor: stamps pid and worker name on stdlib records."""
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


def _json_formatter() -> logging.Formatter:
    """Render stdlib log records as one JSON object per line."""
    return structlog.stdlib.ProcessorFormatter(
        processor=structlog.processors.JSONRenderer(),
        foreign_pre_chain=[
            structlog.stdlib.add_log_level,
            structlog.stdlib.add_logger_name,
            structlog.processors.TimeStamper(fmt="iso"),
            _add_process_metadata,
            # without it the renderer writes the traceback object's repr
            structlog.processors.format_exc_info,
        ],
    )


def _json_console_handler(level: str) -> logging.Handler:
    handler = logging.StreamHandler()
    handler.setLevel(level)
    handler.setFormatter(_json_formatter())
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


def _log_sibling(log_file: Path, label: str) -> Path:
    """Names a log file's sibling: `player.log` becomes `player.<label>.log`."""
    return log_file.with_name(f"{log_file.stem}.{label}{log_file.suffix}")


def keep_previous_log(log_file: Path) -> None:
    """Move the log file an earlier run left to `<base>.previous<.ext>`."""
    if log_file.is_file():
        Path(log_file).replace(_log_sibling(log_file, "previous"))


def rotate_log(log_file: Path) -> None:
    """
    Move the log file to `<base>.1<.ext>` and every older one up a number.

    The newest `LOG_ROTATE_KEEP` rotated files are kept. Processes writing
    through `configure_root_logger` reopen the log file on their next record.
    """
    for number in range(LOG_ROTATE_KEEP - 1, 0, -1):
        rotated = _log_sibling(log_file, str(number))
        if rotated.is_file():
            Path(rotated).replace(_log_sibling(log_file, str(number + 1)))
    if log_file.is_file():
        Path(log_file).replace(_log_sibling(log_file, "1"))


def configure_root_logger(
    level: str,
    log_file: Path | None = None,
    log_handler: LogHandlerChoice | None = LogHandlerChoice.AUTO,
    log_file_handler: LogFileHandlerChoice = LogFileHandlerChoice.JSON,
    file_level: str | None = None,
) -> None:
    """Configure the root logger."""
    root_logger = logging.getLogger()
    if len(root_logger.handlers) == 0:
        # the file handler's level defaults to the console's; --quiet or a
        # --log-file-verbose/--no-log-file-verbose split decouples them
        if file_level is None:
            file_level = level

        # the handler levels only gate what a handler accepts; the root
        # logger's own level must drop below WARNING too or INFO records
        # are dropped before reaching any handler. Only destinations that
        # actually exist contribute: a suppressed console must not let
        # INFO records through to a WARNING-only file (and vice versa)
        destination_levels = []
        if log_handler is not None:
            destination_levels.append(getattr(logging, level))
        if log_file is not None:
            destination_levels.append(getattr(logging, file_level))
        # a fully suppressed setup (--quiet with no --log-file) still sets a
        # level: the logging machinery's last-resort handler keeps WARNING+
        # reachable, and nothing below that is emitted anywhere
        root_logger.setLevel(
            min(destination_levels) if destination_levels else getattr(logging, level)
        )

        if log_file is not None:
            # every worker process writes the file itself, so each one
            # has to notice when the runner rotates it
            fh = logging.handlers.WatchedFileHandler(log_file)
            fh.setLevel(file_level)
            if log_file_handler == LogFileHandlerChoice.JSON:
                fh.setFormatter(_json_formatter())
            else:
                fh.setFormatter(logging.Formatter(LOG_FORMAT))
            root_logger.addHandler(fh)

        # log_handler None means the console is suppressed (--quiet);
        # a str mixin keeps the enum member comparable with its plain
        # value, which is what click/click's choice validation checks the
        # option default against
        if log_handler == LogHandlerChoice.AUTO:
            console = _default_console_handler(level)
        elif log_handler == LogHandlerChoice.RICH:
            console = _rich_console_handler(level)
        elif log_handler == LogHandlerChoice.JSON:
            console = _json_console_handler(level)
        elif log_handler == LogHandlerChoice.PLAIN:
            console = _plain_console_handler(level)
        else:
            console = None
        if console is not None:
            root_logger.addHandler(console)

    for name, cap in unrelated_loggers.items():
        logging.getLogger(name).setLevel(cap)
