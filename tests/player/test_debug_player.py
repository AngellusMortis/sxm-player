"""Tests for the debug player."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest
from typing_extensions import override  # noqa: UP035  # typing.override is 3.12+, floor is 3.11

from sxm.player.cli import handle_event
from sxm.player.debug.worker import DebugWorker
from sxm.player.event_queue import EventTypes, Queue
from sxm.player.models import PlayerState
from sxm.player.runner import STOP_WAIT_SECS, Runner, Worker
from sxm.player.signals import SharedFlag
from sxm.player.workers import (
    ArchiveWorker,
    BaseWorker,
    HLSWorker,
    ProcessorWorker,
    ServerWorker,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


class FakeWorker(Worker):
    """
    In-process Worker stand-in.

    only flips a flag the tests can observe.
    """

    def __init__(self, name: str) -> None:
        self.name = name
        self.stopped = False
        self.sxm_status_queue = None
        self.hls_stream_queue = None

    @override
    def full_stop(self, wait_time: float = STOP_WAIT_SECS) -> None:
        self.stopped = True

    @override
    def terminate(self) -> bool:
        return True


class Harness:
    """
    Main-loop view of the debug player.

    helpers push real events onto the runner's queue, and `pump` feeds
    them through the production dispatcher with the same kwargs
    `cli.event_loop` passes its handlers.
    """

    runner: Runner
    state: PlayerState
    debug: DebugWorker
    created: list[tuple[str, dict[str, Any]]]
    kwargs: dict[str, Any]

    def __init__(self, runner: Runner, state: PlayerState, debug: DebugWorker) -> None:
        self.runner = runner
        self.state = state
        self.debug = debug
        self.created: list[tuple[str, dict[str, Any]]] = []
        self.kwargs = {
            "runner": runner,
            "state": state,
            "verbose": True,
            "username": "u",
            "password": "p",
            "host": "127.0.0.1",
            "port": 9999,
            "output_folder": None,
            "reset_songs": False,
            "precache": True,
        }

    def pump(self) -> None:
        """Handle one queued event like `cli.event_loop` would."""
        event = self.runner.event_queue.safe_get()
        if event is not None:
            handle_event(event=event, **self.kwargs)


@pytest.fixture(name="debug_harness")
def debug_harness_fixture(monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    """Build a debug player harness wired to a runner queue."""
    monkeypatch.setattr(
        "sxm.player.runner.configure_root_logger", lambda *_args, **_kwargs: None
    )
    runner = Runner(log_file=None, debug=False)
    state = PlayerState()
    debug = DebugWorker(
        startup_event=SharedFlag(),
        shutdown_event=runner.shutdown_event,
        local_shutdown_event=SharedFlag(),
        event_queue=runner.event_queue,
        name="debug",
    )
    harness = Harness(runner, state, debug)

    def fake_create_worker(
        _worker_class: type[BaseWorker], name: str, *_args: object, **kwargs: Any
    ) -> FakeWorker:
        worker = FakeWorker(name)
        runner.workers[name] = worker
        harness.created.append((name, kwargs))
        return worker

    monkeypatch.setattr(runner, "create_worker", fake_create_worker)

    yield harness

    # drain anything a test left behind before closing the queues
    for queue in runner.queues:
        queue.drain()
        queue.safe_close()


def _register_observer(runner: Runner, name: str) -> tuple[FakeWorker, Queue, Queue]:
    """
    Register a worker entry with real subscriber queues.

    observable instead of vanishing into a None queue.
    """
    hls_queue = runner.create_queue()
    status_queue = runner.create_queue()
    observer = FakeWorker(name)
    observer.hls_stream_queue = hls_queue
    observer.sxm_status_queue = status_queue
    runner.workers[name] = observer
    return observer, hls_queue, status_queue


# an event's payload is whatever its sender put in it
def _get_msg(queue: Queue, msg_type: EventTypes) -> Any | None:  # noqa: ANN401
    """
    Drop unrelated relayed events.

    first event matching `msg_type` (None when absent).
    """
    for event in queue.drain():
        if event.msg_type == msg_type:
            return event.msg
    return None


def test_debug_update_channels_populates_state_and_relays(
    debug_harness: Harness, xm_channels_response: list[dict[str, Any]]
) -> None:
    """Test DebugWorker.update_channels populating state and relaying the channels."""
    _, hls_queue, _ = _register_observer(debug_harness.runner, "observer")

    debug_harness.debug.update_channels(xm_channels_response)
    debug_harness.pump()

    assert len(debug_harness.state.channels) == len(xm_channels_response)
    assert debug_harness.state.get_channel("octane") is not None
    assert _get_msg(hls_queue, EventTypes.UPDATE_CHANNELS) == xm_channels_response


def test_debug_trigger_starts_hls_for_valid_channel(
    debug_harness: Harness, xm_channels_response: list[dict[str, Any]]
) -> None:
    """Test DebugWorker.trigger_hls starting an HLS worker for a valid channel."""
    debug_harness.debug.update_channels(xm_channels_response)
    debug_harness.pump()

    debug_harness.debug.trigger_hls("octane")
    debug_harness.pump()

    assert HLSWorker.NAME in debug_harness.runner.workers
    assert debug_harness.state.stream_channel == "octane"


def test_debug_trigger_invalid_channel_creates_nothing(
    debug_harness: Harness, xm_channels_response: list[dict[str, Any]]
) -> None:
    """Test DebugWorker.trigger_hls creating nothing for an invalid channel."""
    debug_harness.debug.update_channels(xm_channels_response)
    debug_harness.pump()

    debug_harness.debug.trigger_hls("not-a-channel")
    debug_harness.pump()

    assert debug_harness.runner.workers == {}
    assert debug_harness.state.stream_channel is None
    assert debug_harness.created == []


def test_debug_trigger_relays_start_to_requesting_src(
    debug_harness: Harness, xm_channels_response: list[dict[str, Any]]
) -> None:
    """Test DebugWorker.trigger_hls relaying the stream start to a subscribed source."""
    # with an HLS worker already up, a re-trigger from a subscribed source
    # is answered by relaying the running stream's start event to it
    runner = debug_harness.runner
    debug_harness.debug.update_channels(xm_channels_response)
    debug_harness.pump()
    debug_harness.debug.trigger_hls("octane")
    debug_harness.pump()

    _, hls_queue, _ = _register_observer(runner, "debug")
    debug_harness.state.stream_url = "http://localhost:9999/stream.m3u8"
    debug_harness.debug.trigger_hls("octane")
    debug_harness.pump()

    msg = _get_msg(hls_queue, EventTypes.HLS_STREAM_STARTED)
    assert msg == ("octane", "http://localhost:9999/stream.m3u8")


def test_debug_trigger_without_subscribed_src_only_warns(
    debug_harness: Harness, xm_channels_response: list[dict[str, Any]]
) -> None:
    """Test DebugWorker.trigger_hls re-triggering without a subscribed source."""
    # the debug worker is not registered with an hls_stream_queue here, so
    # the re-trigger can only log; no worker is spawned and nothing crashes
    debug_harness.debug.update_channels(xm_channels_response)
    debug_harness.pump()
    debug_harness.debug.trigger_hls("octane")
    debug_harness.pump()

    debug_harness.debug.trigger_hls("octane")
    debug_harness.pump()

    assert list(debug_harness.runner.workers) == [HLSWorker.NAME]
    assert len(debug_harness.created) == 1


def test_debug_hls_started_spawns_archive_and_processor(
    debug_harness: Harness, xm_channels_response: list[dict[str, Any]], tmp_path: Path
) -> None:
    """Test DebugWorker.hls_started spawning the archiver and processor."""
    debug_harness.kwargs["output_folder"] = str(tmp_path)

    debug_harness.debug.update_channels(xm_channels_response)
    debug_harness.pump()
    debug_harness.debug.hls_started(("octane", "http://localhost:9999/stream.m3u8"))
    debug_harness.pump()

    assert debug_harness.state.stream_channel == "octane"
    assert debug_harness.state.stream_url == "http://localhost:9999/stream.m3u8"

    created = dict(debug_harness.created)
    assert created[ArchiveWorker.NAME]["archive_folder"] == str(tmp_path / "archive")
    assert created[ProcessorWorker.NAME]["processed_folder"] == (
        str(tmp_path / "processed")
    )


def test_debug_metadata_updates_state_and_relays(
    debug_harness: Harness,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test DebugWorker.update_metadata updating state and relaying the metadata."""
    _, hls_queue, _ = _register_observer(debug_harness.runner, "observer")

    # the edge payload names the channel by guid, so the catalog must be
    # loaded before the metadata arrives for guid -> channel id resolution
    debug_harness.debug.update_channels(xm_channels_response)
    debug_harness.pump()

    debug_harness.debug.update_metadata(xm_live_channel)
    debug_harness.pump()

    state = debug_harness.state
    assert state.stream_channel == "octane"
    assert state.live is not None
    assert state.radio_time is not None
    assert _get_msg(hls_queue, EventTypes.UPDATE_METADATA) is not None


