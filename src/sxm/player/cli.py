"""CLI commands for the sxm player app (`sxm player` and `sxm server`)."""

from __future__ import annotations

import getpass
import os
import shutil
import sys
from datetime import datetime
from multiprocessing import set_start_method
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import cyclopts
import psutil
from cyclopts import App, CycloptsPanel, Parameter

from sxm import QualitySize
from sxm.api.storage import configure as configure_storage
from sxm.api.storage.paths import files_root
from sxm.player import handlers
from sxm.player.command import PlayerApp, validate_player
from sxm.player.event_queue import EventMessage, EventTypes
from sxm.player.models import PlayerState
from sxm.player.players import BasePlayer
from sxm.player.runner import Runner, WorkerSpec
from sxm.player.utils import (
    ACTIVE_PROCESS_STATUSES,
    AudioFormat,
    LogFileHandlerChoice,
    LogHandlerChoice,
    find_free_port,
    is_port_in_use,
    path_uri,
    prepare_db,
)
from sxm.player.workers import HLSWorker, ServerWorker, StatusWorker

if TYPE_CHECKING:
    import logging

# same flags, prompts, and env vars as the `sxm` CLI, but defined locally:
# the root `sxm.cli` option constants are not part of its documented API
OPTION_USERNAME = Annotated[
    str | None, Parameter(alias="-U", env_var="SXM_USERNAME", help="SXM username")
]
OPTION_PASSWORD = Annotated[
    str | None, Parameter(alias="-P", env_var="SXM_PASSWORD", help="SXM password")
]
OPTION_PORT = Annotated[
    int,
    Parameter(
        alias="-p",
        env_var="SXM_PORT",
        help=(
            "Port to run SXM server on; 0 auto-selects a free port so "
            "multiple sxm instances can coexist"
        ),
    ),
]
OPTION_HOST = Annotated[
    str,
    Parameter(alias="-h", env_var="SXM_HOST", help="IP to bind SXM server to"),
]
OPTION_VERBOSE = Annotated[
    bool, Parameter(alias="-v", env_var="SXM_DEBUG", help="Enable debug logging")
]
OPTION_QUIET = Annotated[
    bool,
    Parameter(
        alias="-q",
        env_var="SXM_QUIET",
        help="Suppress console logging; records still go to --log-file if set",
    ),
]
OPTION_QUALITY = Annotated[
    QualitySize,
    Parameter(
        env_var="SXM_QUALITY",
        help="Sets stream quality.",
        converter=lambda type_, tokens: type_(tokens[0].value),
        choices=[member.value for member in QualitySize],
        show_default=lambda value: value.value,
    ),
]
OPTION_PRECACHE = Annotated[
    bool,
    Parameter(
        negative_alias="-n",
        env_var="SXM_PRECACHE",
        help="Turn off precaching AAC chunks",
    ),
]
OPTION_FORMAT = Annotated[
    AudioFormat,
    Parameter(
        alias="--format",
        env_var="SXM_FORMAT",
        help=(
            "Audio format for recordings: m4a (default, keeps the source AAC "
            "audio), aac (raw ADTS AAC) or mp3 (re-encoded)"
        ),
        converter=lambda type_, tokens: type_(tokens[0].value),
        choices=[member.value for member in AudioFormat],
        show_default=lambda value: value.value,
    ),
]

# every archive recorder resets an overlong stream buffer at this local
# time without the option having to be passed
DEFAULT_STREAM_RESET_TIME = (3, 0)

