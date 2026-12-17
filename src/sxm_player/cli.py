"""Console script for sxm_player."""

import sys
from multiprocessing import set_start_method
from pathlib import Path
from typing import Optional, Type

import psutil
import typer
from sxm import QualitySize, RegionChoice

from sxm_player import handlers
from sxm_player.command import validate_player
from sxm_player.models import PlayerState
from sxm_player.players import BasePlayer
from sxm_player.queue import EventMessage, EventTypes
from sxm_player.runner import Runner, WorkerSpec
from sxm_player.utils import ACTIVE_PROCESS_STATUSES, LogHandlerChoice
from sxm_player.workers import HLSWorker, ServerWorker, StatusWorker

# same flags, prompts, and env vars as the `sxm` CLI, but defined locally:
# sxm-client's `sxm.cli` option constants are not part of its documented API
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
    9999, "--port", "-p", help="Port to run SXM server on", envvar="SXM_PORT"
)
OPTION_HOST = typer.Option(
    "127.0.0.1", "--host", "-h", help="IP to bind SXM server to", envvar="SXM_HOST"
)
OPTION_VERBOSE = typer.Option(
    False, "--verbose", "-v", help="Enable debug logging", envvar="SXM_DEBUG"
)
OPTION_REGION = typer.Option(
    RegionChoice.US,
    "--region",
    "-r",
    help="Sets the SXM client's region",
    envvar="SXM_REGION",
)
OPTION_QUALITY = typer.Option(
    QualitySize.LARGE_256k,
    "--quality",
    "-q",
    help="Sets stream quality.",
    envvar="SXM_QUALITY",
)
OPTION_PRECACHE = typer.Option(
    True,
    "--no-precache",
    "-n",
    help="Turn off precaching AAC chunks",
    envvar="SXM_PRECACHE",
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
    help="Output log file",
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
    False,
    "-R",
    "--reset-songs",
    help="Reset processed song database",
)
ARG_PLAYER_CLASS = typer.Argument(
    None,
    callback=validate_player,
    help="Optional Player Class to use",
    envvar="SXM_PLAYER_CLASS",
)


def main(
    ctx: typer.Context,
    config_file: Optional[Path] = OPTION_CONFIG_FILE,
    log_file: Optional[Path] = OPTION_LOG_FILE,
    log_handler: LogHandlerChoice = OPTION_LOG_HANDLER,
    verbose: bool = OPTION_VERBOSE,
    username: str = OPTION_USERNAME,
    password: str = OPTION_PASSWORD,
    region: RegionChoice = OPTION_REGION,
    quality: QualitySize = OPTION_QUALITY,
    port: int = OPTION_PORT,
    host: str = OPTION_HOST,
    output_folder: Optional[Path] = OPTION_OUTPUT_FOLDER,
    reset_songs: bool = OPTION_RESET_SONGS,
    precache: bool = OPTION_PRECACHE,
    player_class: Optional[str] = ARG_PLAYER_CLASS,
):
    """Command line interface for sxm-player"""

    # the mp workers and queues assume a spawn start method; forked
    # children inherit signal handlers and locks in states that break them
    set_start_method("spawn")

    if sys.stdout.isatty():
        typer.clear()

    if ctx.args:
        typer.echo(f"Ignoring unrecognized arguments: {' '.join(ctx.args)}", err=True)

    klass: Optional[Type[BasePlayer]] = None
    if player_class is not None:
        # typer validates the class string into a BasePlayer downstream
        klass = player_class  # type: ignore[ty:invalid-assignment]

    with Runner(log_file, verbose, log_handler) as runner:
        state = PlayerState()

        runner.log.info(
            f"SXM client setup: region {region.name}, quality {quality.name}, "
            f"precache {precache}"
        )
        if output_folder is not None:
            runner.log.info(f"output folder: {output_folder}")

        runner.create_worker(
            StatusWorker,
            StatusWorker.NAME,
            port=port,
            ip=host,
            sxm_status=state.sxm_running,
        )

        if klass is not None:
            worker_args = klass.get_worker_args(**locals())
            if worker_args is not None:
                state.player_name = worker_args[1]
                runner.create_worker(worker_args[0], worker_args[1], **(worker_args[2]))
                runner.log.info(
                    f"Player {klass.__name__} running as worker {worker_args[1]}"
                )
        else:
            runner.log.info("No player class selected, only serving the HLS proxy")

        while not runner.shutdown_event.is_set():
            event_loop(**locals())

    return 0


