"""Tests for the CLI player worker."""

from __future__ import annotations

import logging
import time
from multiprocessing import Event
from typing import TYPE_CHECKING, Any, TypeVar

import pytest

from sxm.player.event_queue import EventMessage, EventTypes, Queue
from sxm.player.workers import BaseWorker, CLIPlayerWorker

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


WorkerType = TypeVar("WorkerType", bound=BaseWorker)


# in-process stand-in for what `Runner` hands a spawned worker
class Runtime:
    """Build workers in-process for the worker tests."""

    def __init__(self) -> None:
        self.startup_event = Event()
        self.shutdown_event = Event()
        self.local_shutdown_event = Event()
        self.event_queue = Queue()

    def build(
        self, worker_class: Callable[..., WorkerType], *lead_args: Any, **kwargs: Any
    ) -> WorkerType:
        # mirrors how Runner.worker_wrapper builds workers: lead args
        # first, base-worker arguments as keywords so subscriber workers
        # can declare their own parameters ahead of them
        """Build a worker with the fake runtime wired in."""
        return worker_class(
            *lead_args,
            startup_event=self.startup_event,
            shutdown_event=self.shutdown_event,
            local_shutdown_event=self.local_shutdown_event,
            event_queue=self.event_queue,
            **kwargs,
        )


@pytest.fixture(name="runtime")
def runtime_fixture() -> Iterator[Runtime]:
    """Provide a fresh runtime for the worker tests."""
    rt = Runtime()
    yield rt

    rt.event_queue.safe_close()


@pytest.fixture(name="queues")
def queues_fixture() -> Iterator[Callable[[], Queue]]:
    # mp.Queue leaks a semaphore + feeder thread if it is never closed;
    # every queue made through this factory gets torn down after the test
    """Build event queues and track them for cleanup."""
    created = []

    def factory() -> Queue:
        queue = Queue()
        created.append(queue)
        return queue

    yield factory

    for queue in created:
        queue.safe_close()


class _FakeRecorder:
    """Stand-in for AvRecorder in loop tests."""

    def __init__(self, alive: bool = True) -> None:
        self.alive = alive
        self.stopped = False
        self.error_reads = 0

    def start(self) -> None:
        return None

    def is_alive(self) -> bool:
        return self.alive

    def stop(self) -> None:
        self.stopped = True

    def read_errors(self) -> list[str]:
        self.error_reads += 1
        return ["boom"]


def _build_shared_worker(
    runtime: Runtime, queues: Callable[[], Queue]
) -> CLIPlayerWorker:
    # shared-HLS mode: no channel_id of its own, so the worker falls back
    # to the stream channel the parent state shipped
    return runtime.build(
        CLIPlayerWorker,
        "out.ts",
        True,
        ("octane", None),
        (None, None, None),
        sxm_status_queue=queues(),
        hls_stream_queue=queues(),
    )


def _build_direct_worker(
    runtime: Runtime, queues: Callable[[], Queue]
) -> CLIPlayerWorker:
    # direct-proxy mode: seeded with the playlist URL instead of relying
    # on the shared single-channel HLS stream
    return runtime.build(
        CLIPlayerWorker,
        "out.mp3",
        False,
        ("octane", None),
        (None, None, None, None),
        channel_id="octane",
        stream_url="http://127.0.0.1:9999/api/channels/octane/live.m3u8",
        sxm_status_queue=queues(),
        hls_stream_queue=queues(),
    )


def test_cli_player_falls_back_to_state_channel(
    runtime: Runtime, queues: Callable[[], Queue]
) -> None:
    """Test CLIPlayerWorker falling back to the state stream channel."""
    worker = _build_shared_worker(runtime, queues)

    assert worker.channel_id == "octane"


def test_cli_player_uses_explicit_channel_id(
    runtime: Runtime, queues: Callable[[], Queue]
) -> None:
    """Test CLIPlayerWorker using an explicit channel id."""
    worker = runtime.build(
        CLIPlayerWorker,
        "out.ts",
        False,
        (None, None),
        (None, None, None, None),
        channel_id="nitro",
        sxm_status_queue=queues(),
        hls_stream_queue=queues(),
    )

    assert worker.channel_id == "nitro"
    assert worker.direct_url is None


def test_cli_player_without_any_channel_raises(
    runtime: Runtime, queues: Callable[[], Queue]
) -> None:
    """Test CLIPlayerWorker raising without any channel id."""
    with pytest.raises(RuntimeError, match="No channel_id or stream_url provided"):
        runtime.build(
            CLIPlayerWorker,
            "out.ts",
            False,
            (None, None),
            (None, None, None, None),
            sxm_status_queue=queues(),
            hls_stream_queue=queues(),
        )


