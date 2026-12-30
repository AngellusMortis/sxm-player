"""Provide event handlers for the player event queue."""

from __future__ import annotations

import re
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any

from sxm.player.event_queue import EventMessage, EventTypes
from sxm.player.utils import AudioFormat
from sxm.player.workers import (
    ArchiveWorker,
    CLIPlayerWorker,
    HLSWorker,
    ProcessorWorker,
    ServerWorker,
)

if TYPE_CHECKING:
    from sxm.player.models import PlayerState
    from sxm.player.runner import Runner, Worker

# an HLS 503 means SXM is refusing segments; reset only on the HTTP-status
# wording ffmpeg prints ("HTTP error 503 Service Unavailable",
# "Server returned 503"), never on a bare 503 such as an HLS segment index
# ("Failed to open segment 503 of playlist 0") or a timestamp offset
# a timestamp offset such as new offset= 1369350341
SXM_503_RE = re.compile(
    r"(?:HTTP error|Server returned|HTTP)\s+503(?!\d)"
    r"|(?<!\d)503\s+Service Unavailable"
)


def hls_start_event(
    runner: Runner, stream_data: tuple[Any, ...], src: str | None = None
) -> None:
    # scoped workers are parent-managed by name, so stream start/kill
    # broadcasts reach only the shared workers
    """Handle an HLS stream start event."""
    hls_event(
        runner, EventTypes.HLS_STREAM_STARTED, stream_data, src=src, shared_only=True
    )


def hls_kill_event(runner: Runner, src: str | None = None) -> None:
    """Handle an HLS stream kill event."""
    hls_event(runner, EventTypes.KILL_HLS_STREAM, None, src=src, shared_only=True)


def hls_metadata_event(
    runner: Runner, live_data: tuple[Any, ...], channel_id: str, src: str | None = None
) -> None:
    # metadata rides to the shared workers and to the one scoped pipeline
    # it belongs to
    """Handle an HLS metadata event."""
    hls_event(
        runner, EventTypes.UPDATE_METADATA, live_data, src=src, channel_id=channel_id
    )


def hls_channels_event(
    runner: Runner, channels: list[Any] | None, src: str | None = None
) -> None:
    """Handle an HLS channels event."""
    hls_event(runner, EventTypes.UPDATE_CHANNELS, channels, src=src)


def hls_event(
    runner: Runner,
    event: EventTypes,
    data: object,
    src: str | None = None,
    channel_id: str | None = None,
    *,
    shared_only: bool = False,
) -> None:
    """Push an HLS event to the queue."""
    for worker in runner.workers.values():
        if worker.hls_stream_queue is not None:
            if shared_only and worker.channel_id is not None:
                continue
            if (
                channel_id is not None
                and worker.channel_id is not None
                and worker.channel_id != channel_id
            ):
                continue

            if src is None:
                push_event(
                    runner,
                    worker,
                    "hls_stream_queue",
                    EventMessage("main", event, data),
                )
            else:
                push_event(
                    runner,
                    worker,
                    "hls_stream_queue",
                    EventMessage(src, event, data, msg_relay="main"),
                )


def sxm_status_event(
    runner: Runner, event: EventTypes, *, status: bool, src: str | None = None
) -> None:
    """Handle an SXM status event."""
    for worker in runner.workers.values():
        if worker.sxm_status_queue is not None:
            if src is None:
                push_event(
                    runner,
                    worker,
                    "sxm_status_queue",
                    EventMessage("main", event, status),
                )
            else:
                push_event(
                    runner,
                    worker,
                    "sxm_status_queue",
                    EventMessage(src, event, status, msg_relay="main"),
                )


def push_event(
    runner: Runner, worker: Worker, queue_name: str, event: EventMessage
) -> None:
    """Push an event to the named queue."""
    success = getattr(worker, queue_name).safe_put(event)

    if not success:
        runner.log.error("Could not pass status event to %s", worker.name)


def _extract_live_channel_data(data: dict[str, Any]) -> dict[str, Any] | None:
    """
    Return a live channel update payload, or `None` when it is not one.

    Linear channels ship `channel-linear` payloads; XTRA channels push raw
    tune/peek responses that share the `channel-xtra` type but have neither
    `items` nor `episodes`. A live payload always carries at least one of
    those lists, so the shape discriminates the raw responses out.
    """
    if data.get("type") in {"channel-linear", "channel-xtra"} and (
        isinstance(data.get("items"), list) or isinstance(data.get("episodes"), list)
    ):
        return data
    return None


