"""Provide utility helpers for the player."""

from __future__ import annotations

import contextlib
import logging
import logging.handlers
import os
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import psutil
import structlog
from rich.logging import RichHandler
from rich.text import Text
from sqlalchemy import MetaData, create_engine, event, inspect, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool
from typing_extensions import override  # noqa: UP035  # typing.override is 3.12+, floor is 3.11

from sxm.models import XMImage
from sxm.player.models import DBEpisode, DBSong

if TYPE_CHECKING:
    from collections.abc import MutableMapping

    from sqlalchemy.engine import Engine
    from sqlalchemy.engine.interfaces import DBAPIConnection
    from sqlalchemy.orm.session import Session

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


# seconds to let a stopped ffmpeg flush and exit on its own before a
# hard kill; an mp4 container only writes its moov atom at a clean
# shutdown, so an immediate kill would leave the file unusable
FFMPEG_STOP_TIMEOUT = 3.0

# sqlite files that make up the song database alongside songs.db; they
# must be removed together when the database is reset
SQLITE_DB_SUFFIXES = ("", "-wal", "-shm")
# seconds sqlite waits for a competing writer before failing the commit;
# each processor owns its own process-local connection
SQLITE_CONNECT_TIMEOUT = 10.0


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


def _add_missing_columns(db_engine: Engine, metadata: MetaData) -> None:
    """
    Add columns an older database file predates.

    ``create_all`` only creates missing tables, so a database from before a
    column was added keeps its old shape and the first ORM query against the
    new column fails. Columns added this way must be nullable (or carry a
    server default), which matches every column added since the first
    release.
    """
    inspector = inspect(db_engine)

    preparer = db_engine.dialect.identifier_preparer

    for table in metadata.sorted_tables:
        if not inspector.has_table(table.name):
            continue

        existing = {column["name"] for column in inspector.get_columns(table.name)}

        for column in table.columns:
            if column.name in existing:
                continue

            if column.nullable is False and column.server_default is None:
                msg = (
                    f"cannot add non-null column {table.name}.{column.name} "
                    "without a server default"
                )
                raise ValueError(msg)

            type_sql = column.type.compile(db_engine.dialect)
            with db_engine.begin() as connection:
                connection.execute(
                    text(
                        f"ALTER TABLE {preparer.format_table(table)} "
                        f"ADD COLUMN {preparer.format_column(column)} {type_sql}"
                    )
                )
            logger.warning(
                "added missing database column: %s.%s", table.name, column.name
            )


def init_db(
    base_folder: str,
    *,
    cleanup: bool | None = True,
    reset: bool | None = False,
) -> Session:
    """Initialize song database connection."""
    from sxm.player.models import Base  # noqa: PLC0415

    Path(base_folder).mkdir(exist_ok=True, parents=True)

    song_db = Path(base_folder) / "songs.db"

    if reset is True and Path(song_db).exists():
        logger.info("Reseting database...")
        for suffix in SQLITE_DB_SUFFIXES:
            Path(f"{song_db}{suffix}").unlink(missing_ok=True)

    db_engine = create_engine(
        f"sqlite:///{song_db}",
        # NullPool matches Home Assistant's file-backed sqlite setup: no
        # connection is shared across threads, each checkout opens fresh
        poolclass=NullPool,
        connect_args={"timeout": SQLITE_CONNECT_TIMEOUT},
    )

    @event.listens_for(db_engine, "connect")
    def _tune_sqlite_connection(
        dbapi_connection: DBAPIConnection, _record: object
    ) -> None:
        # per-connection pragmas, mirroring Home Assistant's sqlite dialect
        # setup: WAL lets readers proceed during a writer's commit, NORMAL
        # keeps commits durable across process death without an fsync storm,
        # and the 16MB page cache covers the processor's catalog scans
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA cache_size=-16384")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()

    Base.metadata.create_all(db_engine)
    _add_missing_columns(db_engine, Base.metadata)
    db_session = sessionmaker(bind=db_engine)()

    if cleanup is True:
        removed = 0
        # stored paths are relative to the database's folder; joining keeps
        # absolute paths absolute, so rows predating that convention still
        # resolve
        db_folder = Path(base_folder)
        for song in db_session.query(DBSong).all():
            # cast: ty sees the declarative Column descriptor type, not the
            # attribute's runtime value type
            if not (db_folder / cast("str", song.file_path)).exists():
                removed += 1
                db_session.delete(song)

        for show in db_session.query(DBEpisode).all():
            if not (db_folder / cast("str", show.file_path)).exists():
                removed += 1
                db_session.delete(show)

        if removed > 0:
            logger.warning("deleted missing songs/shows: %s", removed)
            db_session.commit()

    logger.info("Database initalized")
    return db_session