OPTION_STREAM_RESET_TIME = Annotated[
    str,
    Parameter(
        env_var="SXM_STREAM_RESET_TIME",
        help=(
            "Local HH:MM time to reset overly long archive stream buffers: at "
            "this time each buffer longer than 12 hours restarts so it cannot "
            "grow forever. Pick a low-contention hour; the archive block live "
            "at the reset loses its tail"
        ),
    ),
]
OPTION_ARCHIVE_SONGS = Annotated[
    bool | None,
    Parameter(
        negative_alias="--no-archive-songs",
        env_var="SXM_ARCHIVE_SONGS",
        help="Splice songs out of the archive (off with --no-archive-songs)",
    ),
]
OPTION_ARCHIVE_SHOWS = Annotated[
    bool | None,
    Parameter(
        negative_alias="--no-archive-shows",
        env_var="SXM_ARCHIVE_SHOWS",
        help="Splice shows out of the archive (off with --no-archive-shows)",
    ),
]
# env values are comma-separated; repeat the flag for several show titles
OPTION_ARCHIVE_SHOW_ALLOWLIST = Annotated[
    list[str] | None,
    Parameter(
        env_var="SXM_ARCHIVE_SHOW_ALLOWLIST",
        env_var_split=lambda _hint, value: value.split(","),
        help=(
            "Only splice shows with a matching title (case-insensitive exact "
            "match). Repeatable; mutually exclusive with --archive-show-denylist"
        ),
    ),
]
OPTION_ARCHIVE_SHOW_DENYLIST = Annotated[
    list[str] | None,
    Parameter(
        env_var="SXM_ARCHIVE_SHOW_DENYLIST",
        env_var_split=lambda _hint, value: value.split(","),
        help=(
            "Splice all shows except those with a matching title "
            "(case-insensitive exact match). Repeatable; mutually exclusive "
            "with --archive-show-allowlist"
        ),
    ),
]


# Typer's `resolve_path=True` made these absolute at parse time; Cyclopts
# has no equivalent, so resolve here instead. A relative path left bare
# breaks downstream consumers that build `file://` URIs from it (the HLS
# worker's stream file): `file://output/...` names the authority `output`,
# not a path, and the recorder cannot open it.
def _resolve_path(type_: type[Path], tokens: list[Any]) -> Path | None:
    return type_(tokens[0].value).resolve() if tokens else None


OPTION_CACHE_DIR = Annotated[
    Path | None,
    Parameter(
        env_var="SXM_CACHE_DIR",
        help=(
            "Storage root for the channel lineup cache (and secrets); "
            "defaults to the platform cache directory under sxm-player"
        ),
        converter=_resolve_path,
    ),
]
OPTION_CONFIG_FILE = Annotated[
    Path | None,
    Parameter(
        alias="-c",
        help="Config file to read vars from",
        converter=_resolve_path,
    ),
]
OPTION_LOG_FILE = Annotated[
    Path | None,
    Parameter(
        alias="-l",
        converter=_resolve_path,
        help=(
            "Additional log file written alongside the console log; format via "
            "--log-file-handler (json by default). A file left by an earlier run "
            "is renamed NAME.previous.EXT, and the file is rotated daily to "
            "NAME.1.EXT through NAME.5.EXT"
        ),
    ),
]
OPTION_LOG_HANDLER = Annotated[
    LogHandlerChoice,
    Parameter(
        env_var="SXM_LOG_HANDLER",
        help=(
            "Console log format: rich when attached to a terminal, JSON otherwise, "
            "or one of rich, json, plain"
        ),
    ),
]
OPTION_LOG_FILE_HANDLER = Annotated[
    LogFileHandlerChoice,
    Parameter(
        env_var="SXM_LOG_FILE_HANDLER",
        help=(
            "Format the --log-file destination writes: json or plain. Under "
            "--quiet, a plain or json --log-handler is applied to the file unless "
            "this option overrides it"
        ),
    ),
]
OPTION_LOG_FILE_VERBOSE = Annotated[
    bool | None,
    Parameter(
        env_var="SXM_LOG_FILE_VERBOSE",
        help=(
            "Force the --log-file destination's level: debug with "
            "--log-file-verbose, info with --no-log-file-verbose. Without it the "
            "file follows --verbose"
        ),
    ),
]
OPTION_OUTPUT_FOLDER = Annotated[
    Path | None,
    Parameter(
        alias="-o",
        env_var="SXM_OUTPUT_FOLDER",
        help="output folder to save stream off to as it plays them",
        converter=_resolve_path,
    ),
]
ARG_PLAYER_CLASS = Annotated[
    type[BasePlayer] | str | None,
    Parameter(
        env_var="SXM_PLAYER_CLASS",
        help=(
            "Optional Player Class to use. Bare class names resolve inside "
            "sxm.player.players; pass a full dotted path for anything else"
        ),
        # validate during parsing so a bad path is a usage error (exit 2)
        # rather than a traceback from main's body
        converter=lambda _type, tokens: (
            validate_player(tokens[0].value) if tokens else None
        ),
    ),
]


