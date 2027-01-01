"""Tests for the player workers."""

from __future__ import annotations

import logging
import os
import pathlib
import tempfile
import time
from datetime import UTC, datetime, timedelta, tzinfo
from multiprocessing import Event
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    TypeVar,
    cast,
    override,
)
from unittest.mock import Mock

import httpx
import pytest

import sxm.player.workers.base as worker_base
from sxm.models import XMEpisodeMarker, XMLiveChannel
from sxm.player import TerminateInterrupt
from sxm.player.av import AvRecorder
from sxm.player.db import init_db
from sxm.player.event_queue import EventMessage, EventTypes, Queue
from sxm.player.models import DBEpisode
from sxm.player.utils import (
    AudioFormat,
    create_fs_datetime,
)
from sxm.player.workers import (
    ArchiveWorker,
    BaseWorker,
    CLIPlayerWorker,
    ComboLoopedWorker,
    EventedWorker,
    HLSLoopedWorker,
    HLSWorker,
    LoopedWorker,
    SXMLoopedWorker,
)
from sxm.player.workers.archiver import STALLED_PASSES_BEFORE_RESET
from sxm.player.workers.hls import SOCKET_TEMP_DIR, STREAM_FILE_GRACE
from sxm.player.workers.status import StatusWorker
from tests._adts import adts_bytes, mpegts_file, segment_folder

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from sxm.player.signals import SharedFlag


# a 3s 44100 Hz mono AAC tone, generated once per session with PyAV
@pytest.fixture(scope="session", name="adts")
def adts_fixture() -> bytes:
    """3s 44100 Hz ADTS fixture generated with PyAV."""
    return adts_bytes(44100, 3)