def handle_update_channels_event(
    event: EventMessage, runner: Runner, state: PlayerState, **_kwargs: Any
) -> None:
    """event.msg == `PlayerState.get_raw_channels()`."""
    state.update_channels(event.msg)

    hls_channels_event(runner, state.get_raw_channels(), src=event.msg_src)


def handle_reset_sxm_event(
    _event: EventMessage, runner: Runner, state: PlayerState, **_kwargs: Any
) -> None:
    """event.msg == None."""
    sxm_worker = runner.workers.get(ServerWorker.NAME)
    if sxm_worker is not None:
        sxm_worker.terminate()
        del runner.workers[ServerWorker.NAME]

    # the state reset must also run when the worker entry is already gone
    # (crashed and pruned by the supervisor), which is why it lives outside
    # the `if` above
    state.update_channels(None)
    cooldown = state.increase_cooldown()

    runner.log.warning(
        "SXM Client acting up, restarting it (cooldown: %s seconds)", cooldown
    )

    state.sxm_running = False
    sxm_status_event(runner, EventTypes.SXM_STATUS, status=state.sxm_running)


def handle_trigger_hls_stream_event(
    event: EventMessage,
    runner: Runner,
    state: PlayerState,
    host: str,
    port: int,
    output_folder: str | None,
    **kwargs: Any,
) -> None:
    """event.msg == (channel_name: str, stream_protocol: str)."""
    hls_worker = runner.workers.get(HLSWorker.NAME)
    stream_folder: str | None = None
    socket_folder: str | None = None
    if output_folder is not None:
        stream_folder = str(Path(output_folder) / "streams")
        socket_folder = str(Path(output_folder) / "sockets")

    if hls_worker is not None:
        src_worker = runner.workers.get(event.msg_src)
        if src_worker is not None and src_worker.hls_stream_queue is not None:
            push_event(
                runner,
                src_worker,
                "hls_stream_queue",
                EventMessage(
                    event.msg_src, EventTypes.HLS_STREAM_STARTED, state.stream_data
                ),
            )
            runner.log.info(
                "Could not start new %s, one is already running passing %s instead",
                HLSWorker.NAME,
                EventTypes.HLS_STREAM_STARTED,
            )
        else:
            runner.log.warning(
                "Could not start new %s, one is already running and no "
                "request was not HLSPlayer",
                HLSWorker.NAME,
            )
    elif state.get_channel(event.msg[0]) is not None:
        runner.log.info(
            "Starting HLS stream for channel %s (protocol: %s)",
            event.msg[0],
            event.msg[1],
        )
        runner.create_worker(
            HLSWorker,
            HLSWorker.NAME,
            ip=host,
            port=port,
            channel_id=event.msg[0],
            stream_folder=stream_folder,
            stream_protocol=event.msg[1],
            # auto mode ("--port 0") records pick their own playback port;
            # otherwise None keeps the historic proxy-port + 1 derivation
            playback_port=0 if kwargs.get("auto_ports") else None,
            socket_folder=socket_folder,
            audio_format=kwargs.get("audio_format", AudioFormat.M4A),
            sxm_status=state.sxm_running,
        )
        state.stream_channel = event.msg[0]
    else:
        runner.log.warning(
            "Could not start new %s, invalid channel id: %s",
            HLSWorker.NAME,
            event.msg,
        )


def handle_kill_hls_stream_event(
    event: EventMessage, runner: Runner, state: PlayerState, **_kwargs: Any
) -> None:
    """event.msg == None (shared stream) or channel_id (scoped pipeline)."""
    bases = (HLSWorker.NAME, ArchiveWorker.NAME, ProcessorWorker.NAME)

    if event.msg is not None:
        # a scoped kill tears down that channel's pipeline only; the shared
        # stream state belongs to whatever else is still running
        state.clear_stream_timing(event.msg)
        for base in bases:
            worker_name = f"{base}_{event.msg}"
            worker = runner.workers.get(worker_name)
            if worker is not None:
                worker.full_stop()

                runner.log.info("Terminated %s worker", worker_name)

                del runner.workers[worker_name]
        return

    if state.stream_channel is not None:
        state.clear_stream_timing(state.stream_channel)
    state.update_stream_data((None, None))

    hls_kill_event(runner, src=event.msg_src)
    for base in bases:
        worker = runner.workers.get(base)
        if worker is not None:
            worker.full_stop()

            runner.log.info("Terminated %s worker", base)

            del runner.workers[base]