def _report_usage_error(err: cyclopts.CycloptsError) -> None:
    """Print a usage error and exit 2, like Cyclopts' own error handling."""
    err.console = cyclopts.App().error_console
    err.console.print(CycloptsPanel(err))
    raise SystemExit(2) from err


def _prompt_credentials(username: str | None, password: str | None) -> tuple[str, str]:
    """Prompt for whichever credential the options left unset."""
    if username is None:
        sys.stderr.write("Username: ")
        sys.stderr.flush()
        username = input().strip()
    if password is None:
        password = getpass.getpass("Password: ", stream=sys.stderr).strip()
    return username, password


def _resolve_log_destinations(
    log_file: Path | None,
    *,
    quiet: bool,
    log_handler: LogHandlerChoice,
    log_file_handler: LogFileHandlerChoice,
) -> tuple[LogHandlerChoice | None, LogFileHandlerChoice]:
    """
    Map the raw logging flags to the effective (console, file) formats.

    The console is suppressed by --quiet, otherwise it uses --log-handler.
    The file destination exists only with --log-file and uses
    --log-file-handler. Under --quiet, --log-handler names the only
    remaining readable destination, so plain/json carries over to the file
    unless --log-file-handler overrides it; rich is console-only and is an
    error there. Because json is --log-file-handler's own default, an
    explicit `--log-file-handler json` under --quiet is indistinguishable
    from leaving it unset; the override only wins for `plain`.
    """
    if not quiet:
        return log_handler, log_file_handler

    if log_file is None:
        return None, log_file_handler

    if log_file_handler is not LogFileHandlerChoice.JSON:
        return None, log_file_handler

    if log_handler is LogHandlerChoice.RICH:
        msg = (
            "rich is a console-only format and --quiet suppresses the console; "
            "pick the file's format with --log-file-handler"
        )
        raise cyclopts.CycloptsError(msg)
    if log_handler is LogHandlerChoice.PLAIN:
        return None, LogFileHandlerChoice.PLAIN
    return None, LogFileHandlerChoice.JSON


def _resolve_log_levels(
    *, verbose: bool, log_file_verbose: bool | None
) -> tuple[bool, bool]:
    """
    Return (console_verbose, file_verbose); the file follows --verbose.

    unless --log-file-verbose/--no-log-file-verbose overrides it.
    """
    file_verbose = verbose if log_file_verbose is None else log_file_verbose

    return verbose, file_verbose


def _check_archive_lists(allowlist: list[str], denylist: list[str]) -> None:
    """Reject setting both archive show lists at once."""
    if allowlist and denylist:
        msg = (
            "--archive-show-allowlist and --archive-show-denylist are "
            "mutually exclusive"
        )
        raise cyclopts.CycloptsError(msg)


def _parse_stream_reset_time(value: str) -> tuple[int, int]:
    """Parse an --stream-reset-time HH:MM value into (hour, minute)."""
    try:
        parsed = datetime.strptime(value, "%H:%M")  # noqa: DTZ007
    except ValueError:
        msg = "expected a HH:MM local time like 03:00"
        raise cyclopts.CycloptsError(msg) from None

    return (parsed.hour, parsed.minute)