def prepare_db(processed_folder: str, *, reset: bool = False) -> None:
    """
    Run once-per-run song database housekeeping.

    Spawning processors run this reset and missing-file cleanup once, in the
    parent, before any worker opens its own connection; a worker running it
    per-process would unlink songs.db underneath another process's open
    connection.
    """
    db_session = init_db(processed_folder, cleanup=True, reset=reset)

    db_session.close()
    # cast: get_bind also allows a Connection, but init_db always binds an
    # engine and only the engine has dispose()
    cast("Engine", db_session.get_bind()).dispose()


def rebase_db_paths(processed_folder: str, old_root: str) -> int:
    """
    Rebases stored file paths onto the database's folder.

    Rows rooted at ``old_root`` — the folder a previous run stored its
    files in — are rewritten relative to ``processed_folder``, where
    ``songs.db`` lives, so the catalog keeps resolving after the output
    tree moves. Already-relative rows and rows under any other root are
    left untouched. Returns the number of rows rebased.
    """
    old_root = str(Path(old_root).resolve())

    db_session = init_db(processed_folder, cleanup=False)
    rebased = 0

    for song in db_session.query(DBSong).all():
        path = cast("str", song.file_path)
        if not path.startswith(f"{old_root}{os.sep}"):
            continue
        # ty sees the declarative Column descriptor type, not the
        # attribute's runtime value type
        song.file_path = os.path.relpath(  # type: ignore[ty:invalid-assignment]
            path, old_root
        )
        rebased += 1

    for show in db_session.query(DBEpisode).all():
        path = cast("str", show.file_path)
        if not path.startswith(f"{old_root}{os.sep}"):
            continue
        # ty sees the declarative Column descriptor type, not the
        # attribute's runtime value type
        show.file_path = os.path.relpath(  # type: ignore[ty:invalid-assignment]
            path, old_root
        )
        rebased += 1

    if rebased > 0:
        db_session.commit()
        logger.warning("rebased file paths onto the song database: %s", rebased)
    db_session.close()
    # cast: get_bind also allows a Connection, but init_db always binds an
    # engine and only the engine has dispose()
    cast("Engine", db_session.get_bind()).dispose()
    return rebased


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


def ffmpeg_audio_options(filename: str) -> str:
    """
    Build the ffmpeg codec options an output filename needs to keep.

    SXM's source audio intact.

    SXM's HLS segments are raw AAC in ADTS framing. Recordings therefore
    default to a bit-exact copy: `.aac` and `.ts` containers hold ADTS
    as-is, while `.m4a` requires the `aac_adtstoasc` bitstream filter to
    repack the framing into the form the mp4 container mandates. MP3
    cannot hold AAC, so `.mp3` re-encodes at the highest distribution
    bitrate. Unknown extensions pass no options and let ffmpeg pick.
    """
    ext = Path(filename).suffix.lower()

    if ext in (".aac", ".ts"):
        return "-c:a copy"
    if ext == ".m4a":
        return "-c:a copy -bsf:a aac_adtstoasc"
    if ext == ".mp3":
        return f"-c:a libmp3lame -b:a {MP3_BITRATE}"
    return ""


def probe_duration(media_file: str) -> float | None:
    """
    Real play time of a media file in seconds, or None if unreadable.

    A file's name can promise more media than it holds (a recorder restart
    truncates its output), so anything mapping a time window onto media on
    disk should measure the media instead of trusting the name.
    """
    args = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "csv=p=0",
        media_file,
    ]

    try:
        result = subprocess.run(  # noqa: S603
            args, stdin=subprocess.DEVNULL, capture_output=True, check=True
        ).stdout.strip()
        return float(result)
    except (ValueError, subprocess.CalledProcessError, OSError):
        # ValueError: ffprobe printed something other than a number.
        # CalledProcessError: ffprobe rejected the file. OSError: ffprobe
        # is not installed or could not be launched
        logger.warning("could not probe duration of %s", path_uri(media_file))
        return None