def test_debug_metadata_without_live_data_is_ignored(debug_harness: Harness) -> None:
    """Test DebugWorker.update_metadata being ignored without live data."""
    # XTRA channels push raw tune/peek payloads (no channel-linear type);
    # the handler drops them instead of crashing on the shape
    debug_harness.debug.update_metadata({"streams": []})
    debug_harness.pump()

    assert debug_harness.state.live is None
    assert debug_harness.state.stream_channel is None


def test_debug_offset_rides_the_raw_live_tuple(debug_harness: Harness) -> None:
    """Test DebugWorker.update_offset storing the offset in the raw live tuple."""
    debug_harness.debug.update_offset(timedelta(seconds=2))
    debug_harness.pump()

    assert debug_harness.state.get_raw_live()[3] == timedelta(seconds=2)


def test_debug_stderr_503_resets_sxm(debug_harness: Harness) -> None:
    """Test DebugWorker.stderr_lines resetting SXM on a 503 line."""
    runner = debug_harness.runner
    runner.workers[ServerWorker.NAME] = FakeWorker(ServerWorker.NAME)
    debug_harness.state.sxm_running = True
    debug_harness.state.stream_channel = "octane"

    debug_harness.debug.stderr_lines(["HTTP 503 Service Unavailable"])
    debug_harness.pump()

    assert ServerWorker.NAME not in runner.workers
    assert debug_harness.state.sxm_running is False
    assert debug_harness.state.stream_channel is None