player_app = PlayerApp(name="player")


@player_app.default
def main(  # noqa: PLR0913
    player_class: ARG_PLAYER_CLASS = "CLIPlayer",
    *,
    config_file: OPTION_CONFIG_FILE = None,  # noqa: ARG001
    log_file: OPTION_LOG_FILE = None,
    log_handler: OPTION_LOG_HANDLER = LogHandlerChoice.AUTO,
    log_file_handler: OPTION_LOG_FILE_HANDLER = LogFileHandlerChoice.JSON,
    verbose: OPTION_VERBOSE = False,
    log_file_verbose: OPTION_LOG_FILE_VERBOSE = None,
    quiet: OPTION_QUIET = False,
    username: OPTION_USERNAME = None,
    password: OPTION_PASSWORD = None,
    quality: OPTION_QUALITY = QualitySize.LARGE_256k,
    port: OPTION_PORT = 9999,
    host: OPTION_HOST = "127.0.0.1",
    output_folder: OPTION_OUTPUT_FOLDER = None,
    precache: OPTION_PRECACHE = True,
    audio_format: OPTION_FORMAT = AudioFormat.M4A,
    stream_reset_time: OPTION_STREAM_RESET_TIME = "03:00",
    archive_songs: OPTION_ARCHIVE_SONGS = None,
    archive_shows: OPTION_ARCHIVE_SHOWS = None,
    archive_show_allowlist: OPTION_ARCHIVE_SHOW_ALLOWLIST = None,
    archive_show_denylist: OPTION_ARCHIVE_SHOW_DENYLIST = None,
    cache_dir: OPTION_CACHE_DIR = None,
    **player_options: Annotated[Any, Parameter(show=False)],
) -> int:
    """Run the SXM player: HLS proxy, archive pipeline, and player."""
    if archive_songs is None:
        archive_songs = True
    if archive_shows is None:
        archive_shows = True
    if archive_show_allowlist is None:
        archive_show_allowlist = []
    if archive_show_denylist is None:
        archive_show_denylist = []
    # the mp workers and queues assume a spawn start method; forked
    # children inherit signal handlers and locks in states that break them.
    # force keeps a second in-process invocation (tests, embedding) working
    set_start_method("spawn", force=True)

    if sys.stdout.isatty():
        print("\033[2J\033[H", end="")  # noqa: T201

    if player_class is None:
        klass: type[BasePlayer] | None = None
    elif isinstance(player_class, str):
        resolved = validate_player(player_class)
        klass = resolved if isinstance(resolved, type) else None
    else:
        klass = player_class

    username, password = _prompt_credentials(username, password)

    console_handler, file_handler_choice = _resolve_log_destinations(
        log_file,
        quiet=quiet,
        log_handler=log_handler,
        log_file_handler=log_file_handler,
    )
    console_verbose, file_verbose = _resolve_log_levels(
        verbose=verbose, log_file_verbose=log_file_verbose
    )

    try:
        _check_archive_lists(archive_show_allowlist, archive_show_denylist)
        return _supervise(
            log_file=log_file,
            console_verbose=console_verbose,
            console_handler=console_handler,
            file_handler_choice=file_handler_choice,
            file_verbose=file_verbose,
            verbose=verbose,
            host=host,
            port=port,
            username=username,
            password=password,
            quality=quality,
            precache=precache,
            # the player-class options live in **player_options, keyed by
            # the parameter name (e.g. channel_id, filename)
            klass=klass,
            output_folder=output_folder,
            audio_format=audio_format,
            stream_reset_at=_parse_stream_reset_time(stream_reset_time),
            archive_songs=archive_songs,
            archive_shows=archive_shows,
            show_allowlist=frozenset(archive_show_allowlist),
            show_denylist=frozenset(archive_show_denylist),
            cache_dir=cache_dir,
            **player_options,
        )
    except cyclopts.CycloptsError as err:
        # usage errors raised after parsing exit like parse errors
        _report_usage_error(err)
        return 0  # unreachable: _report_usage_error raises SystemExit


