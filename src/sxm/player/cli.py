"""CLI commands for the sxm player app (`sxm player` and `sxm server`)."""

from __future__ import annotations

import sys
from datetime import datetime
from multiprocessing import set_start_method
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psutil
import typer

from sxm import QualitySize
from sxm.player import handlers
from sxm.player.command import validate_player
from sxm.player.event_queue import EventMessage, EventTypes
from sxm.player.models import PlayerState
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
    rebase_db_paths,
)
from sxm.player.workers import HLSWorker, ServerWorker, StatusWorker

if TYPE_CHECKING:
    from sxm.player.players import BasePlayer

# same flags, prompts, and env vars as the `sxm` CLI, but defined locally:
# the root `sxm.cli` option constants are not part of its documented API
OPTION_USERNAME = typer.Option(
    ..., "--username", "-U", help="SXM username", prompt=True, envvar="SXM_USERNAME"
)
OPTION_PASSWORD = typer.Option(
    ...,
    "--password",
    "-P",
    help="SXM password",
    prompt=True,
    hide_input=True,
    envvar="SXM_PASSWORD",
)
OPTION_PORT = typer.Option(
    9999,
    "--port",
    "-p",
    help=(
        "Port to run SXM server on; 0 auto-selects a free port so "
        "multiple sxm instances can coexist"
    ),
    envvar="SXM_PORT",
)
OPTION_HOST = typer.Option(
    "127.0.0.1", "--host", "-h", help="IP to bind SXM server to", envvar="SXM_HOST"
)
OPTION_VERBOSE = typer.Option(
    False,  # noqa: FBT003  # typer.Option default
    "--verbose",
    "-v",
    help="Enable debug logging",
    envvar="SXM_DEBUG",
)
OPTION_QUIET = typer.Option(
    False,  # noqa: FBT003
    "--quiet",
    "-q",
    help="Suppress console logging; records still go to --log-file if set",
    envvar="SXM_QUIET",
)
OPTION_QUALITY = typer.Option(
    QualitySize.LARGE_256k,
    "--quality",
    help="Sets stream quality.",
    envvar="SXM_QUALITY",
)
OPTION_PRECACHE = typer.Option(
    True,  # noqa: FBT003
    "--precache/--no-precache",
    "-n",
    help="Turn off precaching AAC chunks",
    envvar="SXM_PRECACHE",
)

OPTION_FORMAT = typer.Option(
    AudioFormat.M4A,
    "--format",
    help=(
        "Audio format for recordings: m4a (default, keeps the source AAC "
        "audio), aac (raw ADTS AAC) or mp3 (re-encoded)"
    ),
    envvar="SXM_FORMAT",
)

# every archive recorder resets an overlong stream buffer at this local
# time without the option having to be passed
DEFAULT_STREAM_RESET_TIME = (3, 0)

OPTION_STREAM_RESET_TIME = typer.Option(
    "03:00",
    "--stream-reset-time",
    help=(
        "Local HH:MM time to reset overly long archive stream buffers: at "
        "this time each buffer longer than 12 hours restarts so it cannot "
        "grow forever. Pick a low-contention hour; the archive block live "
        "at the reset loses its tail"
    ),
    envvar="SXM_STREAM_RESET_TIME",
)

OPTION_CONFIG_FILE = typer.Option(
    None,
    "-c",
    "--config-file",
    exists=True,
    file_okay=True,
    dir_okay=False,
    readable=True,
    resolve_path=True,
    help="Config file to read vars from",
)
OPTION_LOG_FILE = typer.Option(
    None,
    "-l",
    "--log-file",
    file_okay=True,
    resolve_path=True,
    dir_okay=False,
    readable=True,
    help=(
        "Additional log file written alongside the console log; format via "
        "--log-file-handler (json by default). A file left by an earlier run "
        "is renamed NAME.previous.EXT, and the file is rotated daily to "
        "NAME.1.EXT through NAME.5.EXT"
    ),
)
OPTION_LOG_HANDLER = typer.Option(
    LogHandlerChoice.AUTO,
    "--log-handler",
    help=(
        "Console log format: rich when attached to a terminal, JSON otherwise, "
        "or one of rich, json, plain"
    ),
    envvar="SXM_LOG_HANDLER",
)
OPTION_LOG_FILE_HANDLER = typer.Option(
    LogFileHandlerChoice.JSON,
    "--log-file-handler",
    help=(
        "Format the --log-file destination writes: json or plain. Under "
        "--quiet, a plain or json --log-handler is applied to the file unless "
        "this option overrides it"
    ),
    envvar="SXM_LOG_FILE_HANDLER",
)
OPTION_LOG_FILE_VERBOSE = typer.Option(
    None,
    "--log-file-verbose/--no-log-file-verbose",
    help=(
        "Force the --log-file destination's level: debug with "
        "--log-file-verbose, info with --no-log-file-verbose. Without it the "
        "file follows --verbose"
    ),
    envvar="SXM_LOG_FILE_VERBOSE",
)
OPTION_OUTPUT_FOLDER = typer.Option(
    None,
    "-o",
    "--output-folder",
    file_okay=False,
    dir_okay=True,
    readable=True,
    writable=True,
    resolve_path=True,
    envvar="SXM_OUTPUT_FOLDER",
    help="output folder to save stream off to as it plays them",
)
OPTION_RESET_SONGS = typer.Option(
    False,  # noqa: FBT003
    "-R",
    "--reset-songs",
    help="Reset processed song database",
)
OPTION_REBASE_PATHS = typer.Option(
    None,
    "--rebase-paths",
    help=(
        "Rebase stored song database file paths under this old processed "
        "folder to be relative to the song database, then exit. Requires "
        "--output-folder"
    ),
)
ARG_PLAYER_CLASS = typer.Argument(
    "CLIPlayer",
    callback=validate_player,
    help=(
        "Optional Player Class to use. Bare class names resolve inside "
        "sxm.player.players; pass a full dotted path for anything else"
    ),
    envvar="SXM_PLAYER_CLASS",
)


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
        raise typer.BadParameter(
            msg,
            param_hint="--log-handler",
        )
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