def _ffmpeg_reason(ex: Exception) -> str:
    """Return what ffmpeg printed before it failed, or the error itself."""
    stderr = getattr(ex, "stderr", None)
    if stderr:
        return str(stderr.decode(errors="replace").strip())
    return str(ex)


def splice_file(
    input_file: str, output_file: str, start_time: int, end_time: int
) -> str | None:
    """Splices a chunk off of the input file and saves it."""
    # a splice always copies the audio: raw ADTS input needs aac_adtstoasc
    # to land in an mp4-family container, but the same filter errors on the
    # already-repacked AAC an `.m4a` input holds — and a raw ADTS output
    # (`.aac`) must stay ADTS unfiltered
    audio_options = ["-c:a", "copy"]
    input_ext = Path(input_file).suffix.lower()
    output_ext = Path(output_file).suffix.lower()
    if input_ext == ".aac" and output_ext in (".m4a", ".mp4", ".mov", ".m4b"):
        audio_options += ["-bsf:a", "aac_adtstoasc"]

    # an argv list, not a shell-quoted string: titles with quotes in them
    # (e.g. `Turn Me On "Mr. Deadman"`) would otherwise split mid-argument
    args = [
        "ffmpeg",
        "-nostdin",
        "-y",
        "-loglevel",
        "error",
        "-i",
        input_file,
        *audio_options,
        "-ss",
        str(start_time),
        "-to",
        str(end_time),
        output_file,
    ]

    Path(Path(output_file).parent).mkdir(exist_ok=True, parents=True)

    try:
        subprocess.run(args, check=True, stderr=subprocess.PIPE)  # noqa: S603
    except (subprocess.CalledProcessError, OSError) as ex:
        # CalledProcessError: ffmpeg rejected the input. OSError: ffmpeg is
        # not installed or could not be launched — skip this splice instead
        # of letting the failure kill the worker
        reason = _ffmpeg_reason(ex)
        logger.exception("failed to split file: %s", reason)
        return None

    # ffmpeg exits 0 when the window lies past the end of the input and
    # leaves a file with no audio
    if probe_duration(output_file) is None:
        logger.warning("spliced file holds no media: %s", path_uri(output_file))
        if Path(output_file).exists():
            Path(output_file).unlink()
        return None

    logger.info("spliced file: %s", path_uri(output_file))
    return output_file


def splice_files(windows: list[tuple[str, int, int]], output_file: str) -> str | None:
    """
    Splices one continuous cut out of ordered media chunk windows.

    A cut longer than a single archive chunk arrives as one window per
    chunk, each on that chunk's own timeline. Each window is spliced off
    with a stream copy, then the pieces are stitched by the concat
    demuxer — a straight copy again, keeping the source audio bit-exact.
    """
    temp_dir = tempfile.mkdtemp(prefix="sxm_splice_")

    try:
        pieces: list[str] = []
        for i, (input_file, start_time, end_time) in enumerate(windows):
            ext = Path(input_file).suffix
            piece = str(Path(temp_dir) / f"piece-{i}{ext}")
            if splice_file(input_file, piece, start_time, end_time) is None:
                return None
            pieces.append(piece)

        list_file = Path(temp_dir) / "concat.txt"
        with Path(list_file).open("w") as handle:
            for piece in pieces:
                # a single quote inside the concat list's quoting closes the
                # string: escape it the way the concat demuxer expects
                escaped = piece.replace("'", "'\\''")
                handle.write(f"file '{escaped}'\n")

        # pieces share a codec and container, so a plain copy joins them;
        # each keeps the framing splice_file gave it
        args = [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-loglevel",
            "error",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(list_file),
            "-c:a",
            "copy",
            output_file,
        ]

        Path(Path(output_file).parent).mkdir(exist_ok=True, parents=True)
        subprocess.run(args, check=True, stderr=subprocess.PIPE)  # noqa: S603
    except (subprocess.CalledProcessError, OSError) as ex:
        # CalledProcessError: ffmpeg rejected a piece or the join. OSError:
        # ffmpeg is not installed or could not be launched
        reason = _ffmpeg_reason(ex)
        logger.exception("failed to join spliced files: %s", reason)
        return None
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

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