server_app = App(name="server")


@server_app.default
def server(
    log_file: OPTION_LOG_FILE = None,
    log_handler: OPTION_LOG_HANDLER = LogHandlerChoice.AUTO,
    log_file_handler: OPTION_LOG_FILE_HANDLER = LogFileHandlerChoice.JSON,
    *,
    verbose: OPTION_VERBOSE = False,
    log_file_verbose: OPTION_LOG_FILE_VERBOSE = None,
    quiet: OPTION_QUIET = False,
    username: OPTION_USERNAME = None,
    password: OPTION_PASSWORD = None,
    quality: OPTION_QUALITY = QualitySize.LARGE_256k,
    port: OPTION_PORT = 9999,
    host: OPTION_HOST = "127.0.0.1",
    precache: OPTION_PRECACHE = True,
    cache_dir: OPTION_CACHE_DIR = None,
) -> int:
    """Run the local SXM HLS proxy server (no player or archiver)."""
    set_start_method("spawn", force=True)

    username, password = _prompt_credentials(username, password)

    console_handler, file_handler_choice = _resolve_log_destinations(
        log_file,
        quiet=quiet,
        log_handler=log_handler,
        log_file_handler=log_file_handler,
    )
    console_verbose, file_verbose = _resolve_log_levels(
        verbose=verbose, log_file_verbose=log_file_verbose
    )

    return _supervise(
        log_file=log_file,
        console_verbose=console_verbose,
        console_handler=console_handler,
        file_handler_choice=file_handler_choice,
        file_verbose=file_verbose,
        verbose=verbose,
        host=host,
        port=port,
        username=username,
        password=password,
        quality=quality,
        precache=precache,
        cache_dir=cache_dir,
    )


# marker written into a legacy --output-folder once its files have been
# copied to the storage backend's files root
_MIGRATED_MARKER = ".migrated"


def migrate_output_folder(output_folder: Path, log: logging.Logger) -> None:
    """
    Copy a legacy `--output-folder` tree into `SXM_DATA_DIR/files`.

    The copy is one-time: the first run with `--output-folder` copies the
    whole tree (the original stays in place) and drops a `.migrated`
    marker in it. Every later run that still passes the flag and finds
    the marker warns that the flag is deprecated, that the old folder can
    be removed, and that it should be inspected and cleaned up once the
    migration has been verified.
    """
    marker = output_folder / _MIGRATED_MARKER
    if marker.exists():
        log.warning(
            "--output-folder %s is deprecated: its files were migrated to "
            "%s. Remove --output-folder and inspect and clean up the old "
            "folder once the migration has been verified.",
            output_folder,
            files_root(),
        )
        return

    dest = files_root()
    if dest.resolve() == output_folder.resolve() or dest.is_relative_to(
        output_folder.resolve()
    ):
        return
    if output_folder.is_dir():
        shutil.copytree(output_folder, dest, dirs_exist_ok=True)
        log.info("migrated --output-folder %s to %s", output_folder, dest)
    marker.write_text("")