def test_cli_player_sxm_status_event(
    runtime: Runtime, queues: Callable[[], Queue]
) -> None:
    """Test CLIPlayerWorker applying an SXM_STATUS event."""
    worker = _build_shared_worker(runtime, queues)

    worker._handle_event(EventMessage("test", EventTypes.SXM_STATUS, False))
    assert worker._state.sxm_running is False

    worker._handle_event(EventMessage("test", EventTypes.SXM_STATUS, True))
    assert worker._state.sxm_running is True


def test_cli_player_stream_started_event(
    runtime: Runtime, queues: Callable[[], Queue]
) -> None:
    """Test CLIPlayerWorker applying an HLS_STREAM_STARTED event."""
    worker = _build_shared_worker(runtime, queues)

    worker._handle_event(
        EventMessage("test", EventTypes.HLS_STREAM_STARTED, ("octane", "udp://x"))
    )

    assert worker._state.stream_data == ("octane", "udp://x")


def test_cli_player_metadata_event(
    runtime: Runtime,
    queues: Callable[[], Queue],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test CLIPlayerWorker applying an UPDATE_METADATA event."""
    worker = _build_shared_worker(runtime, queues)

    worker._handle_event(
        EventMessage(
            "test", EventTypes.UPDATE_METADATA, (None, None, xm_live_channel, None)
        )
    )

    assert worker._state.live is not None


def test_cli_player_channels_event(
    runtime: Runtime,
    queues: Callable[[], Queue],
    xm_channels_response: list[dict[str, Any]],
) -> None:
    """Test CLIPlayerWorker applying an UPDATE_CHANNELS event."""
    worker = _build_shared_worker(runtime, queues)

    worker._handle_event(
        EventMessage("test", EventTypes.UPDATE_CHANNELS, xm_channels_response)
    )

    assert worker._state.get_raw_channels() == xm_channels_response


def test_cli_player_unknown_event_warns(
    runtime: Runtime,
    queues: Callable[[], Queue],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test CLIPlayerWorker warning on an unknown event."""
    worker = _build_shared_worker(runtime, queues)

    with caplog.at_level(logging.WARNING):
        worker._handle_event(EventMessage("test", EventTypes.DEBUG_STOP_PLAYER, None))

    assert "Unknown event received" in caplog.text


def test_cli_player_shared_kill_stops_recorder(
    runtime: Runtime, queues: Callable[[], Queue]
) -> None:
    """Test CLIPlayerWorker stopping its recorder on a shared stream kill."""
    worker = _build_shared_worker(runtime, queues)
    recorder = _FakeRecorder()
    worker._recorder = recorder  # type: ignore[ty:invalid-assignment]  # _FakeRecorder stands in for AvRecorder
    worker._handle_event(
        EventMessage("test", EventTypes.HLS_STREAM_STARTED, ("octane", "udp://x"))
    )

    worker._handle_event(EventMessage("test", EventTypes.KILL_HLS_STREAM, None))

    assert recorder.stopped
    assert worker._recorder is None
    assert worker._state.stream_data == (None, None)


def test_cli_player_direct_kill_leaves_recorder(
    runtime: Runtime, queues: Callable[[], Queue]
) -> None:
    """Test CLIPlayerWorker leaving its recorder on a shared stream kill."""
    worker = _build_direct_worker(runtime, queues)
    recorder = _FakeRecorder()
    worker._recorder = recorder  # type: ignore[ty:invalid-assignment]  # _FakeRecorder stands in for AvRecorder

    worker._handle_event(EventMessage("test", EventTypes.KILL_HLS_STREAM, None))

    assert not recorder.stopped
    assert worker._recorder is recorder
    assert worker._state.stream_data == ("octane", None)


def test_cli_player_dead_recorder_is_cleaned_up(
    runtime: Runtime, queues: Callable[[], Queue]
) -> None:
    """Test CLIPlayerWorker cleaning up a dead recorder."""
    worker = _build_shared_worker(runtime, queues)
    recorder = _FakeRecorder(alive=False)
    worker._recorder = recorder  # type: ignore[ty:invalid-assignment]  # _FakeRecorder stands in for AvRecorder
    worker._handle_event(
        EventMessage("test", EventTypes.HLS_STREAM_STARTED, ("octane", "udp://x"))
    )

    worker.loop()

    assert recorder.stopped
    assert worker._recorder is None
    assert worker._state.stream_data == (None, None)


def test_cli_player_live_recorder_reads_errors(
    runtime: Runtime, queues: Callable[[], Queue]
) -> None:
    """Test CLIPlayerWorker reading errors from a live recorder."""
    worker = _build_shared_worker(runtime, queues)
    recorder = _FakeRecorder()
    worker._recorder = recorder  # type: ignore[ty:invalid-assignment]  # _FakeRecorder stands in for AvRecorder
    worker._handle_event(
        EventMessage("test", EventTypes.HLS_STREAM_STARTED, ("octane", "udp://x"))
    )

    worker.loop()

    assert recorder.error_reads == 1
    assert worker._recorder is recorder


def test_cli_player_dead_stream_cleans_recorder(
    runtime: Runtime, queues: Callable[[], Queue]
) -> None:
    """Test CLIPlayerWorker cleaning up when the stream is dead."""
    worker = _build_shared_worker(runtime, queues)
    recorder = _FakeRecorder()
    worker._recorder = recorder  # type: ignore[ty:invalid-assignment]  # _FakeRecorder stands in for AvRecorder
    worker._state.sxm_running = False

    worker.loop()

    assert recorder.stopped
    assert worker._recorder is None
    assert worker._state.stream_data == (None, None)


def test_cli_player_cooldown_skips_hls_request(
    runtime: Runtime, queues: Callable[[], Queue]
) -> None:
    """Test CLIPlayerWorker skipping an HLS request during cooldown."""
    worker = _build_shared_worker(runtime, queues)
    worker._state.sxm_running = True
    worker._state.update_stream_data((None, None))
    worker._event_cooldown = time.monotonic() + 1000

    worker.loop()

    assert runtime.event_queue.safe_get() is None


def test_cli_player_valid_loop_without_url_is_noop(
    runtime: Runtime, queues: Callable[[], Queue]
) -> None:
    """Test CLIPlayerWorker doing nothing in a valid loop without a URL."""
    worker = _build_shared_worker(runtime, queues)
    worker._state.update_stream_data((None, None))

    worker._valid_stream_loop()

    assert worker._recorder is None
    assert runtime.event_queue.safe_get() is None


def test_cli_player_cleanup_without_recorder_clears_stream(
    runtime: Runtime, queues: Callable[[], Queue]
) -> None:
    """Test CLIPlayerWorker clearing stream data on cleanup."""
    worker = _build_shared_worker(runtime, queues)
    worker._handle_event(
        EventMessage("test", EventTypes.HLS_STREAM_STARTED, ("octane", "udp://x"))
    )

    worker.cleanup()

    assert worker._state.stream_data == (None, None)


def test_cli_player_shared_mode_requests_hls_stream(
    runtime: Runtime, queues: Callable[[], Queue]
) -> None:
    """Test CLIPlayerWorker requesting the HLS stream in shared mode."""
    worker = _build_shared_worker(runtime, queues)
    worker._state.sxm_running = True
    worker._state.update_stream_data((None, None))

    worker.loop()

    event = runtime.event_queue.safe_get()
    assert event is not None
    assert event.msg_type == EventTypes.TRIGGER_HLS_STREAM
    assert event.msg == ("octane", "udp")


def test_cli_player_invalid_loop_without_sxm_is_noop(
    runtime: Runtime, queues: Callable[[], Queue]
) -> None:
    """Test CLIPlayerWorker doing nothing in an invalid loop without SXM."""
    worker = _build_shared_worker(runtime, queues)
    worker._state.sxm_running = False

    worker.loop()

    assert runtime.event_queue.safe_get() is None


def test_cli_player_ts_output_stream_copies(
    runtime: Runtime, queues: Callable[[], Queue], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test CLIPlayerWorker stream-copying a .ts output from a shared URL."""
    monkeypatch.setattr("sxm.player.workers.cli.time.sleep", lambda _secs: None)
    recorders: list[Any] = []
    monkeypatch.setattr(
        "sxm.player.workers.cli.AvRecorder",
        lambda *args, **kwargs: recorders.append((args, kwargs)) or _FakeRecorder(),
    )

    worker = _build_shared_worker(runtime, queues)
    worker._handle_event(
        EventMessage("test", EventTypes.HLS_STREAM_STARTED, ("octane", "udp://x"))
    )
    worker._state.sxm_running = True
    worker.loop()

    assert recorders[0][0] == ("udp://x", ["out.ts"])
    assert recorders[0][1]["input_format"] == "mpegts"
    assert "mp3_output" not in recorders[0][1]


def test_cli_player_mp3_output_transcodes(
    runtime: Runtime, queues: Callable[[], Queue], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test CLIPlayerWorker transcoding a .mp3 output from a proxy playlist."""
    monkeypatch.setattr("sxm.player.workers.cli.time.sleep", lambda _secs: None)
    recorders: list[Any] = []
    monkeypatch.setattr(
        "sxm.player.workers.cli.AvRecorder",
        lambda *args, **kwargs: recorders.append((args, kwargs)) or _FakeRecorder(),
    )

    worker = _build_direct_worker(runtime, queues)
    worker._state.sxm_running = True
    worker.loop()

    assert recorders[0][0] == (
        "http://127.0.0.1:9999/api/channels/octane/live.m3u8",
        [],
    )
    assert recorders[0][1]["input_format"] == "hls"
    assert recorders[0][1]["mp3_output"] == "out.mp3"