def _scoped_channel(src: str) -> str | None:
    """
    Return the channel a scoped recorder worker name (`hls_<channel_id>`).

    is bound to; the shared recorder (`hls`) yields None.
    """
    if src != HLSWorker.NAME and src.startswith(f"{HLSWorker.NAME}_"):
        return src[len(HLSWorker.NAME) + 1 :]
    return None


def _spawn_scoped_pipeline(
    runner: Runner,
    state: PlayerState,
    channel_id: str,
    output_folder: str,
    stream_data: tuple[Any, ...],
    audio_format: AudioFormat,
    *,
    archive_songs: bool | None = None,
    archive_shows: bool | None = None,
    show_allowlist: frozenset[str] | None = None,
    show_denylist: frozenset[str] | None = None,
) -> None:
    """
    Spawns the per-channel archiver and processor behind a scoped.

    recorder, skipping any that are already running.
    """
    if archive_songs is None:
        archive_songs = True
    if archive_shows is None:
        archive_shows = True
    if show_allowlist is None:
        show_allowlist = frozenset()
    if show_denylist is None:
        show_denylist = frozenset()
    stream_folder = str(Path(output_folder) / "streams")

    archive_folder = str(Path(output_folder) / "archive")
    processed_folder = str(Path(output_folder) / "processed")

    archiver_name = f"{ArchiveWorker.NAME}_{channel_id}"
    if archiver_name not in runner.workers:
        runner.create_worker(
            ArchiveWorker,
            archiver_name,
            stream_folder=stream_folder,
            archive_folder=archive_folder,
            processed_folder=processed_folder,
            stream_data=stream_data,
            channels=state.get_raw_channels(),
            raw_live_data=state.get_raw_live(),
            channel_id=channel_id,
            audio_format=audio_format,
        )

    processor_name = f"{ProcessorWorker.NAME}_{channel_id}"
    if processor_name not in runner.workers:
        runner.create_worker(
            ProcessorWorker,
            processor_name,
            processed_folder=processed_folder,
            archive_folder=archive_folder,
            stream_data=stream_data,
            channels=state.get_raw_channels(),
            raw_live_data=state.get_raw_live(),
            channel_id=channel_id,
            stream_folder=stream_folder,
            audio_format=audio_format,
            archive_songs=archive_songs,
            archive_shows=archive_shows,
            show_allowlist=show_allowlist,
            show_denylist=show_denylist,
        )


def handle_hls_stream_started_event(
    event: EventMessage,
    runner: Runner,
    state: PlayerState,
    output_folder: str | None,
    **kwargs: Any,
) -> None:
    """event.msg == (channel_name: str, stream_url: str)."""
    channel_id = _scoped_channel(event.msg_src)
    if channel_id is not None:
        # a scoped recorder manages its own channel; the shared stream
        # state stays with whatever the shared pipeline is doing
        state.set_stream_spawn(channel_id, monotonic())
        if output_folder is not None:
            _spawn_scoped_pipeline(
                runner,
                state,
                channel_id,
                output_folder,
                event.msg,
                kwargs.get("audio_format", AudioFormat.M4A),
                archive_songs=kwargs.get("archive_songs", True),
                archive_shows=kwargs.get("archive_shows", True),
                show_allowlist=kwargs.get("show_allowlist", frozenset()),
                show_denylist=kwargs.get("show_denylist", frozenset()),
            )
        return

    stream_folder: str | None = None
    archive_folder: str | None = None
    processed_folder: str | None = None
    if output_folder is not None:
        stream_folder = str(Path(output_folder) / "streams")
        archive_folder = str(Path(output_folder) / "archive")
        processed_folder = str(Path(output_folder) / "processed")

    state.update_stream_data(event.msg)
    state.set_stream_spawn(event.msg[0], monotonic())
    hls_start_event(runner, state.stream_data, src=event.msg_src)

    if output_folder is not None:
        runner.create_worker(
            ArchiveWorker,
            ArchiveWorker.NAME,
            stream_folder=stream_folder,
            archive_folder=archive_folder,
            processed_folder=processed_folder,
            stream_data=state.stream_data,
            channels=state.get_raw_channels(),
            raw_live_data=state.get_raw_live(),
            audio_format=kwargs.get("audio_format", AudioFormat.M4A),
        )
        runner.create_worker(
            ProcessorWorker,
            ProcessorWorker.NAME,
            processed_folder=processed_folder,
            archive_folder=archive_folder,
            stream_data=state.stream_data,
            channels=state.get_raw_channels(),
            raw_live_data=state.get_raw_live(),
            stream_folder=stream_folder,
            audio_format=kwargs.get("audio_format", AudioFormat.M4A),
            archive_songs=kwargs.get("archive_songs", True),
            archive_shows=kwargs.get("archive_shows", True),
            show_allowlist=kwargs.get("show_allowlist", frozenset()),
            show_denylist=kwargs.get("show_denylist", frozenset()),
        )