def _parse_stream_reset_time(value: str) -> tuple[int, int]:
    """Parse an --stream-reset-time HH:MM value into (hour, minute)."""
    try:
        parsed = datetime.strptime(value, "%H:%M")  # noqa: DTZ007
    except ValueError:
        msg = "expected a HH:MM local time like 03:00"
        raise typer.BadParameter(
            msg,
            param_hint="--stream-reset-time",
        ) from None

    return (parsed.hour, parsed.minute)


def main(  # noqa: PLR0913
    ctx: typer.Context,
    config_file: Path | None = OPTION_CONFIG_FILE,  # noqa: ARG001
    log_file: Path | None = OPTION_LOG_FILE,
    log_handler: LogHandlerChoice = OPTION_LOG_HANDLER,
    log_file_handler: LogFileHandlerChoice = OPTION_LOG_FILE_HANDLER,
    *,
    verbose: bool = OPTION_VERBOSE,
    log_file_verbose: bool | None = OPTION_LOG_FILE_VERBOSE,
    quiet: bool = OPTION_QUIET,
    username: str = OPTION_USERNAME,
    password: str = OPTION_PASSWORD,
    quality: QualitySize = OPTION_QUALITY,
    port: int = OPTION_PORT,
    host: str = OPTION_HOST,
    output_folder: Path | None = OPTION_OUTPUT_FOLDER,
    reset_songs: bool = OPTION_RESET_SONGS,
    rebase_paths: str | None = OPTION_REBASE_PATHS,
    precache: bool = OPTION_PRECACHE,
    audio_format: AudioFormat = OPTION_FORMAT,
    stream_reset_time: str = OPTION_STREAM_RESET_TIME,
    player_class: str | None = ARG_PLAYER_CLASS,
) -> int:
    """Run the SXM player: HLS proxy, archive pipeline, and player."""
    # the mp workers and queues assume a spawn start method; forked
    # children inherit signal handlers and locks in states that break them.
    # force keeps a second in-process invocation (tests, embedding) working
    set_start_method("spawn", force=True)

    if sys.stdout.isatty():
        typer.clear()

    if ctx.args:
        typer.echo(f"Ignoring unrecognized arguments: {' '.join(ctx.args)}", err=True)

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
        # the typer callback has already resolved the class string
        klass=player_class,  # type: ignore[ty:invalid-argument-type]
        output_folder=output_folder,
        reset_songs=reset_songs,
        audio_format=audio_format,
        rebase_paths=rebase_paths,
        stream_reset_at=_parse_stream_reset_time(stream_reset_time),
    )


def server(
    log_file: Path | None = OPTION_LOG_FILE,
    log_handler: LogHandlerChoice = OPTION_LOG_HANDLER,
    log_file_handler: LogFileHandlerChoice = OPTION_LOG_FILE_HANDLER,
    *,
    verbose: bool = OPTION_VERBOSE,
    log_file_verbose: bool | None = OPTION_LOG_FILE_VERBOSE,
    quiet: bool = OPTION_QUIET,
    username: str = OPTION_USERNAME,
    password: str = OPTION_PASSWORD,
    quality: QualitySize = OPTION_QUALITY,
    port: int = OPTION_PORT,
    host: str = OPTION_HOST,
    precache: bool = OPTION_PRECACHE,
) -> int:
    """Run the local SXM HLS proxy server (no player or archiver)."""
    set_start_method("spawn", force=True)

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
    )


def _supervise(  # noqa: PLR0913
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
    reset_songs: bool = False,
    audio_format: AudioFormat = AudioFormat.M4A,
    rebase_paths: str | None = None,
    stream_reset_at: tuple[int, int] | None = None,
) -> int:
    """
    Run the SXM proxy (plus the requested player and archive pipeline).

    until shutdown, then returns the process exit code.
    """
    auto_ports = port == 0

    with Runner(
        log_file,
        debug=console_verbose,
        log_handler=console_handler,
        log_file_handler=file_handler_choice,
        log_file_debug=file_verbose,
    ) as runner:
        state = PlayerState()

        if rebase_paths is not None:
            if output_folder is None:
                msg = "--rebase-paths requires --output-folder"
                raise typer.BadParameter(
                    msg,
                    param_hint="--rebase-paths",
                )
            rebased = rebase_db_paths(
                str(Path(output_folder) / "processed"), rebase_paths
            )
            runner.log.info("rebased %s song database file paths", rebased)
            return 0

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
        if output_folder is not None:
            runner.log.info("output folder: %s", path_uri(output_folder))
            # reset and missing-file cleanup run exactly once, in the
            # parent: every processor opens the same songs.db, so a
            # per-worker reset would unlink it mid-connection
            prepare_db(str(Path(output_folder) / "processed"), reset=reset_songs)

        runner.create_worker(
            StatusWorker,
            StatusWorker.NAME,
            port=port,
            ip=host,
            sxm_status=state.sxm_running,
        )

        if klass is not None:
            worker_specs = klass.get_worker_args(**locals())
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
        # a failed spawn (e.g. missing ffmpeg) must not take down the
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