class FFmpeg:
    """Run ffmpeg as a subprocess."""

    command: str
    process: subprocess.Popen[bytes] | None = None

    _stderr_poll: select.poll | None = None

    # whether a stop waits for ffmpeg to finalize its output. A worker
    # whose outputs carry no trailer turns it off
    _finalize_output: bool = True

    # mixed into workers, which own the logger; declaring the attribute
    # here lets the ffmpeg lifecycle log through the worker's logger
    _log: logging.Logger

    def start_ffmpeg(self) -> None:
        """Start the ffmpeg process."""
        self._log.info("ffmpeg starting: %s", self.command)
        ffmpeg_args = shlex.split(self.command)

        # own process group so a stop signals the whole subtree: a child
        # of a wrapper command would otherwise hold the stderr pipe open
        # after the direct process is gone, stalling communicate()
        self.process = subprocess.Popen(  # noqa: S603
            ffmpeg_args, stderr=subprocess.PIPE, start_new_session=True
        )

        self._stderr_poll = select.poll()

        if self.process.stderr is not None:
            self._stderr_poll.register(self.process.stderr, select.POLLIN)

    def check_process(self) -> bool:
        """
        Return whether this worker's ffmpeg child is still alive.

        ``Popen.poll`` decides instead of a psutil status snapshot: the
        kernel answer for one's own child cannot misread a live process
        as dead (the psutil status allow-list misses exotic states), and
        it reaps a just-exited child so no zombie lingers.
        """
        if self.process is None:
            return False

        return self.process.poll() is None

    def _signal_ffmpeg(self, signal_num: int) -> None:
        """
        Signals the ffmpeg process group (ffmpeg is started as its own.

        session leader, so its pid is the group id).
        """
        if self.process is None:
            return

        with contextlib.suppress(ProcessLookupError):
            # the whole group already exited
            os.killpg(self.process.pid, signal_num)

    def stop_ffmpeg(self) -> None:
        """Stop the ffmpeg process."""
        if self.process is None:
            return

        self._log.info("ffmpeg stopping (pid %s)", self.process.pid)

        if self._stderr_poll is not None and self.process.stderr is not None:
            # drop the watcher before kill/communicate close the pipe, so
            # the poll object does not hold a dead fd; read_errors already
            # releases it when it drains the pipe to EOF
            with contextlib.suppress(KeyError):
                self._stderr_poll.unregister(self.process.stderr)

        stopped = False
        if self._finalize_output:
            # a graceful stop lets ffmpeg finalize its output (an mp4
            # container only writes its moov atom at a clean shutdown);
            # escalate to a hard kill if it does not exit within the window
            self._signal_ffmpeg(signal.SIGTERM)
            try:
                self.process.communicate(timeout=FFMPEG_STOP_TIMEOUT)
                stopped = True
            except subprocess.TimeoutExpired:
                self._log.warning(
                    "ffmpeg did not stop gracefully in %gs, killing (pid %s)",
                    FFMPEG_STOP_TIMEOUT,
                    self.process.pid,
                )

        if not stopped:
            self._signal_ffmpeg(signal.SIGKILL)
            try:
                self.process.communicate(timeout=FFMPEG_STOP_TIMEOUT)
            except subprocess.TimeoutExpired:
                # a descendant that escaped the process group still holds
                # the stderr pipe open; reap ffmpeg and stop waiting
                self.process.wait()
                if self.process.stderr is not None:
                    self.process.stderr.close()

        self.process = None

    def read_errors(self) -> list[str]:
        """Read ffmpeg stderr lines."""
        if self.process is None or self._stderr_poll is None:
            return []

        lines: list[str] = []
        while self._stderr_poll.poll(0.1):
            stderr = self.process.stderr
            if stderr is None:
                break

            line = stderr.readline().decode("utf8")
            if not line:
                # EOF: ffmpeg died and closed the pipe. keep watching the
                # fd and poll reports a permanent hangup event, spinning
                # this loop forever — so stop watching it instead
                self._log.info("ffmpeg exited (pid %s)", self.process.pid)
                self._stderr_poll.unregister(stderr)
                break
            lines.append(line)

        return lines