def _supervise(  # noqa: PLR0913, PLR0912
    log_file: Path | None,
    *,
    console_verbose: bool,
    console_handler: LogHandlerChoice | None,
    file_handler_choice: LogFileHandlerChoice,
    file_verbose: bool,
    verbose: bool,
    host: str,
    port: int,
    username: str,
    password: str,
    quality: QualitySize,
    precache: bool,
    klass: type[BasePlayer] | None = None,
    output_folder: Path | None = None,
    audio_format: AudioFormat = AudioFormat.M4A,
    stream_reset_at: tuple[int, int] | None = None,
    archive_songs: bool | None = None,
    archive_shows: bool | None = None,
    show_allowlist: frozenset[str] | None = None,
    show_denylist: frozenset[str] | None = None,
    cache_dir: Path | None = None,
    **player_options: Any,
) -> int:
    """
    Run the SXM proxy (plus the requested player and archive pipeline).

    until shutdown, then returns the process exit code.
    """
    if archive_songs is None:
        archive_songs = True
    if archive_shows is None:
        archive_shows = True
    if show_allowlist is None:
        show_allowlist = frozenset()
    if show_denylist is None:
        show_denylist = frozenset()
    if cache_dir is not None:
        # spawned workers inherit the environment, not module globals:
        # export the resolved root so every worker resolves the same one
        configure_storage(cache_dir)
        os.environ["SXM_CACHE_DIR"] = str(cache_dir)
        os.environ["SXM_DATA_DIR"] = str(cache_dir)
    auto_ports = port == 0

    with Runner(
        log_file,
        debug=console_verbose,
        log_handler=console_handler,
        log_file_handler=file_handler_choice,
        log_file_debug=file_verbose,
    ) as runner:
        state = PlayerState()

        if auto_ports:
            # resolve before any worker (or player spec) learns the port;
            # every downstream consumer then sees the concrete value
            port = find_free_port(host)
            runner.log.info("Auto-selected SXM server port: %s", port)
        elif is_port_in_use(host, port):
            # a second fixed-port instance fails when the proxy binds;
            # pointing at --port 0 beats guessing what is holding it
            runner.log.warning(
                "Port %s:%s is already in use — another sxm instance "
                "running? Use --port 0 to auto-select a free port",
                host,
                port,
            )

        runner.log.info(
            "SXM client setup: quality %s, precache %s", quality.name, precache
        )
        if stream_reset_at is not None:
            reset_hour, reset_minute = stream_reset_at
            runner.log.info(
                "Stream buffer reset: daily at %02d:%02d local time when "
                "the buffer is over 12 hours long",
                reset_hour,
                reset_minute,
            )
        if output_folder is None:
            legacy = Path.cwd() / "output"
            if legacy.is_dir() and not (legacy / _MIGRATED_MARKER).exists():
                migrate_output_folder(legacy, runner.log)
            # no --output-folder: the default is the storage files root
            # (SXM_DATA_DIR or platformdirs), so archive/streams/processed
            # live under files/ regardless of SXM_STORAGE_BACKEND
            output_folder = files_root()
        else:
            migrate_output_folder(output_folder, runner.log)
            # --output-folder is deprecated: halt and force a rerun
            # without it, now that its files live under files_root()
            runner.log.error(
                "--output-folder %s is deprecated: its files were migrated "
                "to %s. Remove --output-folder and rerun.",
                output_folder,
                files_root(),
            )
            return 1
        runner.log.info("output folder: %s", path_uri(output_folder))
        # create all three folders up front: workers assume they exist
        # (av.open on a missing parent, get_files on a missing stream
        # folder, splice into a missing archive/processed folder)
        for sub in ("archive", "processed", "streams"):
            (output_folder / sub).mkdir(exist_ok=True, parents=True)
        # missing-file cleanup runs exactly once, in the parent:
        # every processor opens the same songs.db, so a per-worker
        # cleanup would unlink it mid-connection
        prepare_db(str(Path(output_folder) / "processed"))

        runner.create_worker(
            StatusWorker,
            StatusWorker.NAME,
            port=port,
            ip=host,
            sxm_status=state.sxm_running,
        )

        if klass is not None:
            worker_specs = klass.get_worker_args(**{**locals(), **player_options})
            for worker_class, name, params in worker_specs or []:
                state.player_names.append(name)
                runner.create_worker(worker_class, name, **params)
                runner.log.info("Player %s running as worker %s", klass.__name__, name)
        else:
            runner.log.info("Serving the HLS proxy only")

        while not runner.shutdown_event.is_set():
            event_loop(**locals())

    return 0