# a single-segment HLS playlist whose first segment starts at a high media
# sequence: the HLS demuxer emits a leading packet with duration 0 at the
# same PTS as its successor, and the successor's duration equals the gap
# to the next packet, so the old rebase landed the successor on the next
# packet's PTS and the mpegts muxer rejected it (EINVAL)
@pytest.fixture(scope="session", name="hls_playlist")
def hls_playlist_fixture(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """HLS playlist fixture generated with PyAV."""
    folder = tmp_path_factory.mktemp("hls")
    segment_folder(folder, 12, 3)
    playlist = folder / "last.m3u8"
    playlist.write_text(
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        "#EXT-X-MEDIA-SEQUENCE:3\n"
        "#EXT-X-TARGETDURATION:3\n"
        "#EXTINF:3.0,\n"
        "seg_003.ts\n"
        "#EXT-X-ENDLIST\n"
    )
    return playlist


class FakeClock:
    # worker loops tick off time.monotonic()/time.sleep(); a fake module
    # lets the in-process tests run the loops instantly and deterministically
    """Fake clock with controllable monotonic time and sleep."""

    def __init__(self) -> None:
        self.now = 100.0

    def monotonic(self) -> float:
        """Return the current fake monotonic time."""
        value = self.now
        self.now += 1
        return value

    def sleep(self, seconds: float) -> None:
        """Advance the fake clock by at least one second."""
        self.now += max(seconds, 1)


@pytest.fixture(name="clock")
def clock_fixture(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    """Provide a fake clock for the worker tests."""
    fake = FakeClock()
    monkeypatch.setattr(worker_base, "time", fake)
    return fake


@pytest.fixture(name="no_signal_installation", autouse=True)
def no_signal_installation_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    # BaseWorker.start() installs SIGINT/SIGTERM handlers; running workers
    # in-process must not take over the pytest process's signals
    """Disable signal installation for the worker tests."""
    monkeypatch.setattr(worker_base, "init_signals", lambda *_args, **_kwargs: None)


@pytest.fixture(name="queues")
def queues_fixture() -> Iterator[Callable[[], Queue]]:
    # mp.Queue leaks a semaphore + feeder thread if it is never closed;
    # every queue made through this factory gets torn down after the test.
    # safe_close() because a queue holding an event no one drained can
    # wedge its feeder mid-write, and an unbounded join_thread() in this
    # teardown would hang the whole pytest session
    """Build event queues and track them for cleanup."""
    created = []

    def factory() -> Queue:
        queue = Queue()
        created.append(queue)
        return queue

    yield factory

    for queue in created:
        queue.safe_close()


@pytest.fixture(name="eastern_tz")
def eastern_tz_fixture() -> Iterator[None]:
    # pin the machine to a non-UTC zone so tests that compare local and
    # UTC timestamps fail deterministically everywhere, not just on hosts
    # that happen to run in a US timezone
    """Set the timezone to US Eastern for the worker tests."""
    original = os.environ.get("TZ")
    os.environ["TZ"] = "America/New_York"
    time.tzset()
    yield
    if original is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = original
    time.tzset()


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


def _event(msg: bool | str) -> EventMessage:
    return EventMessage("test-src", EventTypes.SXM_STATUS, msg)


def _raise_terminate() -> None:
    raise TerminateInterrupt


def test_terminate_interrupt_is_not_an_exception() -> None:
    """Test TerminateInterrupt deriving from BaseException."""
    # shutdown cannot be swallowed: TerminateInterrupt derives from
    # BaseException so a worker's broad `except Exception` cannot catch it
    caught_as_exception = False
    raised = False
    try:
        try:
            _raise_terminate()
        except Exception:  # noqa: BLE001
            caught_as_exception = True
    except TerminateInterrupt:
        raised = True

    assert raised
    assert not caught_as_exception


def test_base_worker_run_is_abstract(runtime: Runtime) -> None:
    """Test BaseWorker.run being abstract."""
    worker = runtime.build(BaseWorker)

    with pytest.raises(NotImplementedError):
        worker.run()


def test_base_worker_start_runs_and_flags_startup(runtime: Runtime) -> None:
    """Test BaseWorker.start running the worker and flagging startup."""

    class RunningWorker(BaseWorker):
        @override
        def run(self) -> None:
            self.ran = True
            self.shutdown_event.set()

    worker = runtime.build(RunningWorker)
    worker.start()

    assert worker.ran
    assert runtime.startup_event.is_set()
    assert runtime.shutdown_event.is_set()


def test_base_worker_signals_stop_only_that_worker(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test BaseWorker signal handlers stopping only that worker."""
    # a worker's own SIGINT/SIGTERM must set its local shutdown flag, never
    # the shared one: the supervisor escalates a stuck stop() to terminate(),
    # and a scoped SIGTERM setting the shared flag shut down every worker in
    # the runner at once
    calls = []

    def capture(
        shutdown_event: SharedFlag,
        _int_handler: Callable[..., None],
        _term_handler: Callable[..., None],
    ) -> None:
        calls.append(shutdown_event)

    monkeypatch.setattr(worker_base, "init_signals", capture)
    worker = runtime.build(BaseWorker)

    worker.init_signals()

    assert calls == [worker.local_shutdown_event]
    assert not worker.shutdown_event.is_set()


def test_base_worker_pushes_events_to_shared_queue(runtime: Runtime) -> None:
    """Test BaseWorker.push_event pushing to the shared queue."""
    worker = runtime.build(BaseWorker)

    worker.push_event(EventMessage(worker.name, EventTypes.SXM_STATUS, "hello"))

    received = runtime.event_queue.safe_get(timeout=5)
    assert received is not None
    assert received.msg == "hello"


def test_looped_worker_lifecycle(runtime: Runtime, clock: FakeClock) -> None:
    """Test LoopedWorker lifecycle."""

    class CountingWorker(LoopedWorker):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.seen = []
            super().__init__(*args, **kwargs)

        @override
        def setup(self) -> None:
            self.seen.append("setup")

        @override
        def loop(self) -> None:
            self.seen.append("loop")
            if self.seen.count("loop") >= 3:
                self.shutdown_event.set()

        @override
        def cleanup(self) -> None:
            self.seen.append("cleanup")

    worker = runtime.build(CountingWorker)
    worker.start()

    assert worker.seen == ["setup", "loop", "loop", "loop", "cleanup"]


def test_evented_worker_dispatches_queued_events_in_order(
    runtime: Runtime, clock: FakeClock, queues: Callable[[], Queue]
) -> None:
    """Test EventedWorker dispatching queued events in order."""
    inbox = queues()

    class DispatchingWorker(EventedWorker):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.handled = []
            super().__init__(*args, **kwargs)
            self._event_queues = [inbox]

        @override
        def _handle_event(self, event: EventMessage) -> None:
            self.handled.append(event.msg)
            # the worker pulls one event per loop pass, so shut down once
            # the two seeded events have both been delivered
            if len(self.handled) >= 2:
                self.local_shutdown_event.set()

        @override
        def loop(self) -> None:
            pass

    inbox.safe_put(_event("first"))
    inbox.safe_put(_event("second"))

    worker = runtime.build(DispatchingWorker)
    worker.start()

    # both events were queued before start(); delivery order is queue FIFO
    assert worker.handled == ["first", "second"]


def test_evented_worker_contains_exceptions(
    runtime: Runtime,
    clock: FakeClock,
    queues: Callable[[], Queue],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test EventedWorker containing handler exceptions."""
    # a handler bug must not escape the worker: it logs the error, still
    # cleans up, and lets the supervisor see a clean exit
    inbox = queues()

    class ExplodingWorker(EventedWorker):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.cleaned_up = False
            super().__init__(*args, **kwargs)
            self._event_queues = [inbox]

        @override
        def _handle_event(self, event: EventMessage) -> None:
            msg = "boom"
            raise ValueError(msg)

        @override
        def cleanup(self) -> None:
            self.cleaned_up = True

    inbox.safe_put(_event("trigger"))

    with caplog.at_level(logging.ERROR):
        worker = runtime.build(ExplodingWorker)
        worker.start()

    assert worker.cleaned_up
    assert "boom" in caplog.text
    # the traceback is logged (exc_info=True) so the supervisor's exitcode
    # report has the failure story alongside it
    assert any(record.exc_info for record in caplog.records)


def test_evented_worker_cleans_up_and_releases_queue_on_interrupt(
    runtime: Runtime, queues: Callable[[], Queue], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test EventedWorker cleaning up and releasing its queue on interrupt."""

    # a Ctrl-C/SIGTERM exception mid-loop must still run cleanup and
    # release the event queue's feeder (a wedged one ignores SIGTERM)
    class InterruptedWorker(EventedWorker):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.cleaned_up = False
            super().__init__(*args, **kwargs)
            self._event_queues = []

        @override
        def loop(self) -> None:
            raise KeyboardInterrupt

        @override
        def cleanup(self) -> None:
            self.cleaned_up = True

    worker = runtime.build(InterruptedWorker)
    released = []
    monkeypatch.setattr(worker, "_release_event_queue", lambda: released.append(1))

    worker.start()

    assert worker.cleaned_up
    assert released == [1]


def test_evented_worker_first_loop_ignores_clock_epoch(
    runtime: Runtime, queues: Callable[[], Queue], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test EventedWorker first loop ignoring the clock epoch."""

    # `time.monotonic()` has no defined epoch: on a freshly-booted (or
    # VM-restored) machine it can still be seconds away from zero, and a
    # worker that never set a loop deadline must still run its first loop
    # on the first pass instead of waiting for the clock to pass its delay
    class FreshBootClock:
        def monotonic(self) -> float:
            return 5.0

        def sleep(self, seconds: float) -> None:
            pass

    monkeypatch.setattr(worker_base, "time", FreshBootClock())

    inbox = queues()

    class DelayedWorker(EventedWorker):
        _delay = 600

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.loops = 0
            super().__init__(*args, **kwargs)
            self._event_queues = [inbox]

        @override
        def _handle_event(
            self, event: EventMessage
        ) -> None:  # a shutdown event queued before start guarantees the run loop
            # exits after its first pass, so a regression can fail this
            # test instead of hanging it
            self.local_shutdown_event.set()

        @override
        def loop(self) -> None:
            self.loops += 1

    inbox.safe_put(_event("shutdown"))

    worker = runtime.build(DelayedWorker)
    worker.start()

    assert worker.loops == 1


def test_sxm_looped_worker_tracks_status(
    runtime: Runtime,
    clock: FakeClock,
    queues: Callable[[], Queue],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test SXMLoopedWorker tracking the SXM status."""
    status_queue = queues()

    class StatusWorker(SXMLoopedWorker):
        @override
        def _handle_event(self, event: EventMessage) -> None:
            super()._handle_event(event)
            # the unsubscribed event is seeded last, so every subscribed
            # event has been delivered by the time the worker shuts down
            if event.msg_type != EventTypes.SXM_STATUS:
                self.local_shutdown_event.set()

        @override
        def loop(self) -> None:
            pass

        @property
        def sxm_status(self) -> bool:
            return self._state.sxm_running

    status_queue.safe_put(_event(False))
    status_queue.safe_put(
        EventMessage("test-src", EventTypes.DEBUG_STOP_PLAYER, "ignored")
    )

    with caplog.at_level(logging.WARNING):
        worker = runtime.build(StatusWorker, True, sxm_status_queue=status_queue)
        worker.start()

    # seeded from spawn kwargs, then updated by the queued event
    assert worker.sxm_status_queue is status_queue
    assert worker.sxm_status is False
    # events the worker does not subscribe to are logged and dropped
    assert "Unknown event received" in caplog.text


def test_hls_looped_worker_reacts_to_stream_events(
    runtime: Runtime,
    clock: FakeClock,
    queues: Callable[[], Queue],
    caplog: pytest.LogCaptureFixture,
    xm_channels_response: list[dict[str, Any]],
    xm_live_channel: dict[str, Any],
) -> None:
    """Test HLSLoopedWorker reacting to stream events."""
    stream_queue = queues()

    class StreamWorker(HLSLoopedWorker):
        @override
        def _handle_event(self, event: EventMessage) -> None:
            super()._handle_event(event)
            # the KILL event is seeded last, so shutting down on it proves
            # every event before it was dispatched first
            if event.msg_type == EventTypes.KILL_HLS_STREAM:
                self.local_shutdown_event.set()

        @override
        def loop(self) -> None:
            pass

        @property
        def state_stream_data(self) -> tuple[str | None, str | None]:
            return self._state.stream_data

        @property
        def live_id(self) -> str | None:
            if self._state.live is None:
                return None
            return self._state.live.guid

        @property
        def num_channels(self) -> int:
            return len(self._state.channels)

    # UPDATE_METADATA carries the (start_time, offset, raw) tuple that
    # `PlayerState.get_raw_live()` produces, not a bare payload
    stream_queue.safe_put(
        EventMessage(
            "test-src", EventTypes.HLS_STREAM_STARTED, ("octane", "http://localhost/s")
        )
    )
    stream_queue.safe_put(
        EventMessage(
            "test-src", EventTypes.UPDATE_METADATA, (None, None, xm_live_channel)
        )
    )
    stream_queue.safe_put(
        EventMessage("test-src", EventTypes.UPDATE_CHANNELS, xm_channels_response)
    )
    stream_queue.safe_put(
        EventMessage("test-src", EventTypes.DEBUG_STOP_PLAYER, "ignored")
    )
    stream_queue.safe_put(EventMessage("test-src", EventTypes.KILL_HLS_STREAM, None))

    with caplog.at_level(logging.WARNING):
        worker = runtime.build(StreamWorker, hls_stream_queue=stream_queue)
        worker.start()

    assert worker.hls_stream_queue is stream_queue
    assert worker.state_stream_data == ("octane", "http://localhost/s")
    assert worker.live_id == "0fed9647-cc82-24d7-526d-98762e8a52cd"
    assert worker.num_channels == len(xm_channels_response)
    assert "Unknown event received" in caplog.text
    # the KILL event shut the worker's loop down
    assert runtime.local_shutdown_event.is_set()


def test_combo_looped_worker_subscribes_to_both_feeds(
    runtime: Runtime, clock: FakeClock, queues: Callable[[], Queue]
) -> None:
    """Test ComboLoopedWorker subscribing to both feeds."""
    status_queue = queues()
    stream_queue = queues()

    class ComboWorker(ComboLoopedWorker):
        # ComboLoopedWorker leaves _handle_event abstract (real workers like
        # CLIPlayerWorker implement it), so a minimal dispatcher stands in
        @override
        def _handle_event(self, event: EventMessage) -> None:
            if event.msg_type == EventTypes.SXM_STATUS:
                self._state.sxm_running = event.msg
            elif event.msg_type == EventTypes.KILL_HLS_STREAM:
                self.local_shutdown_event.set()
            else:
                self._log.warning(
                    f"Unknown event received: {event.msg_src}, {event.msg_type}"
                )

        @override
        def loop(self) -> None:
            pass

        @property
        def sxm_status(self) -> bool:
            return self._state.sxm_running

    status_queue.safe_put(_event(False))
    stream_queue.safe_put(EventMessage("test-src", EventTypes.KILL_HLS_STREAM, None))

    worker = runtime.build(
        ComboWorker,
        True,
        (None, None),
        (None, None, None),
        sxm_status_queue=status_queue,
        hls_stream_queue=stream_queue,
    )
    worker.start()

    assert worker.sxm_status_queue is status_queue
    assert worker.hls_stream_queue is stream_queue
    assert worker.sxm_status is False
    assert runtime.local_shutdown_event.is_set()


def _build_cli_player_worker(
    runtime: Runtime, queues: Callable[[], Queue]
) -> CLIPlayerWorker:
    # an in-process CLI player worker for exercising the av recorder it
    # mixes in; the loop is never started
    return runtime.build(
        CLIPlayerWorker,
        "out.ts",
        True,
        ("octane", None),
        (None, None, None),
        sxm_status_queue=queues(),
        hls_stream_queue=queues(),
    )


def test_av_recorder_copies_to_two_outputs(adts: bytes, tmp_path: pathlib.Path) -> None:
    """Test AvRecorder copying HLS input to a ts and an adts output."""
    source = tmp_path / "tone.aac"
    source.write_bytes(adts)
    recorder = AvRecorder(
        str(source),
        [str(tmp_path / "out.ts"), str(tmp_path / "out.aac")],
        input_format="adts",
    )
    recorder.start()
    while recorder.is_alive():
        time.sleep(0.1)
    assert recorder.read_errors() == []
    assert (tmp_path / "out.ts").stat().st_size > 0
    assert (tmp_path / "out.aac").stat().st_size > 0


def test_av_recorder_survives_zero_duration_leading_packet(
    hls_playlist: Path, tmp_path: pathlib.Path
) -> None:
    """Test AvRecorder rebasing a zero-duration leading HLS packet."""
    recorder = AvRecorder(
        str(hls_playlist),
        [str(tmp_path / "out.ts"), str(tmp_path / "out.aac")],
        input_format="hls",
    )
    recorder.start()
    deadline = time.monotonic() + 30
    while recorder.is_alive() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not recorder.is_alive()
    assert recorder.read_errors() == []
    assert (tmp_path / "out.ts").stat().st_size > 0
    assert (tmp_path / "out.aac").stat().st_size > 0


# the HLS demuxer re-bases each segment's first packet to a fixed PTS, so
# a playlist whose second segment also starts at that base yields a
# packet with an earlier PTS than its predecessor, and the mpegts muxer
# rejects it (EINVAL) even when the zero-duration leading packet is fixed
@pytest.fixture(scope="session", name="hls_rebased_playlist")
def hls_rebased_playlist_fixture(
    tmp_path_factory: pytest.TempPathFactory,
) -> Path:
    """HLS playlist fixture whose second segment re-bases to a fixed PTS."""
    folder = tmp_path_factory.mktemp("hls_rebased")
    mpegts_file(folder / "tiny.ts", 44100, 1)
    playlist = folder / "rebased.m3u8"
    playlist.write_text(
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        "#EXT-X-MEDIA-SEQUENCE:10\n"
        "#EXT-X-TARGETDURATION:3\n"
        "#EXTINF:1.0,\n"
        "tiny.ts\n"
        "#EXTINF:1.0,\n"
        "tiny.ts\n"
        "#EXT-X-ENDLIST\n"
    )
    return playlist


def test_av_recorder_survives_rebased_second_segment(
    hls_rebased_playlist: Path, tmp_path: pathlib.Path
) -> None:
    """Test AvRecorder rebasing a second segment that starts at an earlier PTS."""
    recorder = AvRecorder(
        str(hls_rebased_playlist),
        [str(tmp_path / "out.ts"), str(tmp_path / "out.aac")],
        input_format="hls",
    )
    recorder.start()
    deadline = time.monotonic() + 30
    while recorder.is_alive() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not recorder.is_alive()
    assert recorder.read_errors() == []
    assert (tmp_path / "out.ts").stat().st_size > 0
    assert (tmp_path / "out.aac").stat().st_size > 0


def test_av_recorder_stop_is_safe_twice(adts: bytes, tmp_path: pathlib.Path) -> None:
    """Test AvRecorder.stop being safe to call twice."""
    source = tmp_path / "tone.aac"
    source.write_bytes(adts)
    recorder = AvRecorder(str(source), [str(tmp_path / "out.ts")], input_format="adts")
    recorder.start()
    recorder.stop()
    recorder.stop()
    assert not recorder.is_alive()
    assert recorder.read_errors() == []


def _build_direct_cli_player_worker(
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


def test_cli_player_shared_mode_requests_hls_stream(
    runtime: Runtime, queues: Callable[[], Queue]
) -> None:
    """Test CLIPlayerWorker requesting the HLS stream in shared mode."""
    # without a direct playlist URL, the worker asks the runner to start
    # the shared HLS stream for its channel
    worker = _build_cli_player_worker(runtime, queues)
    worker._state.sxm_running = True

    worker.loop()

    event = runtime.event_queue.safe_get()
    assert event is not None
    assert event.msg_type == EventTypes.TRIGGER_HLS_STREAM
    assert event.msg == ("octane", "udp")


def test_cli_player_direct_mode_never_requests_hls_stream(
    runtime: Runtime, queues: Callable[[], Queue]
) -> None:
    """Test CLIPlayerWorker never requesting the HLS stream in direct mode."""
    # a direct-mode worker reads its own proxy playlist, so a missing
    # shared stream is not a reason to trigger one
    worker = _build_direct_cli_player_worker(runtime, queues)
    worker._state.sxm_running = False

    worker.loop()
    worker.loop()

    assert runtime.event_queue.safe_get() is None


def test_cli_player_recorder_follows_playback_url_format(
    runtime: Runtime, queues: Callable[[], Queue], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test CLIPlayerWorker building an AvRecorder per playback URL format."""
    # mpegts input framing only fits the shared HLS playback URL; a direct
    # proxy playlist (.m3u8) is fed to av untyped, and a .mp3 output
    # transcodes
    monkeypatch.setattr("sxm.player.workers.cli.time.sleep", lambda _secs: None)
    recorders: list[Any] = []
    monkeypatch.setattr(
        "sxm.player.workers.cli.AvRecorder",
        lambda *args, **kwargs: recorders.append((args, kwargs)) or _FakeRecorder(),
    )

    shared = _build_cli_player_worker(runtime, queues)
    shared._handle_event(
        EventMessage("test", EventTypes.HLS_STREAM_STARTED, ("octane", "udp://x"))
    )
    shared._state.sxm_running = True
    shared.loop()

    direct = _build_direct_cli_player_worker(runtime, queues)
    direct._state.sxm_running = True
    direct.loop()

    assert recorders[0][0] == ("udp://x", ["out.ts"])
    assert recorders[0][1]["input_format"] == "mpegts"
    assert recorders[1][0] == (
        "http://127.0.0.1:9999/api/channels/octane/live.m3u8",
        [],
    )
    assert recorders[1][1]["input_format"] == "hls"
    assert recorders[1][1]["mp3_output"] == "out.mp3"


class _FakeRecorder:
    """Stand-in for AvRecorder in loop tests."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        return None

    def start(self) -> None:
        return None

    def is_alive(self) -> bool:
        return True

    def stop(self) -> None:
        return None

    def read_errors(self) -> list[str]:
        return []


def test_cli_player_direct_mode_ignores_shared_stream_kill(
    runtime: Runtime, queues: Callable[[], Queue]
) -> None:
    """Test CLIPlayerWorker ignoring a shared stream kill in direct mode."""
    # tearing down the shared HLS stream must not stop a direct recorder;
    # a shared-mode worker instead clears its stream data and stops ffmpeg
    direct = _build_direct_cli_player_worker(runtime, queues)
    direct._handle_event(
        EventMessage("test", EventTypes.HLS_STREAM_STARTED, ("octane", "udp://x"))
    )

    direct._handle_event(EventMessage("test", EventTypes.KILL_HLS_STREAM, None))

    assert direct._state.stream_data == ("octane", "udp://x")

    shared = _build_cli_player_worker(runtime, queues)
    shared._handle_event(
        EventMessage("test", EventTypes.HLS_STREAM_STARTED, ("octane", "udp://x"))
    )

    shared._handle_event(EventMessage("test", EventTypes.KILL_HLS_STREAM, None))

    assert shared._state.stream_data == (None, None)


def test_archiver_removes_strays_only_from_streams_folder(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test ArchiveWorker removing strays only from the streams folder."""
    # files in the streams folder that do not belong to the live channel
    # are culled — from the streams folder itself. A bare-basename unlink
    # would instead delete an identically-named innocent file in the
    # worker's current working directory (or raise and kill the worker)
    stream_folder = tmp_path / "streams"
    archive_folder = tmp_path / "archives"
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)

    # same-named innocent file in the working directory
    (cwd / "someoneelse.aac").write_bytes(b"innocent")
    # strays: wrong channel, a non-audio file, and a right-channel legacy
    # .mp3 stream file from before the m4a switch
    stream_folder.mkdir()
    (stream_folder / "someoneelse.aac").write_bytes(b"stray")
    (stream_folder / "readme.txt").write_bytes(b"also stray")
    (stream_folder / "octane.mp3").write_bytes(b"legacy stray")

    worker = runtime.build(
        ArchiveWorker,
        str(stream_folder),
        str(archive_folder),
        stream_data=("octane", None),
        # an empty listing seeds the channel lookup without wiping the
        # stream data the way an unset (None) listing does
        channels=[],
        hls_stream_queue=queues(),
    )

    worker.loop()

    assert list(stream_folder.iterdir()) == []
    assert (cwd / "someoneelse.aac").read_bytes() == b"innocent"


def test_archiver_dropoff_ages_by_modification_time(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    eastern_tz: None,
) -> None:
    """Test ArchiveWorker aging archives by modification time."""
    # archives are pruned by when the file was last written (mtime), not
    # when it was last read (atime), and the timestamp is interpreted in
    # UTC rather than local time stamped as UTC:
    #  * aged.m4a was written 26 hours ago but read just now — the old
    #    atime logic kept it alive (and the local-as-UTC stamp made it
    #    look 5 hours younger on a New York clock), filling the disk
    #  * fresh.m4a was written moments ago but not read for 30 hours —
    #    the old atime logic deleted a fresh recording
    stream_folder = tmp_path / "streams"
    archive_folder = tmp_path / "archives"
    channel_folder = archive_folder / "octane"
    channel_folder.mkdir(parents=True)

    now = time.time()
    aged = channel_folder / "aged.m4a"
    aged.write_bytes(b"aged")
    os.utime(aged, (now, now - 26 * 3600))
    fresh = channel_folder / "fresh.m4a"
    fresh.write_bytes(b"fresh")
    os.utime(fresh, (now - 30 * 3600, now))

    # a stream file old enough to have a full chunk to archive, so the
    # pruning pass actually runs (junk bytes: ffmpeg splicing fails and
    # is swallowed, which is fine — this test is about pruning)
    stream_folder.mkdir()
    (stream_folder / "octane.aac").write_bytes(b"junk")
    os.utime(stream_folder / "octane.aac", (now - 20 * 60, now - 20 * 60))

    worker = runtime.build(
        ArchiveWorker,
        str(stream_folder),
        str(archive_folder),
        stream_data=("octane", None),
        # an empty listing seeds the channel lookup without wiping the
        # stream data the way an unset (None) listing does
        channels=[],
        hls_stream_queue=queues(),
    )

    worker.loop()

    assert not aged.exists()
    assert fresh.exists()


def _retention_archiver(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    live: dict[str, Any],
) -> ArchiveWorker:
    """
    Build an archiver whose channel has an airing-but-unspliced show.

    20-minute-old stream file so a chunk gets made and pruning runs.
    """
    stream_folder = tmp_path / "streams"
    stream_folder.mkdir()
    now = time.time()
    stream_file = stream_folder / "octane.aac"
    stream_file.write_bytes(b"junk")
    os.utime(stream_file, (now - 20 * 60, now - 20 * 60))

    return runtime.build(
        ArchiveWorker,
        str(stream_folder),
        str(tmp_path / "archives"),
        stream_data=("octane", None),
        channels=[],
        raw_live_data=(None, None, live, None),
        processed_folder=str(tmp_path / "processed"),
        hls_stream_queue=queues(),
    )


def _aged_chunk(
    channel_folder: pathlib.Path, name: str, hours_old: float = 26
) -> pathlib.Path:
    """Build a chunk past the 24h drop-off, aged by modification time."""
    chunk = channel_folder / name
    chunk.write_bytes(b"aged")
    now = time.time()
    os.utime(chunk, (now, now - hours_old * 3600))
    return chunk


def _show_chunk_name(marker: XMEpisodeMarker) -> str:
    """Build a chunk name whose window covers the show's entire padded span."""
    return (
        f"octane.{create_fs_datetime(marker.time - timedelta(hours=1))}"
        f".{create_fs_datetime(marker.time + marker.duration + timedelta(hours=1))}"
        ".m4a"
    )


def test_archiver_keeps_old_chunks_a_pending_show_needs(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    xm_live_channel: dict[str, Any],
) -> None:
    """Test ArchiveWorker keeping old chunks a pending show needs."""
    # a chunk past the 24h drop-off is normally deleted, but a show that
    # aired and was never spliced still needs its chunks: they survive
    # cleanup until the processor catches up
    marker = XMLiveChannel.from_dict(xm_live_channel).episode_markers[0]
    worker = _retention_archiver(runtime, queues, tmp_path, xm_live_channel)
    channel_folder = tmp_path / "archives" / "octane"
    channel_folder.mkdir(parents=True)
    aged = _aged_chunk(channel_folder, _show_chunk_name(marker))

    worker.loop()

    assert aged.exists()


def test_archiver_deletes_old_chunks_once_a_show_is_processed(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    xm_live_channel: dict[str, Any],
) -> None:
    """Test ArchiveWorker deleting old chunks once a show is processed."""
    # once every show the chunk covers is in the database it is no
    # longer needed, and the 24h prune takes it as usual. the other
    # fixture marker must be registered too: its pending window overlaps
    # this chunk and would legitimately shield it
    markers = XMLiveChannel.from_dict(xm_live_channel).episode_markers
    marker = markers[0]
    worker = _retention_archiver(runtime, queues, tmp_path, xm_live_channel)

    session = init_db(str(tmp_path / "processed"), cleanup=False)
    for show_marker in markers:
        session.add(
            DBEpisode(
                guid=show_marker.guid,
                title=show_marker.episode.title,
                air_time=show_marker.time,
                channel="octane",
                file_path=_show_chunk_name(show_marker),
            )
        )
    session.commit()
    session.close()

    channel_folder = tmp_path / "archives" / "octane"
    channel_folder.mkdir(parents=True)
    aged = _aged_chunk(channel_folder, _show_chunk_name(marker))

    worker.loop()

    assert not aged.exists()


def test_archiver_prunes_unparseable_old_files_even_with_pending_shows(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    xm_live_channel: dict[str, Any],
) -> None:
    """Test ArchiveWorker pruning unparseable old files with shows pending."""
    # retention only shields files whose names carry a chunk window; a
    # stray file the parser cannot read is still pruned by age
    worker = _retention_archiver(runtime, queues, tmp_path, xm_live_channel)
    channel_folder = tmp_path / "archives" / "octane"
    channel_folder.mkdir(parents=True)
    aged = _aged_chunk(channel_folder, "aged.m4a")

    worker.loop()

    assert not aged.exists()


class FakeResponse:
    """Fake HTTP response returning a canned JSON payload."""

    def __init__(
        self, is_error: bool, payload: list[dict[str, Any]] | None = None
    ) -> None:
        self.is_error = is_error
        self._payload = payload

    def json(self) -> list[dict[str, Any]] | None:
        """Return the canned JSON payload."""
        return self._payload


def _build_status_worker(runtime: Runtime, queues: Callable[[], Queue]) -> StatusWorker:
    return runtime.build(
        StatusWorker,
        59999,
        "127.0.0.1",
        True,
        sxm_status_queue=queues(),
    )


def test_status_worker_survives_connection_errors(
    runtime: Runtime, queues: Callable[[], Queue], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test StatusWorker.check_sxm surviving connection errors."""

    # regression (issues.md #7): a connection-level failure used to escape
    # check_sxm into the run loop's swallow-and-exit, permanently killing
    # the worker and its 503 failover
    def refused(*_args: object, **_kwargs: object) -> None:
        msg = "Connection refused"
        raise httpx.ConnectError(msg)

    monkeypatch.setattr("sxm.player.workers.status.httpx.get", refused)

    worker = _build_status_worker(runtime, queues)

    worker.check_sxm()
    worker.check_sxm()

    assert worker._failures == 2
    assert worker._delay == 5.0


def test_status_worker_survives_missing_ca_file(
    runtime: Runtime, queues: Callable[[], Queue], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test StatusWorker.check_sxm surviving a missing CA file."""

    # regression (issues.md #1): a plain http:// GET still builds an SSL
    # context, whose certifi/SSL_CERT_FILE lookup raises FileNotFoundError
    # (not an httpx.HTTPError) when the CA file is missing; it used to
    # escape check_sxm and permanently kill the worker
    def missing_ca(*_args: object, **_kwargs: object) -> None:
        msg = "[Errno 2] No such file or directory"
        raise FileNotFoundError(msg)

    monkeypatch.setattr("sxm.player.workers.status.httpx.get", missing_ca)

    worker = _build_status_worker(runtime, queues)

    worker.check_sxm()

    assert worker._failures == 1
    assert worker._delay == 5.0


def test_status_worker_resets_sxm_after_repeated_connection_errors(
    runtime: Runtime, queues: Callable[[], Queue], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test StatusWorker resetting SXM after repeated connection errors."""

    # the RESET_SXM failover must also fire for connection-level failures,
    # not just for error responses
    def refused(*_args: object, **_kwargs: object) -> None:
        msg = "Connection refused"
        raise httpx.ConnectError(msg)

    monkeypatch.setattr("sxm.player.workers.status.httpx.get", refused)

    worker = _build_status_worker(runtime, queues)

    for _ in range(4):
        worker.check_sxm()

    event = runtime.event_queue.safe_get(timeout=5)
    assert event is not None
    assert event.msg_type == EventTypes.RESET_SXM
    assert event.msg == "bad status check"


def test_status_worker_recovery_resets_failure_counters(
    runtime: Runtime, queues: Callable[[], Queue], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test StatusWorker recovery resetting the failure counters."""
    # a connection error followed by a healthy response shrinks the failure
    # count back to zero, restores the long delay and publishes the channel
    # refresh
    responses = [httpx.ConnectError("Connection refused"), FakeResponse(False, [])]

    def flaky(*_args: object, **_kwargs: object) -> FakeResponse:
        result = responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr("sxm.player.workers.status.httpx.get", flaky)

    worker = _build_status_worker(runtime, queues)

    worker.check_sxm()
    worker.check_sxm()

    assert worker._failures == 0
    assert worker._delay == 30.0

    event = runtime.event_queue.safe_get(timeout=5)
    assert event is not None
    assert event.msg_type == EventTypes.UPDATE_CHANNELS
    assert event.msg == []


def _build_hls_worker(
    runtime: Runtime,
    queues: Callable[[], Queue],
    name: str = "hls",
    stream_folder: pathlib.Path | None = None,
    **kwargs: Any,
) -> HLSWorker:
    # an in-process HLS recorder; the ffmpeg launch is always patched out
    # so the loop can be driven by hand
    return runtime.build(
        HLSWorker,
        "127.0.0.1",
        9999,
        "octane",
        str(stream_folder) if stream_folder is not None else None,
        sxm_status=False,
        sxm_status_queue=queues(),
        name=name,
        **kwargs,
    )


def test_hls_worker_starts_stream_lazily(
    runtime: Runtime, queues: Callable[[], Queue], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test HLSWorker starting its stream lazily."""
    # the recorder spawns before the client finishes connecting and must
    # wait for the status event instead of launching av into a dead proxy;
    # once started, it announces (channel, playback url)
    worker = _build_hls_worker(runtime, queues)
    monkeypatch.setattr("sxm.player.workers.hls.AvRecorder", _FakeRecorder)

    worker.loop()
    assert worker._stream_started is False
    assert worker._recorder is None
    assert runtime.event_queue.safe_get() is None

    worker._state.sxm_running = True
    worker.loop()

    assert worker._stream_started is True
    event = runtime.event_queue.safe_get()
    assert event is not None
    assert event.msg_type == EventTypes.HLS_STREAM_STARTED
    assert event.msg == ("octane", "udp://127.0.0.1:10000")


def test_hls_worker_logs_errors_when_recorder_dies(
    runtime: Runtime, queues: Callable[[], Queue], caplog: pytest.LogCaptureFixture
) -> None:
    """Test HLSWorker logging errors when the recorder dies."""
    # the recorder's exit reason lives in its error lines, and the
    # death-detecting pass is the last one that can still drain them
    worker = _build_hls_worker(runtime, queues)
    worker._state.sxm_running = True
    worker.loop()  # first pass: lazily start the recorder
    recorder = worker._recorder
    assert recorder is not None
    recorder.is_alive = lambda: False  # type: ignore[method-assign]
    recorder.read_errors = lambda: ["fatal one\n", "fatal two\n"]  # type: ignore[method-assign]

    with caplog.at_level(logging.WARNING):
        worker.loop()  # detects the dead recorder and drains errors

    assert runtime.local_shutdown_event.is_set()
    assert "fatal one" in caplog.text
    assert "fatal two" in caplog.text


def test_hls_worker_cleanup_pushes_kill_only_for_shared_recorder(
    runtime: Runtime, queues: Callable[[], Queue]
) -> None:
    """Test HLSWorker.cleanup pushing a kill only for the shared recorder."""
    # the shared recorder's cleanup announces its own kill so the legacy
    # trio comes down on a clean exit; a scoped recorder stays silent:
    # the supervisor synthesizes the per-channel teardown when it reaps
    # the worker, so a push here would race the replacement worker
    shared = _build_hls_worker(runtime, queues, name="hls")
    shared.cleanup()

    event = runtime.event_queue.safe_get()
    assert event is not None
    assert event.msg_type == EventTypes.KILL_HLS_STREAM
    assert event.msg is None

    scoped = _build_hls_worker(runtime, queues, name="hls_octane")
    scoped.cleanup()

    assert runtime.event_queue.safe_get() is None


def test_scoped_archiver_ignores_other_channels_files(
    runtime: Runtime, queues: Callable[[], Queue], tmp_path: pathlib.Path
) -> None:
    """Test a scoped ArchiveWorker ignoring other channels' files."""
    # a scoped archiver owns exactly one stream file: other channels'
    # files — and even strays the shared archiver would cull — survive
    stream_folder = tmp_path / "streams"
    archive_folder = tmp_path / "archives"
    stream_folder.mkdir()
    (stream_folder / "octane.aac").write_bytes(b"junk")
    (stream_folder / "nitro.aac").write_bytes(b"junk")
    (stream_folder / "someoneelse.aac").write_bytes(b"stray")

    worker = runtime.build(
        ArchiveWorker,
        str(stream_folder),
        str(archive_folder),
        # the shared state points at another channel: the scope wins
        stream_data=("nitro", None),
        channels=[],
        channel_id="octane",
        hls_stream_queue=queues(),
    )

    worker.loop()

    for survivor in ("octane.aac", "nitro.aac", "someoneelse.aac"):
        assert (stream_folder / survivor).exists()


def test_scoped_archiver_kill_targets_own_channel(
    runtime: Runtime, queues: Callable[[], Queue], tmp_path: pathlib.Path
) -> None:
    """Test a scoped ArchiveWorker kill targeting its own channel."""
    # a stalled stream file resets only the scoped archiver's own channel,
    # not every pipeline the runner happens to be running — and only after
    # repeated stalled passes, not on a single paused one
    stream_folder = tmp_path / "streams"
    stream_folder.mkdir()
    (stream_folder / "octane.aac").write_bytes(b"junk")

    worker = runtime.build(
        ArchiveWorker,
        str(stream_folder),
        str(tmp_path / "archives"),
        stream_data=("octane", None),
        channels=[],
        channel_id="octane",
        hls_stream_queue=queues(),
    )

    # the first pass records the buffer size; the stall only counts from there
    worker.loop()
    for _ in range(STALLED_PASSES_BEFORE_RESET - 1):
        worker.loop()
        assert runtime.event_queue.safe_get() is None

    worker.loop()

    event = runtime.event_queue.safe_get()
    assert event is not None
    assert event.msg_type == EventTypes.KILL_HLS_STREAM
    assert event.msg == "octane"


def test_hls_worker_stream_file_options_follow_the_format(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test HLSWorker stream file options following the format."""
    # the rolling buffer stays raw ADTS (a growing m4a is unreadable), so the
    # m4a and aac formats bit-exact copy; only --format mp3 transcodes
    stream_folder = tmp_path / "streams"
    stream_folder.mkdir()
    # a leftover file from a previous run is cleared so the new recording
    # starts from a clean buffer
    stale = stream_folder / "octane.aac"
    stale.write_bytes(b"stale")

    default = _build_hls_worker(
        runtime, queues, name="hls_default", stream_folder=stream_folder
    )

    assert not stale.exists()
    assert default.stream_file == str(stream_folder / "octane.aac")

    aac = _build_hls_worker(
        runtime,
        queues,
        name="hls_aac",
        stream_folder=stream_folder,
        audio_format=AudioFormat.AAC,
    )

    assert aac.stream_file == str(stream_folder / "octane.aac")

    mp3 = _build_hls_worker(
        runtime,
        queues,
        name="hls_mp3",
        stream_folder=stream_folder,
        audio_format=AudioFormat.MP3,
    )

    assert mp3.stream_file == str(stream_folder / "octane.mp3")

    # the recorder muxes the buffer as a second copy output for the raw
    # formats, and as an MP3 transcode for --format mp3
    recorders: list[Any] = []
    monkeypatch.setattr(
        "sxm.player.workers.hls.AvRecorder",
        lambda *args, **kwargs: recorders.append((args, kwargs)) or _FakeRecorder(),
    )
    monkeypatch.setattr(worker_base, "time", FakeClock())
    default._state.sxm_running = True
    default.loop()
    assert recorders[0][0][1] == [
        default.playback_url,
        str(stream_folder / "octane.aac"),
    ]
    assert recorders[0][1]["mp3_output"] is None
    recorders.clear()
    mp3._state.sxm_running = True
    mp3.loop()
    assert recorders[0][1]["mp3_output"] == str(stream_folder / "octane.mp3")


def test_hls_worker_auto_playback_port_picks_a_free_udp_port(
    runtime: Runtime, queues: Callable[[], Queue], socket_enabled: None
) -> None:
    """Test HLSWorker auto playback port picking a free UDP port."""
    # --port 0 coexistence: playback_port=0 (auto mode) picks a concrete
    # free UDP port at spawn time instead of deriving proxy port + 1, so
    # a second instance's recorders do not collide with the first's
    worker = _build_hls_worker(runtime, queues, name="hls_auto", playback_port=0)

    port = int(worker.playback_url.rsplit(":", 1)[1])
    assert worker.playback_url.startswith("udp://127.0.0.1:")
    assert 0 < port < 65536
    # not the historic default derivation (proxy port + 1)
    assert port != 10000


def test_hls_worker_unix_socket_is_keyed_to_the_instance(
    runtime: Runtime, queues: Callable[[], Queue], tmp_path: pathlib.Path
) -> None:
    """Test HLSWorker unix socket being keyed to the instance."""
    # coexisting instances recording the same channel over unix sockets
    # must not fight over one socket file: the proxy port keys it. With an
    # output folder the socket lands in its sockets subfolder; without one
    # every socket shares one temp dir
    worker_one = _build_hls_worker(
        runtime, queues, name="hls_unix_one", stream_protocol="unix"
    )
    worker_two = runtime.build(
        HLSWorker,
        "127.0.0.1",
        9998,
        "octane",
        None,
        stream_protocol="unix",
        sxm_status=False,
        sxm_status_queue=queues(),
        name="hls_unix_two",
    )
    worker_three = _build_hls_worker(
        runtime,
        queues,
        name="hls_unix_three",
        stream_protocol="unix",
        socket_folder=str(tmp_path / "sockets"),
    )

    shared_dir = str(Path(tempfile.gettempdir()) / SOCKET_TEMP_DIR)
    assert worker_one.playback_url == f"unix:/{shared_dir}/octane.9999.sock"
    assert worker_two.playback_url == f"unix:/{shared_dir}/octane.9998.sock"
    assert worker_one.playback_url != worker_two.playback_url
    assert worker_three.playback_url == f"unix:/{tmp_path}/sockets/octane.9999.sock"
    assert (tmp_path / "sockets").is_dir()


class _FakeLocalTime(datetime):
    # pins the worker's local-clock reads so the scheduled reset fires on
    # demand regardless of when the test runs
    now_value = datetime(2026, 12, 17, 4, 0)

    # returns the pinned plain `datetime` where `datetime.now` promises `Self`
    @override
    @classmethod
    def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[ty:incompatible-method-override]
        value = cls.now_value
        return value if tz is None else value.astimezone(tz)


def _drive_reset_worker(
    runtime: Runtime,
    queues: Callable[[], Queue],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    *,
    name: str = "hls_octane",
    now: datetime | None = None,
) -> tuple[HLSWorker, pathlib.Path, list[str]]:
    # a started scoped recorder with an existing stream buffer; ffmpeg's
    # lifecycle is recorded instead of run so the reset can be observed
    stream_folder = tmp_path / "streams"
    stream_folder.mkdir(exist_ok=True)
    worker = _build_hls_worker(
        runtime,
        queues,
        name=name,
        stream_folder=stream_folder,
        stream_reset_at=(3, 0),
    )
    assert worker.stream_file is not None
    stream_file = pathlib.Path(worker.stream_file)
    stream_file.write_bytes(b"junk")

    lifecycle = []
    monkeypatch.setattr(worker, "_start_recorder", lambda: lifecycle.append("start"))
    monkeypatch.setattr(worker, "_stop_recorder", lambda: lifecycle.append("stop"))
    worker._recorder = cast("Any", _FakeRecorder())
    monkeypatch.setattr("sxm.player.workers.hls.datetime", _FakeLocalTime)
    monkeypatch.setattr(
        _FakeLocalTime, "now_value", now or datetime(2026, 12, 17, 4, 0)
    )

    worker._state.sxm_running = True
    # the first pass lazily starts the recorder and announces the stream
    worker.loop()
    event = runtime.event_queue.safe_get(timeout=5)
    assert event is not None
    assert event.msg_type == EventTypes.HLS_STREAM_STARTED
    lifecycle.clear()
    return worker, stream_file, lifecycle


def test_hls_worker_scheduled_reset_restarts_overlong_buffer(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test HLSWorker scheduled reset restarting an overlong buffer."""
    # a buffer older than 12 hours at the scheduled local time is stopped,
    # deleted and restarted, and the fresh start re-announces the stream so
    # the archive anchors re-base against the new file
    probes = []

    def fake_probe(path: str) -> float:
        probes.append(path)
        return 13 * 60 * 60.0

    monkeypatch.setattr("sxm.player.workers.hls.probe_duration", fake_probe)
    worker, stream_file, lifecycle = _drive_reset_worker(
        runtime, queues, monkeypatch, tmp_path
    )

    worker.loop()

    assert lifecycle == ["stop", "start"]
    assert probes == [str(stream_file)]
    assert not stream_file.exists()
    event = runtime.event_queue.safe_get(timeout=5)
    assert event is not None
    assert event.msg_type == EventTypes.HLS_STREAM_STARTED
    assert event.msg == ("octane", worker.playback_url)

    # the day is marked checked before probing, so a later pass is a no-op
    worker.loop()
    assert lifecycle == ["stop", "start"]
    assert len(probes) == 1


def test_hls_worker_scheduled_reset_keeps_short_buffer(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test HLSWorker scheduled reset keeping a short buffer."""
    monkeypatch.setattr(
        "sxm.player.workers.hls.probe_duration", lambda _path: 1 * 60 * 60.0
    )
    worker, stream_file, lifecycle = _drive_reset_worker(
        runtime, queues, monkeypatch, tmp_path
    )

    worker.loop()

    assert lifecycle == []
    assert stream_file.exists()
    assert runtime.event_queue.safe_get() is None


def test_hls_worker_scheduled_reset_waits_for_scheduled_time(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test HLSWorker scheduled reset waiting for the scheduled time."""
    probes = []

    def fake_probe(path: str) -> float:
        probes.append(path)
        return 13 * 60 * 60.0

    monkeypatch.setattr("sxm.player.workers.hls.probe_duration", fake_probe)
    worker, _stream_file, lifecycle = _drive_reset_worker(
        runtime,
        queues,
        monkeypatch,
        tmp_path,
        now=datetime(2026, 12, 17, 2, 0),
    )

    worker.loop()
    assert probes == []
    assert lifecycle == []

    monkeypatch.setattr(_FakeLocalTime, "now_value", datetime(2026, 12, 17, 3, 30))
    worker.loop()

    assert len(probes) == 1
    assert lifecycle == ["stop", "start"]


def test_hls_worker_scheduled_reset_skips_shared_recorder(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test HLSWorker scheduled reset skipping the shared recorder."""

    # the shared recorder backs a live player; a scheduled restart would
    # kill playback, so it is never probed or restarted
    def boom(_path: str) -> None:
        msg = "the shared recorder must not be probed"
        raise AssertionError(msg)

    monkeypatch.setattr("sxm.player.workers.hls.probe_duration", boom)
    worker, stream_file, lifecycle = _drive_reset_worker(
        runtime, queues, monkeypatch, tmp_path, name="hls"
    )

    worker.loop()

    assert lifecycle == []
    assert stream_file.exists()


def test_hls_worker_scheduled_reset_skips_empty_buffer(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test HLSWorker scheduled reset skipping an empty buffer."""
    # a recorder that just started writes no media for a beat: probing its
    # empty buffer would only log an unreadable-duration warning, so the
    # reset pass waits for actual content — and does not spend the day's
    # probe doing it, so the reset still fires once content arrives
    probes = []

    def fake_probe(path: str) -> float:
        probes.append(path)
        return 13 * 60 * 60.0

    monkeypatch.setattr("sxm.player.workers.hls.probe_duration", fake_probe)
    worker, stream_file, lifecycle = _drive_reset_worker(
        runtime, queues, monkeypatch, tmp_path
    )
    stream_file.write_bytes(b"")

    worker.loop()

    assert probes == []
    assert lifecycle == []

    stream_file.write_bytes(b"data")
    worker.loop()

    assert probes == [str(stream_file)]
    assert lifecycle == ["stop", "start"]


def _run_archiver_once(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    audio_format: AudioFormat,
) -> list[str]:
    # drives one shared-archiver pass over a stream file old enough to
    # hold a full chunk, with the ffmpeg splice replaced by a byte writer
    # that records the chunk filename it was handed
    outputs = []

    def fake_splice(_input_file: str, output_file: str, _start: int, _end: int) -> str:
        pathlib.Path(output_file).write_bytes(b"x")
        outputs.append(output_file)
        return output_file

    monkeypatch.setattr("sxm.player.workers.archiver.splice_file", fake_splice)
    monkeypatch.setattr("sxm.player.workers.archiver.probe_duration", lambda _: None)

    stream_file = tmp_path / f"octane.{audio_format.stream_ext}"
    stream_file.write_bytes(b"x" * 4096)
    mtime = time.time() - 20 * 60
    os.utime(stream_file, (mtime, mtime))

    worker = runtime.build(
        ArchiveWorker,
        str(tmp_path),
        str(tmp_path / "archives"),
        stream_data=("octane", None),
        channels=[],
        audio_format=audio_format,
        hls_stream_queue=queues(),
    )
    # no anchor means no chunk grid: name chunks from the mtime the
    # recorder's clock implies, so the pass actually splices
    worker._state.set_stream_anchor(("octane", mtime, time.monotonic() - 20 * 60))
    worker.loop()
    return outputs


def _chunk_name(base: datetime, index: int, ext: str = "m4a") -> str:
    # chunk i starts one ARCHIVE_BUFFER (5s) into the stream and spans
    # ARCHIVE_CHUNK (10 min) of radio time
    start = base + timedelta(seconds=5 + 600 * index)
    end = base + timedelta(seconds=5 + 600 * (index + 1))
    return f"octane.{create_fs_datetime(start)}.{create_fs_datetime(end)}.{ext}"


def _run_archiver_capture(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    mtime_age: int = 35 * 60,
    anchor: tuple[float, float] | None = None,
    precreate: tuple[int, ...] = (),
) -> tuple[list[tuple[str, int, int]], float]:
    # drives one archiver pass, recording the (filename, start, end) of
    # every splice it requests; optional anchor and pre-created chunks
    # exercise the restarted-recorder and already-archived paths
    calls = []

    def fake_splice(_input_file: str, output_file: str, start: int, end: int) -> str:
        pathlib.Path(output_file).write_bytes(b"x")
        calls.append((output_file, start, end))
        return output_file

    monkeypatch.setattr("sxm.player.workers.archiver.splice_file", fake_splice)
    monkeypatch.setattr("sxm.player.workers.archiver.probe_duration", lambda _: None)

    stream_file = tmp_path / "octane.aac"
    stream_file.write_bytes(b"x" * 4096)
    mtime = time.time() - mtime_age
    os.utime(stream_file, (mtime, mtime))

    worker = runtime.build(
        ArchiveWorker,
        str(tmp_path),
        str(tmp_path / "archives"),
        stream_data=("octane", None),
        channels=[],
        hls_stream_queue=queues(),
    )
    if anchor is None:
        # no anchor means no chunk grid: default to one consistent with
        # the stream file's mtime, so the pass actually splices
        anchor = (mtime, time.monotonic() - mtime_age)
    worker._state.set_stream_anchor(("octane", *anchor))

    if precreate:
        archive_dir = tmp_path / "archives" / "octane"
        archive_dir.mkdir(parents=True, exist_ok=True)
        base = datetime.fromtimestamp(mtime, tz=UTC)
        for index in precreate:
            (archive_dir / _chunk_name(base, index)).write_bytes(b"old")

    worker.loop()
    return calls, mtime


def test_archiver_splices_m4a_chunks_by_default(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test ArchiveWorker splicing m4a chunks by default."""
    # the default chunk keeps the source AAC in an m4a container
    outputs = _run_archiver_once(
        runtime, queues, tmp_path, monkeypatch, audio_format=AudioFormat.M4A
    )

    assert len(outputs) == 1
    assert outputs[0].endswith(".m4a")


def test_archiver_splices_mp3_chunks_when_requested(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test ArchiveWorker splicing mp3 chunks when requested."""
    # --format mp3 swaps both the watched stream file and the chunk it
    # splices into the lossy MP3 pipeline
    outputs = _run_archiver_once(
        runtime, queues, tmp_path, monkeypatch, audio_format=AudioFormat.MP3
    )

    assert len(outputs) == 1
    assert outputs[0].endswith(".mp3")


def test_archiver_splices_aac_chunks_when_requested(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test ArchiveWorker splicing aac chunks when requested."""
    # --format aac keeps the raw ADTS stream all the way through the chunks
    outputs = _run_archiver_once(
        runtime, queues, tmp_path, monkeypatch, audio_format=AudioFormat.AAC
    )

    assert len(outputs) == 1
    assert outputs[0].endswith(".aac")


def test_archiver_catches_up_one_chunk_per_window(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test ArchiveWorker catching up one chunk per window."""
    # a stream file that has been recording for 35 minutes yields three
    # consecutive 10-minute chunks, each named for its own radio window
    # rather than one file spanning the whole run
    calls, mtime = _run_archiver_capture(
        runtime, queues, tmp_path, monkeypatch, mtime_age=35 * 60
    )

    assert len(calls) == 3
    base = datetime.fromtimestamp(mtime, tz=UTC)
    assert [pathlib.Path(path).name for path, _, _ in calls] == [
        _chunk_name(base, index) for index in range(3)
    ]
    assert [(start, end) for _, start, end in calls] == [
        (5, 605),
        (605, 1205),
        (1205, 1805),
    ]
    archive_dir = tmp_path / "archives" / "octane"
    assert all(pathlib.Path(path).parent == archive_dir for path, _, _ in calls)


def test_archiver_skips_existing_chunks(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test ArchiveWorker skipping existing chunks."""
    # re-running a pass over the same stream file only splices the chunks
    # that are not already archived
    calls, _ = _run_archiver_capture(
        runtime, queues, tmp_path, monkeypatch, precreate=(0,)
    )

    assert [(start, end) for _, start, end in calls] == [(605, 1205), (1205, 1805)]


def test_archiver_anchor_names_chunks_from_radio_time(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test ArchiveWorker naming chunks from the anchored radio time."""
    # a recorder that restarted 1250s ago has two chunks in its fresh
    # stream file; their names follow the radio clock from position 0 of
    # that recording, not the channel's first live update or the file mtime
    phi = datetime(2026, 12, 17, 16, 0, tzinfo=UTC).timestamp()
    spawn = time.monotonic() - 1250
    calls, _ = _run_archiver_capture(
        runtime, queues, tmp_path, monkeypatch, anchor=(phi, spawn)
    )

    assert len(calls) == 2
    base = datetime.fromtimestamp(phi, tz=UTC)
    assert [pathlib.Path(path).name for path, _, _ in calls] == [
        _chunk_name(base, 0),
        _chunk_name(base, 1),
    ]
    assert [(start, end) for _, start, end in calls] == [(5, 605), (605, 1205)]


def test_base_worker_push_event_logs_on_failure(
    runtime: Runtime, caplog: pytest.LogCaptureFixture
) -> None:
    """Test BaseWorker.push_event logging when safe_put fails."""
    worker = runtime.build(BaseWorker)
    worker.event_queue.safe_put = lambda event: False  # type: ignore[ty:invalid-assignment]  # stubbing a bound method

    with caplog.at_level(logging.ERROR):
        worker.push_event(EventMessage("test-src", EventTypes.SXM_STATUS, "hello"))

    assert "Could not pass event" in caplog.text


def test_looped_worker_loop_is_abstract(runtime: Runtime, clock: FakeClock) -> None:
    """Test LoopedWorker.loop being abstract."""
    worker = runtime.build(LoopedWorker)

    with pytest.raises(NotImplementedError):
        worker.loop()


def test_evented_worker_handle_event_is_abstract(
    runtime: Runtime, clock: FakeClock
) -> None:
    """Test EventedWorker._handle_event being abstract."""
    worker = runtime.build(EventedWorker)

    with pytest.raises(NotImplementedError):
        worker._handle_event(_event("trigger"))


def test_evented_worker_repeats_loop_while_deadline_pending(
    runtime: Runtime,
    clock: FakeClock,
    queues: Callable[[], Queue],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test EventedWorker looping again while the deadline is pending."""
    # the `191→177` partial: a loop() that does not shut the worker down
    # must be followed by another queue-drain pass, not a second loop()
    inbox = queues()

    class PendingDeadlineWorker(EventedWorker):
        _delay = 600

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.loops = 0
            super().__init__(*args, **kwargs)
            self._event_queues = [inbox]

        @override
        def _handle_event(self, event: EventMessage) -> None:
            self.local_shutdown_event.set()

        @override
        def loop(self) -> None:
            self.loops += 1

    # deliver the shutdown event only on the second drain pass, so the
    # first loop's deadline is still pending when the worker exits
    real_safe_get = inbox.safe_get
    calls = []

    def delayed_safe_get() -> EventMessage | None:
        calls.append(1)
        return real_safe_get() if len(calls) > 1 else None

    inbox.safe_put(_event("shutdown"))
    monkeypatch.setattr(inbox, "safe_get", delayed_safe_get)

    worker = runtime.build(PendingDeadlineWorker)
    worker.start()

    assert worker.loops == 1


def test_evented_worker_runs_loop_when_deadline_expires(
    runtime: Runtime,
    clock: FakeClock,
    queues: Callable[[], Queue],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test EventedWorker running loop again when the deadline expires."""
    # the `191→177` partial, other arm: once the deadline passes, the
    # next pass runs loop() again instead of only draining the queues
    inbox = queues()

    class ExpiredDeadlineWorker(EventedWorker):
        _delay = 0

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.loops = 0
            super().__init__(*args, **kwargs)
            self._event_queues = [inbox]

        @override
        def _handle_event(self, event: EventMessage) -> None:
            pass

        @override
        def loop(self) -> None:
            self.loops += 1
            if self.loops >= 2:
                self.local_shutdown_event.set()

    worker = runtime.build(ExpiredDeadlineWorker)
    worker.start()

    assert worker.loops == 2


def test_evented_worker_skips_empty_queues(
    runtime: Runtime, clock: FakeClock, queues: Callable[[], Queue]
) -> None:
    """Test EventedWorker skipping empty queues without handling events."""
    # the `184→181` partial: a queue with nothing queued falls straight
    # through to the next queue, without touching _handle_event
    inbox = queues()
    empty = queues()

    class QuietWorker(EventedWorker):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.handled = []
            super().__init__(*args, **kwargs)
            self._event_queues = [empty, inbox]

        @override
        def _handle_event(self, event: EventMessage) -> None:
            self.handled.append(event.msg)
            self.local_shutdown_event.set()

        @override
        def loop(self) -> None:
            pass

    inbox.safe_put(_event("delivered"))

    worker = runtime.build(QuietWorker)
    worker.start()

    assert worker.handled == ["delivered"]


def test_evented_worker_interrupt_during_cleanup(
    runtime: Runtime, queues: Callable[[], Queue]
) -> None:
    """Test EventedWorker handling an interrupt during cleanup."""

    # the `204-207` lines: a second interrupt raised from cleanup() must
    # be logged, not escape run()
    class CleanupInterruptedWorker(EventedWorker):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._event_queues = []

        @override
        def loop(self) -> None:
            raise KeyboardInterrupt

        @override
        def cleanup(self) -> None:
            raise KeyboardInterrupt

    worker = runtime.build(CleanupInterruptedWorker)

    worker.start()

    assert worker._event_queues == []


def test_evented_worker_release_event_queue_ignores_closed_queue(
    runtime: Runtime, queues: Callable[[], Queue]
) -> None:
    """Test EventedWorker._release_event_queue ignoring a closed queue."""
    # the `224-226` lines: a second close on an already-closed queue
    # raises ValueError, which the release swallows
    worker = runtime.build(EventedWorker)
    real_close = worker.event_queue.close
    worker.event_queue.close = Mock(side_effect=ValueError)

    worker._release_event_queue()

    # the runtime fixture teardown closes the queue for real
    worker.event_queue.close = real_close


def test_hls_looped_worker_stream_anchor_event(
    runtime: Runtime,
    clock: FakeClock,
    queues: Callable[[], Queue],
) -> None:
    """Test HLSLoopedWorker applying an UPDATE_STREAM_ANCHOR event."""
    stream_queue = queues()

    class StreamWorker(HLSLoopedWorker):
        @override
        def _handle_event(self, event: EventMessage) -> None:
            super()._handle_event(event)
            # the anchor event is seeded last, so shutting down on it
            # proves it was dispatched first
            if event.msg_type == EventTypes.UPDATE_STREAM_ANCHOR:
                self.local_shutdown_event.set()

        @override
        def loop(self) -> None:
            pass

    stream_queue.safe_put(
        EventMessage(
            "test-src",
            EventTypes.UPDATE_STREAM_ANCHOR,
            ("octane", 123.5, 456.0),
        )
    )

    worker = runtime.build(StreamWorker, hls_stream_queue=stream_queue)
    worker.start()

    assert worker._state.get_stream_anchor("octane") == (123.5, 456.0)


def test_hls_worker_unknown_protocol_defaults_to_udp(
    runtime: Runtime,
    queues: Callable[[], Queue],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test HLSWorker defaulting an unknown stream protocol to UDP."""
    # an unrecognized protocol warns and falls back to udp on the explicit
    # playback port, rather than deriving the historic port + 1
    with caplog.at_level(logging.WARNING):
        worker = _build_hls_worker(
            runtime,
            queues,
            name="hls_bogus",
            stream_protocol="bogus",
            playback_port=10001,
        )

    assert worker.playback_url == "udp://127.0.0.1:10001"
    assert "Unknown stream protocol: bogus, defaulting to udp" in caplog.text


def test_hls_worker_unix_socket_clears_stale_socket_file(
    runtime: Runtime, queues: Callable[[], Queue], tmp_path: pathlib.Path
) -> None:
    """Test HLSWorker clearing a stale unix socket file on startup."""
    # a leftover socket from a previous run must go so the new recorder
    # can bind the keyed socket file
    socket_folder = tmp_path / "sockets"
    socket_folder.mkdir()
    stale = socket_folder / "octane.9999.sock"
    stale.write_bytes(b"stale")

    worker = _build_hls_worker(
        runtime,
        queues,
        name="hls_unix_stale",
        stream_protocol="unix",
        socket_folder=str(socket_folder),
    )

    assert worker.playback_url == f"unix:/{socket_folder}/octane.9999.sock"
    assert not stale.exists()


def test_hls_worker_stops_when_sxm_dies_after_start(
    runtime: Runtime,
    queues: Callable[[], Queue],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test HLSWorker stopping when SXM dies after the stream started."""
    worker = _build_hls_worker(runtime, queues)
    monkeypatch.setattr("sxm.player.workers.hls.AvRecorder", _FakeRecorder)
    worker._state.sxm_running = True
    worker.loop()

    worker._state.sxm_running = False
    with caplog.at_level(logging.INFO):
        worker.loop()

    assert runtime.local_shutdown_event.is_set()
    assert "SXM Client is dead, stopping hls" in caplog.text


def test_hls_worker_recorder_dies_with_no_errors(
    runtime: Runtime, queues: Callable[[], Queue], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test HLSWorker stopping on a dead recorder with no error lines."""
    worker = _build_hls_worker(runtime, queues)
    monkeypatch.setattr("sxm.player.workers.hls.AvRecorder", _FakeRecorder)
    worker._state.sxm_running = True
    worker.loop()
    recorder = worker._recorder
    assert recorder is not None
    recorder.is_alive = lambda: False  # type: ignore[method-assign]
    recorder.read_errors = list  # type: ignore[method-assign]

    worker.loop()

    assert runtime.local_shutdown_event.is_set()


def test_hls_worker_recorder_none_stops_the_worker(
    runtime: Runtime, queues: Callable[[], Queue], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test HLSWorker stopping when the recorder reference is gone."""
    worker = _build_hls_worker(runtime, queues)
    monkeypatch.setattr("sxm.player.workers.hls.AvRecorder", _FakeRecorder)
    worker._state.sxm_running = True
    worker.loop()
    worker._recorder = None

    worker.loop()

    assert runtime.local_shutdown_event.is_set()


def test_hls_worker_missing_stream_file_after_grace_stops(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test HLSWorker stopping when the stream file is missing after grace."""
    stream_folder = tmp_path / "streams"
    stream_folder.mkdir()
    worker = _build_hls_worker(
        runtime, queues, name="hls_missing", stream_folder=stream_folder
    )
    monkeypatch.setattr("sxm.player.workers.hls.AvRecorder", _FakeRecorder)
    worker._state.sxm_running = True
    worker.loop()
    assert worker.stream_file is not None
    # past the grace window the recorder must have created its buffer
    worker._start = time.monotonic() - STREAM_FILE_GRACE - 1

    with caplog.at_level(logging.INFO):
        worker.loop()

    assert runtime.local_shutdown_event.is_set()
    assert "stream file missing, stopping hls_missing" in caplog.text


def test_hls_worker_present_stream_file_after_grace_keeps_running(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test HLSWorker keeping a present stream file running after grace."""
    stream_folder = tmp_path / "streams"
    stream_folder.mkdir()
    worker = _build_hls_worker(
        runtime, queues, name="hls_present", stream_folder=stream_folder
    )
    monkeypatch.setattr("sxm.player.workers.hls.AvRecorder", _FakeRecorder)
    worker._state.sxm_running = True
    worker.loop()
    runtime.event_queue.safe_get()
    assert worker.stream_file is not None
    pathlib.Path(worker.stream_file).write_bytes(b"junk")
    worker._start = time.monotonic() - STREAM_FILE_GRACE - 1

    worker.loop()

    assert not runtime.local_shutdown_event.is_set()
    assert runtime.event_queue.safe_get() is None


def test_hls_worker_forwards_stderr_lines_from_live_recorder(
    runtime: Runtime,
    queues: Callable[[], Queue],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test HLSWorker forwarding stderr lines from a live recorder."""
    worker = _build_hls_worker(runtime, queues)
    monkeypatch.setattr("sxm.player.workers.hls.AvRecorder", _FakeRecorder)
    worker._state.sxm_running = True
    worker.loop()
    recorder = worker._recorder
    assert recorder is not None
    recorder.read_errors = lambda: ["warn one\n", "warn two\n"]  # type: ignore[method-assign]
    runtime.event_queue.safe_get()

    with caplog.at_level(logging.DEBUG):
        worker.loop()

    assert not runtime.local_shutdown_event.is_set()
    assert "adding 2 of stderr to shared memory" in caplog.text
    event = runtime.event_queue.safe_get()
    assert event is not None
    assert event.msg_type == EventTypes.HLS_STDERROR_LINES
    assert event.msg == ["warn one\n", "warn two\n"]


def test_hls_worker_cleanup_stops_live_recorder(
    runtime: Runtime, queues: Callable[[], Queue], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test HLSWorker.cleanup stopping a live recorder."""
    worker = _build_hls_worker(runtime, queues)
    monkeypatch.setattr("sxm.player.workers.hls.AvRecorder", _FakeRecorder)
    worker._state.sxm_running = True
    worker.loop()
    recorder = worker._recorder
    assert recorder is not None
    stopped: list[bool] = []
    recorder.stop = lambda: stopped.append(True)  # type: ignore[method-assign]

    worker.cleanup()

    assert stopped == [True]
    assert worker._recorder is None


def test_hls_worker_scheduled_reset_tolerates_file_vanishing_before_unlink(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test HLSWorker scheduled reset tolerating a file vanishing pre-unlink."""

    # the buffer passes the existence check, then vanishes before the
    # reset's unlink: the reset must still restart and re-announce
    def fake_probe(path: str) -> float:
        pathlib.Path(path).unlink()
        return 13 * 60 * 60.0

    monkeypatch.setattr("sxm.player.workers.hls.probe_duration", fake_probe)
    worker, stream_file, lifecycle = _drive_reset_worker(
        runtime, queues, monkeypatch, tmp_path
    )

    worker.loop()

    assert lifecycle == ["stop", "start"]
    assert not stream_file.exists()
    event = runtime.event_queue.safe_get(timeout=5)
    assert event is not None
    assert event.msg_type == EventTypes.HLS_STREAM_STARTED
    assert event.msg == ("octane", worker.playback_url)


def test_hls_worker_scheduled_reset_skips_recorder_without_stream_file(
    runtime: Runtime, queues: Callable[[], Queue], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test HLSWorker scheduled reset skipping a recorder without a file."""

    # no stream folder means no rolling buffer to reset, so the probe
    # must never run even with a scheduled reset configured
    def boom(_path: str) -> None:
        msg = "a fileless recorder must not be probed"
        raise AssertionError(msg)

    monkeypatch.setattr("sxm.player.workers.hls.probe_duration", boom)
    monkeypatch.setattr("sxm.player.workers.hls.AvRecorder", _FakeRecorder)
    worker = _build_hls_worker(
        runtime, queues, name="hls_fileless", stream_reset_at=(3, 0)
    )
    worker._state.sxm_running = True
    worker.loop()
    runtime.event_queue.safe_get()

    worker.loop()

    assert not runtime.local_shutdown_event.is_set()
    assert runtime.event_queue.safe_get() is None


def test_hls_worker_scheduled_reset_skips_missing_buffer(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test HLSWorker scheduled reset skipping a missing buffer file."""
    probes: list[str] = []

    def fake_probe(path: str) -> float:
        probes.append(path)
        return 13 * 60 * 60.0

    monkeypatch.setattr("sxm.player.workers.hls.probe_duration", fake_probe)
    worker, stream_file, lifecycle = _drive_reset_worker(
        runtime, queues, monkeypatch, tmp_path
    )
    stream_file.unlink()

    worker.loop()

    assert probes == []
    assert lifecycle == []
    assert runtime.event_queue.safe_get() is None


def test_hls_worker_scheduled_reset_keeps_unreadable_duration(
    runtime: Runtime,
    queues: Callable[[], Queue],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test HLSWorker scheduled reset keeping an unreadable duration."""
    monkeypatch.setattr("sxm.player.workers.hls.probe_duration", lambda _path: None)
    worker, stream_file, lifecycle = _drive_reset_worker(
        runtime, queues, monkeypatch, tmp_path
    )

    worker.loop()

    assert lifecycle == []
    assert stream_file.exists()
    assert runtime.event_queue.safe_get() is None