def spawn_sxm_worker(
    runner: Runner,
    host: str,
    port: int,
    username: str,
    password: str,
    region: RegionChoice,
    quality: QualitySize,
    precache: bool,
    **kwargs,
):
    runner.create_worker(
        ServerWorker,
        ServerWorker.NAME,
        port=port,
        ip=host,
        username=username,
        password=password,
        region=region,
        quality=quality,
        precache=precache,
    )


def event_loop(runner: Runner, state: PlayerState, **kwargs):
    if not state.is_connected and state.mark_attempt(runner.log):
        try:
            spawn_sxm_worker(runner, **kwargs)
        except RuntimeError as e:
            # the worker never finished starting up (and was already
            # terminated by the runner); record the failure so the
            # cooldown ladder paces the next attempt
            runner.log.warning(f"Failed to start SXM worker: {e}")
            state.mark_failure()
            state.increase_cooldown()

    check_workers(runner, state, **kwargs)

    event = runner.event_queue.safe_get()

    if not event:
        return

    runner.log.debug(f"Received event: {event.msg_src}, {event.msg_type.name}")

    was_connected: Optional[bool] = None
    if event.msg_src == ServerWorker.NAME:
        was_connected = state.is_connected

    try:
        handle_event(event=event, runner=runner, state=state, **kwargs)
    except RuntimeError:
        # a failed spawn (e.g. missing ffmpeg) must not take down the
        # main loop with it; log and keep serving events
        runner.log.exception(f"Error while handling {event.msg_type.name} event")

    if was_connected is False and state.is_connected:
        runner.log.info(f"SXM Client started. {len(state.channels)} channels available")

        state.sxm_running = True
        handlers.sxm_status_event(runner, EventTypes.SXM_STATUS, state.sxm_running)

    check_player(runner, state)


def handle_event(event: EventMessage, **kwargs):
    runner = kwargs["runner"]
    debug = kwargs["verbose"]
    event_name = event.msg_type.name.lower()
    is_debug_event = event_name.startswith("debug")
    handler_name = f"handle_{event_name}_event"

    if hasattr(handlers, handler_name) and (not is_debug_event or debug):
        getattr(handlers, handler_name)(event, **kwargs)
    else:
        runner.log.warning(f"Unknown event received: {event.msg_src}, {event.msg_type}")


def check_workers(runner: Runner, state: PlayerState, **kwargs):
    """
    Supervises the runner's workers: reaps dead ones and recovers.

    Recovery policy per pruned worker: the server worker's reset is
    synthesized (the event_loop's own connect/cooldown machinery owns
    respawning it); the HLS worker's teardown is synthesized so the
    archiver/processor come down and the next player trigger rebuilds the
    stream; a dead player worker is left pruned so `check_player` sees a
    clean "Player has stopped" shutdown; anything else is restarted from
    its spawn spec.
    """

    for name, spec in runner.check_dead_workers().items():
        _supervise_dead_worker(runner, state, name, spec, **kwargs)


def _supervise_dead_worker(
    runner: Runner,
    state: PlayerState,
    name: str,
    spec: Optional[WorkerSpec],
    **kwargs,
):
    """
    Recovery for one reaped worker; see `check_workers` for the policy.
    """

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
        elif name == state.player_name:
            # check_player observes the pruned entry and shuts down
            pass
        elif spec is not None:
            runner.restart_worker(name, spec)
    except RuntimeError:
        runner.log.exception(f"Supervision recovery for {name} failed")


def check_player(runner: Runner, state: PlayerState):
    if state.player_name is not None:
        player = runner.workers.get(state.player_name)
        running = True

        if player is None:
            running = False
        else:
            process = psutil.Process(player.process.pid)
            if process.status() not in ACTIVE_PROCESS_STATUSES:
                running = False

        if not running:
            runner.log.info("Player has stopped, shutting down")
            runner.shutdown_event.set()