def spawn_sxm_worker(
    runner: Runner,
    host: str,
    port: int,
    username: str,
    password: str,
    quality: QualitySize,
    *,
    precache: bool,
    **kwargs: Any,  # noqa: ARG001
) -> None:
    """Spawn an SXM worker process."""
    runner.create_worker(
        ServerWorker,
        ServerWorker.NAME,
        port=port,
        ip=host,
        username=username,
        password=password,
        quality=quality,
        precache=precache,
    )


def start_archive_streams(
    runner: Runner,
    state: PlayerState,
    host: str,
    port: int,
    output_folder: Path | None,
    stream_reset_at: tuple[int, int] | None = DEFAULT_STREAM_RESET_TIME,
    **kwargs: Any,
) -> None:
    """
    Spawns one HLS recorder per archived channel, once the SXM catalog can.

    resolve the requested names into channel ids.
    """
    if output_folder is None or not state.archive_channels:
        return

    stream_folder = Path(output_folder) / "streams"
    socket_folder = str(Path(output_folder) / "sockets")
    for index, raw_channel in enumerate(state.archive_channels):
        channel = state.get_channel(raw_channel)
        channel_id = channel.id if channel is not None else raw_channel

        name = f"{HLSWorker.NAME}_{channel_id}"
        if name in runner.workers:
            continue

        runner.log.info("Starting archive stream for channel %s", channel_id)
        try:
            runner.create_worker(
                HLSWorker,
                name,
                ip=host,
                port=port,
                channel_id=channel_id,
                stream_folder=stream_folder,
                stream_protocol="udp",
                # auto mode ("--port 0") records pick their own playback
                # port; otherwise the historic port + 1 + index derivation
                playback_port=0 if kwargs.get("auto_ports") else port + 1 + index,
                socket_folder=socket_folder,
                audio_format=kwargs.get("audio_format", AudioFormat.M4A),
                stream_reset_at=stream_reset_at,
                sxm_status=state.sxm_running,
            )
        except RuntimeError as e:
            # one bad channel must not stop the others from recording
            runner.log.warning("Failed to start archive stream worker %s: %s", name, e)


def event_loop(runner: Runner, state: PlayerState, **kwargs: Any) -> None:
    # a worker already tracked here is still starting up (create_worker
    # blocks until it signals ready, longer than the initial cooldown):
    # spawning again would overwrite it and orphan the healthy process
    """Run the event loop, dispatching events to handlers."""
    if (
        not state.is_connected
        and ServerWorker.NAME not in runner.workers
        and state.mark_attempt(runner.log)
    ):
        try:
            spawn_sxm_worker(runner, **kwargs)
        except RuntimeError as e:
            # the worker never finished starting up (and was already
            # terminated by the runner); mark_attempt already advanced
            # the cooldown ladder for this failure, so nothing else to do
            runner.log.warning("Failed to start SXM worker: %s", e)

    check_workers(runner, state, **kwargs)
    runner.rotate_log_file()

    event = runner.event_queue.safe_get()

    if not event:
        return

    runner.log.debug("Received event: %s, %s", event.msg_src, event.msg_type.name)

    was_connected: bool | None = None
    if event.msg_src == ServerWorker.NAME:
        was_connected = state.is_connected

    try:
        handle_event(event=event, runner=runner, state=state, **kwargs)
    except RuntimeError:
        # a failed spawn must not take down the
        # main loop with it; log and keep serving events
        if runner.shutdown_event.is_set():
            # children killed by the same Ctrl-C die during startup: an
            # expected part of a deliberate shutdown, not an error
            runner.log.info(
                "Ignoring failure handling %s event during shutdown",
                event.msg_type.name,
            )
        else:
            runner.log.exception("Error while handling %s event", event.msg_type.name)

    if was_connected is False and state.is_connected:
        runner.log.info(
            "SXM Client started. %s channels available", len(state.channels)
        )

        state.sxm_running = True
        handlers.sxm_status_event(
            runner, EventTypes.SXM_STATUS, status=state.sxm_running
        )

        # the catalog is only complete once the client connects, so the
        # per-channel recorders spawn here; a reconnect re-runs this
        start_archive_streams(runner=runner, state=state, **kwargs)

    check_player(runner, state)