def handle_update_metadata_event(
    event: EventMessage, runner: Runner, state: PlayerState, **_kwargs: Any
) -> None:
    """event.msg == (state.get_raw_live())."""
    live_channel_data = _extract_live_channel_data(event.msg)
    if live_channel_data is None:
        # XTRA channels push raw tune/peek payloads (a different shape with
        # no linear timeline); they have no now-playing metadata to track
        return

    # the edge payload identifies the channel by guid, but stream files
    # are named with the channel id; resolve into the id space so the
    # metadata reaches the right scoped pipeline
    channel = state.get_channel(live_channel_data["id"])
    channel_id = channel.id if channel is not None else live_channel_data["id"]
    state.stream_channel = channel_id

    state.update_live(event.msg)
    hls_metadata_event(runner, state.get_raw_live(), channel_id, src=event.msg_src)


def handle_update_offset_event(
    event: EventMessage, runner: Runner, state: PlayerState, **_kwargs: Any
) -> None:
    """event.msg == metronome offset (timedelta) from the server worker."""
    # the offset shifts every wall-clock read into the radio's time base
    # (see PlayerState.update_offset); it is applied at update_live's
    # anchor and rides the raw-live tuple out to the HLS-side workers
    state.update_offset(event.msg)
    runner.log.info("Metronome clock offset: %s (radio vs wall clock)", event.msg)


def handle_update_stream_anchor_event(
    event: EventMessage, runner: Runner, state: PlayerState, **_kwargs: Any
) -> None:
    """
    event.msg == (channel, radio_epoch, measure_mono) from the server.

    Turned into the radio time of the stream file's position 0 (phi) by
    subtracting the local time since the recorder spawned; the anchor is
    stored and broadcast to the channel's scoped pipeline so its processor
    can splice songs straight from the continuous stream file.
    """
    channel, radio_epoch, measure_mono = event.msg

    spawn = state.get_stream_spawn(channel)
    if spawn is None:
        runner.log.debug(
            "Ignoring stream anchor for %s: no recorder spawn recorded", channel
        )
        return

    phi = radio_epoch - (measure_mono - spawn)
    state.set_stream_anchor((channel, phi, spawn))
    hls_event(
        runner,
        EventTypes.UPDATE_STREAM_ANCHOR,
        (channel, phi, spawn),
        channel_id=channel,
    )


def handle_hls_stderror_lines_event(
    event: EventMessage, runner: Runner, state: PlayerState, **_kwargs: Any
) -> None:
    """event.msg == lines: List[str]."""
    do_reset = False
    for line in event.msg:
        runner.log.debug("av error: %s", line)

        if SXM_503_RE.search(line):
            do_reset = True

    if do_reset:
        handle_reset_sxm_event(event, runner, state)


def handle_debug_start_player_event(
    event: EventMessage, runner: Runner, state: PlayerState, **_kwargs: Any
) -> None:
    """
    event.msg ==.

    (player_name: str,
     channel_id: str,
     filename: str,
     stream_protocol: str).
    """
    player_name = event.msg[0]

    channel_id = event.msg[1]
    filename = event.msg[2]
    stream_protocol = event.msg[3]

    if state.stream_channel is not None and channel_id not in state.stream_channel:
        runner.log.warning(
            "Cannot start player, different HLS stream playing: %s",
            state.stream_url,
        )
    else:
        runner.create_worker(
            CLIPlayerWorker,
            player_name,
            filename=filename,
            stream_protocol=stream_protocol,
            sxm_status=state.sxm_running,
            stream_data=(channel_id, state.stream_url),
            raw_live_data=state.get_raw_live(),
        )


def handle_debug_stop_player_event(
    event: EventMessage, runner: Runner, **_kwargs: Any
) -> None:
    """event.msg == player_name: str."""
    worker = runner.workers.get(event.msg)
    if worker is None:
        runner.log.warning("Debug Player %s is not currently running", event.msg)
    else:
        worker.full_stop()