def test_debug_stderr_without_503_leaves_sxm_alone(debug_harness: Harness) -> None:
    """Test DebugWorker.stderr_lines leaving SXM alone without a 503 line."""
    runner = debug_harness.runner
    runner.workers[ServerWorker.NAME] = FakeWorker(ServerWorker.NAME)
    debug_harness.state.sxm_running = True

    debug_harness.debug.stderr_lines(["[mp3 @ 0x1] Skipping 32 bytes"])
    debug_harness.pump()

    assert ServerWorker.NAME in runner.workers
    assert debug_harness.state.sxm_running is True


def test_debug_play_player_matches_running_stream(debug_harness: Harness) -> None:
    """Test DebugWorker.play_channel starting a player on the running stream."""
    debug_harness.state.stream_channel = "octane"
    debug_harness.state.stream_url = "http://localhost:9999/stream.m3u8"

    debug_harness.debug.play_channel("octane")
    debug_harness.pump()

    assert [name for name, _ in debug_harness.created] == ["debug_player_octane1"]
    kwargs = debug_harness.created[0][1]
    assert kwargs["stream_data"] == ("octane", "http://localhost:9999/stream.m3u8")


def test_debug_play_player_rejects_other_channel(debug_harness: Harness) -> None:
    """Test DebugWorker.play_channel being rejected for another channel."""
    debug_harness.state.stream_channel = "octane"
    debug_harness.state.stream_url = "http://localhost:9999/stream.m3u8"

    debug_harness.debug.play_channel("coffee")
    debug_harness.pump()

    assert debug_harness.created == []


def test_debug_stop_player_full_stops_named_worker(debug_harness: Harness) -> None:
    """Test DebugWorker.stop_player fully stopping the named worker."""
    worker = FakeWorker("debug_player_octane1")
    debug_harness.runner.workers["debug_player_octane1"] = worker

    debug_harness.debug.stop_player("debug_player_octane1")
    debug_harness.pump()

    assert worker.stopped is True


def test_debug_stop_unknown_player_only_warns(
    debug_harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    """Test DebugWorker.stop_player only warning for an unknown player."""
    debug_harness.debug.stop_player("ghost")
    debug_harness.pump()

    assert debug_harness.runner.workers == {}
    assert "not currently running" in caplog.text


def test_debug_events_are_gated_on_verbose(
    debug_harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    """Test handle_event treating debug events as unknown without verbose."""
    # debug events are only dispatched when the CLI runs with --verbose
    debug_harness.kwargs["verbose"] = False
    debug_harness.debug.play_channel("octane")
    debug_harness.pump()

    assert debug_harness.created == []
    assert "Unknown event received" in caplog.text


def test_debug_kill_tears_down_stream(
    debug_harness: Harness, xm_channels_response: list[dict[str, Any]]
) -> None:
    """Test DebugWorker.kill_hls tearing down the stream workers."""
    runner = debug_harness.runner
    debug_harness.debug.update_channels(xm_channels_response)
    debug_harness.pump()
    debug_harness.debug.trigger_hls("octane")
    debug_harness.pump()
    workers = {
        name: FakeWorker(name) for name in (ArchiveWorker.NAME, ProcessorWorker.NAME)
    }
    runner.workers.update(workers)

    debug_harness.debug.kill_hls()
    debug_harness.pump()

    assert runner.workers == {}
    assert all(worker.stopped for worker in workers.values())


def test_debug_full_connect_and_stream_cycle(
    debug_harness: Harness,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test DebugWorker driving a full connect and stream cycle."""
    # the whole journey through the event queue: channels arrive, the
    # HLS stream is triggered and announced, metadata flows, and the
    # teardown removes the stream workers
    observer, hls_queue, _ = _register_observer(debug_harness.runner, "observer")
    state = debug_harness.state

    debug_harness.debug.update_channels(xm_channels_response)
    debug_harness.pump()

    debug_harness.debug.update_metadata(xm_live_channel)
    debug_harness.pump()
    assert state.stream_channel == "octane"

    debug_harness.debug.hls_started(("octane", "http://localhost:9999/stream.m3u8"))
    debug_harness.pump()
    assert _get_msg(hls_queue, EventTypes.HLS_STREAM_STARTED) == (
        "octane",
        "http://localhost:9999/stream.m3u8",
    )

    debug_harness.debug.update_offset(timedelta(seconds=0.5))
    debug_harness.pump()

    debug_harness.debug.kill_hls()
    debug_harness.pump()

    assert state.stream_channel is None
    assert state.stream_url is None
    assert observer.stopped is False