def handle_event(event: EventMessage, **kwargs: Any) -> None:
    """Handle a single event message."""
    runner = kwargs["runner"]
    debug = kwargs["verbose"]
    event_name = event.msg_type.name.lower()
    is_debug_event = event_name.startswith("debug")
    handler_name = f"handle_{event_name}_event"

    if hasattr(handlers, handler_name) and (not is_debug_event or debug):
        getattr(handlers, handler_name)(event, **kwargs)
    else:
        runner.log.warning(
            "Unknown event received: %s, %s", event.msg_src, event.msg_type
        )


def check_workers(runner: Runner, state: PlayerState, **kwargs: Any) -> None:
    """
    Supervises the runner's workers: reaps dead ones and recovers.

    Recovery policy per pruned worker: the server worker's reset is
    synthesized (the event_loop's own connect/cooldown machinery owns
    respawning it); the shared HLS worker's teardown is synthesized so the
    archiver/processor come down and the next player trigger rebuilds the
    stream; a per-channel HLS worker (`hls_<channel_id>`) has its channel's
    archiver/processor torn down and is restarted from its spawn spec,
    unless the SXM client is down, where the reconnect respawns it; a dead
    player worker is left pruned so `check_player` sees a clean "Player has
    stopped" shutdown; anything else is restarted from its spawn spec.
    """
    for name, spec in runner.check_dead_workers().items():
        _supervise_dead_worker(runner, state, name, spec, **kwargs)


def _supervise_dead_worker(
    runner: Runner,
    state: PlayerState,
    name: str,
    spec: WorkerSpec | None,
    **kwargs: Any,
) -> None:
    """Recovery for one reaped worker; see `check_workers` for the policy."""
    try:
        if name == ServerWorker.NAME:
            handle_event(
                event=EventMessage("supervisor", EventTypes.RESET_SXM, None),
                runner=runner,
                state=state,
                **kwargs,
            )
        elif name == HLSWorker.NAME:
            handle_event(
                event=EventMessage("supervisor", EventTypes.KILL_HLS_STREAM, None),
                runner=runner,
                state=state,
                **kwargs,
            )
        elif name.startswith(f"{HLSWorker.NAME}_"):
            # while the SXM client itself is down the recorders stopped on
            # purpose ("SXM Client is dead"), and the reconnect path respawns
            # the whole pipeline fresh; a spec-based restart here would spawn
            # against a dead proxy with a stale sxm_status and just die again
            if not state.sxm_running:
                return

            # a scoped recorder died: tear down that channel's archiver and
            # processor, then respawn the recorder from its spec
            handle_event(
                event=EventMessage(
                    "supervisor",
                    EventTypes.KILL_HLS_STREAM,
                    name[len(HLSWorker.NAME) + 1 :],
                ),
                runner=runner,
                state=state,
                **kwargs,
            )
            if spec is not None:
                runner.restart_worker(name, spec)
        elif name in state.player_names:
            # check_player observes the pruned entry and shuts down
            pass
        elif spec is not None:
            runner.restart_worker(name, spec)
    except RuntimeError:
        runner.log.exception("Supervision recovery for %s failed", name)


def check_player(runner: Runner, state: PlayerState) -> None:
    """Shuts the runner down once every spawned player worker has stopped."""
    if not state.player_names:
        return

    for name in state.player_names:
        player = runner.workers.get(name)
        if player is None:
            continue

        process = psutil.Process(player.process.pid)
        if process.status() in ACTIVE_PROCESS_STATUSES:
            return

    runner.log.info("All players have stopped, shutting down")
    runner.shutdown_event.set()
