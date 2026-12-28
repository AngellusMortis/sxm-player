"""Tests for the runner supervision."""

from __future__ import annotations

import logging
import signal
import time
from typing import TYPE_CHECKING

import pytest
from typing_extensions import override  # noqa: UP035  # typing.override is 3.12+, floor is 3.11

from sxm.player.event_queue import JOIN_THREAD_TIMEOUT, EventMessage, EventTypes
from sxm.player.runner import RESTART_COOLDOWN, Runner
from sxm.player.workers import (
    HLSLoopedWorker,
    InterruptableWorker,
    SXMLoopedWorker,
)

if TYPE_CHECKING:
    from multiprocessing import Process
    from pathlib import Path


class SleepyWorker(InterruptableWorker):
    # stands in for the real workers: runs until told to shut down, and
    # pushes one event onto the shared queue before idling
    """Worker that sleeps on stop, exercising the kill path."""

    NAME = "sleepy_worker"

    @override
    def run(self) -> None:
        self.push_event(EventMessage(self.name, EventTypes.SXM_STATUS, "startup"))

        while not (self.shutdown_event.is_set() or self.local_shutdown_event.is_set()):
            time.sleep(0.01)


class StubbornWorker(InterruptableWorker):
    # never watches its shutdown event, so it only dies once the signal
    # handler's repeated-SIGTERM interrupt fires
    """Worker that ignores the first stop signal."""

    NAME = "stubborn_worker"

    @override
    def run(self) -> None:
        while True:
            time.sleep(0.01)


class UnkillableWorker(InterruptableWorker):
    # ignores SIGTERM entirely: only the SIGKILL escalation reaches it,
    # standing in for a worker wedged inside a blocking cleanup
    """Worker that never dies, exercising the force path."""

    NAME = "unkillable_worker"

    @override
    def init_signals(self) -> None:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)

    @override
    def run(self) -> None:
        while True:
            time.sleep(0.01)


class CrashingWorker(InterruptableWorker):
    # dies right after signalling startup, like a worker whose setup fails
    """Worker that crashes during startup."""

    NAME = "crashing_worker"

    @override
    def run(self) -> None:
        msg = "worker exploded"
        raise ValueError(msg)


class DyingStartupWorker(InterruptableWorker):
    # overrides start() so the startup event never fires, like a worker
    # that dies while authenticating
    """Worker that dies right after starting."""

    NAME = "dying_startup_worker"

    @override
    def start(self) -> None:
        self.init_signals()
        msg = "setup exploded"
        raise ValueError(msg)


class WedgedStartupWorker(InterruptableWorker):
    # overrides start() so the startup event never fires, like a worker
    # hung inside its own setup; the short timeout bounds the test
    """Worker that wedges during startup."""

    NAME = "wedged_startup_worker"
    STARTUP_TIMEOUT = 0.5

    @override
    def start(self) -> None:
        self.init_signals()
        while True:
            time.sleep(0.01)


class QuietStatusWorker(SXMLoopedWorker):
    # drains its status feed and exits on the first loop tick
    """Worker that stays quiet on status checks."""

    NAME = "quiet_status_worker"

    @override
    def loop(self) -> None:
        self.local_shutdown_event.set()


class QuietStreamWorker(HLSLoopedWorker):
    """Worker that stays quiet on stream checks."""

    NAME = "quiet_stream_worker"

    @override
    def loop(self) -> None:
        self.local_shutdown_event.set()


def _wait_until_dead(process: Process, timeout: float = 5.0) -> bool:
    # bounded poll: the process may still be alive when create_worker returns
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not process.is_alive():
            process.join()
            return True
        time.sleep(0.01)
    return False


@pytest.fixture(name="no_signals")
def no_signals_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    # Runner.__enter__ installs SIGINT/SIGTERM handlers; the in-process
    # context-manager tests must not take over the pytest process's signals
    """Disable signal installation for the runner tests."""
    monkeypatch.setattr("sxm.player.runner.init_signals", lambda *_a, **_k: None)


def test_create_worker_starts_process_and_reports_events() -> None:
    """Test Runner.create_worker starting a process that reports events."""
    runner = Runner(None, debug=False)

    worker = runner.create_worker(SleepyWorker, SleepyWorker.NAME)

    assert worker.name == "sleepy_worker"
    assert worker in runner.workers.values()
    assert worker.process.is_alive()
    # the spawned process carries the worker name, which is what the log
    # format's process-name field renders for every line the worker logs
    assert worker.process.name == SleepyWorker.NAME

    # the worker announces itself on the shared event queue
    event = runner.event_queue.safe_get(timeout=5)
    assert event is not None
    assert event.msg_src == SleepyWorker.NAME
    assert event.msg_type == EventTypes.SXM_STATUS

    worker.full_stop()
    worker.process.join(5)

    assert not worker.process.is_alive()

    num_failed, num_terminated = runner.stop_workers()
    assert (num_failed, num_terminated) == (0, 0)
    assert runner.stop_queues() == 0


def test_stop_workers_gracefully_shuts_down() -> None:
    """Test Runner.stop_workers shutting a worker down gracefully."""
    runner = Runner(None, debug=False)
    runner.create_worker(SleepyWorker, SleepyWorker.NAME)

    num_failed, num_terminated = runner.stop_workers()

    # the worker exits on the shutdown event, so no termination is needed
    assert (num_failed, num_terminated) == (0, 0)
    assert runner.workers == {}
    assert runner.stop_queues() >= 0


def test_stop_workers_terminates_hung_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test Runner.stop_workers terminating a hung worker."""
    # bounded graceful waits keep the test quick; the escalation itself is
    # covered below
    monkeypatch.setattr("sxm.player.runner.TERMINATE_JOIN_SECS", 0.05)
    runner = Runner(None, debug=False)
    runner.create_worker(StubbornWorker, StubbornWorker.NAME)

    num_failed, num_terminated = runner.stop_workers()

    # the stubborn worker only dies via SIGTERM, which stop_workers reports
    assert (num_failed, num_terminated) == (0, 1)
    assert runner.stop_queues() >= 0


def test_terminate_escalates_to_sigkill(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test Worker.terminate escalating to SIGKILL."""
    # a worker that never reacts to SIGTERM must still die: terminate
    # escalates to SIGKILL instead of leaving a zombie that hangs the
    # interpreter's atexit join
    monkeypatch.setattr("sxm.player.runner.TERMINATE_JOIN_SECS", 0.1)
    runner = Runner(None, debug=False)
    worker = runner.create_worker(UnkillableWorker, UnkillableWorker.NAME)

    assert worker.terminate() is True
    assert not worker.process.is_alive()

    assert runner.stop_queues() >= 0


def test_stop_queues_counts_leftover_events() -> None:
    """Test Runner.stop_queues counting leftover events."""
    runner = Runner(None, debug=False)
    runner.event_queue.safe_put(
        EventMessage("test-src", EventTypes.SXM_STATUS, "leftover")
    )

    assert runner.stop_queues() == 1


def test_stop_queues_abandons_wedged_feeder() -> None:
    """Test Runner.stop_queues abandoning a wedged feeder."""
    # a feeder parked before it could write anything (its write lock held
    # elsewhere) is invisible to drain(), so the queue looks empty at
    # close time; stop_queues must abandon the stuck join instead of
    # hanging the shutdown on it forever
    runner = Runner(None, debug=False)
    queue = runner.create_queue()

    # mp queues set _wlock at runtime, invisible to ty's stdlib view
    with queue._wlock:  # type: ignore[ty:missing-attribute]
        queue.safe_put(EventMessage("test-src", EventTypes.SXM_STATUS, "hello"))

        started = time.monotonic()
        num_items_left = runner.stop_queues()
        elapsed = time.monotonic() - started

    # nothing was visible to drain(); the bounded join waited its full
    # grace period, then let the shutdown finish
    assert num_items_left == 0
    assert runner.queues == []
    assert elapsed >= JOIN_THREAD_TIMEOUT - 0.1
    assert elapsed < 10


def test_runner_context_manager_stops_workers(no_signals: None) -> None:
    """Test Runner as a context manager stopping its workers."""
    with Runner(None, debug=False) as runner:
        runner.create_worker(SleepyWorker, SleepyWorker.NAME)

    assert runner.workers == {}


def test_runner_exit_propagates_exceptions(no_signals: None) -> None:
    """Test Runner.__exit__ propagating exceptions."""
    msg = "boom"
    with pytest.raises(RuntimeError), Runner(None, debug=False):
        raise RuntimeError(msg)


def test_stop_workers_reports_crashed_worker() -> None:
    """Test Runner.stop_workers reporting a crashed worker."""
    runner = Runner(None, debug=False)
    runner.create_worker(CrashingWorker, CrashingWorker.NAME)

    num_failed, num_terminated = runner.stop_workers()

    # terminated == 2 marks a worker found dead with a nonzero exit code
    assert (num_failed, num_terminated) == (0, 2)
    assert runner.stop_queues() >= 0


def test_create_worker_fails_fast_when_worker_dies_before_ready() -> None:
    """Test Runner.create_worker failing fast when the worker dies before ready."""
    # readiness is the startup event: a worker that dies before signalling
    # is noticed right away instead of stranding the parent for the full
    # hang-guard timeout
    runner = Runner(None, debug=False)

    with pytest.raises(RuntimeError, match="died during startup"):
        runner.create_worker(DyingStartupWorker, DyingStartupWorker.NAME)

    assert runner.stop_queues() >= 0


def test_create_worker_registers_worker_before_startup_wait() -> None:
    """Test Runner.create_worker registering the worker before the startup wait."""
    # regression (issues.md #2): create_worker raised before registering
    # the worker, so a restart that died during startup was never reaped
    # by check_dead_workers and never retried
    runner = Runner(None, debug=False)

    with pytest.raises(RuntimeError, match="died during startup"):
        runner.create_worker(DyingStartupWorker, DyingStartupWorker.NAME)

    assert DyingStartupWorker.NAME in runner.workers
    assert runner.check_dead_workers() == {
        DyingStartupWorker.NAME: (DyingStartupWorker, (), {})
    }

    assert runner.stop_queues() >= 0


def test_create_worker_times_out_when_never_ready() -> None:
    """Test Runner.create_worker timing out when the worker is never ready."""
    # the startup wait only guards against a hung worker: one that stays
    # alive but never signals ready is terminated after its class timeout
    runner = Runner(None, debug=False)

    with pytest.raises(RuntimeError, match="did not signal ready"):
        runner.create_worker(WedgedStartupWorker, WedgedStartupWorker.NAME)

    assert runner.stop_queues() >= 0


def test_full_stop_terminates_hung_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test Worker.full_stop terminating a hung worker."""
    monkeypatch.setattr("sxm.player.runner.TERMINATE_JOIN_SECS", 0.05)
    runner = Runner(None, debug=False)
    worker = runner.create_worker(StubbornWorker, StubbornWorker.NAME)

    worker.full_stop(wait_time=0.1)
    worker.process.join(5)

    assert not worker.process.is_alive()

    num_failed, num_terminated = runner.stop_workers()
    assert (num_failed, num_terminated) == (0, 2)
    assert runner.stop_queues() >= 0


def test_debug_mode_swaps_in_debug_logging() -> None:
    """Test Runner logging at DEBUG level in debug mode."""
    runner = Runner(None, debug=True)
    runner.create_worker(SleepyWorker, SleepyWorker.NAME)

    assert runner.log_level == "DEBUG"

    runner.stop_workers()
    runner.stop_queues()


def test_subscriber_workers_get_dedicated_queues() -> None:
    """Test Runner.create_worker giving subscriber workers dedicated queues."""
    runner = Runner(None, debug=False)
    status_worker = runner.create_worker(
        QuietStatusWorker, QuietStatusWorker.NAME, sxm_status=True
    )
    stream_worker = runner.create_worker(QuietStreamWorker, QuietStreamWorker.NAME)

    assert status_worker.sxm_status_queue is not None
    assert status_worker.hls_stream_queue is None
    assert stream_worker.hls_stream_queue is not None
    assert stream_worker.sxm_status_queue is None

    assert runner.stop_workers() == (0, 0)
    assert runner.stop_queues() >= 0


def test_check_dead_workers_prunes_crashed_worker() -> None:
    """Test Runner.check_dead_workers pruning a crashed worker."""
    runner = Runner(None, debug=False)
    worker = runner.create_worker(CrashingWorker, CrashingWorker.NAME)

    assert _wait_until_dead(worker.process)
    dead = runner.check_dead_workers()

    # the dead entry is reaped and its spawn spec returned so the caller
    # can decide what to do next
    assert dead == {CrashingWorker.NAME: (CrashingWorker, (), {})}
    assert CrashingWorker.NAME not in runner.workers

    # the sweep is throttled: a second call within the interval is a no-op
    assert runner.check_dead_workers() == {}

    assert runner.stop_queues() >= 0


def test_check_dead_workers_releases_subscriber_queues() -> None:
    """Test Runner.check_dead_workers releasing subscriber queues."""
    runner = Runner(None, debug=False)
    worker = runner.create_worker(
        QuietStatusWorker, QuietStatusWorker.NAME, sxm_status=True
    )
    queue = worker.sxm_status_queue
    assert queue is not None
    assert queue in runner.queues

    assert _wait_until_dead(worker.process)
    assert runner.check_dead_workers().keys() == {QuietStatusWorker.NAME}

    # the dead worker's queue is closed and untracked so events stop
    # flowing to a reader that no longer exists
    assert queue not in runner.queues

    assert runner.stop_queues() >= 0


def _worker_records(
    caplog: pytest.LogCaptureFixture, name: str
) -> list[tuple[str, str]]:
    return [
        (record.levelname, record.getMessage())
        for record in caplog.records
        if name in record.getMessage()
    ]


def test_check_dead_workers_logs_intentional_stop_as_info(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test Runner.check_dead_workers logging an intentional stop as info."""
    # a worker that stops itself (e.g. the HLS worker after the SXM client
    # dies) is an expected stop, not an error; exitcode 0 alone cannot
    # tell the difference because EventedWorker exits 0 after a crash too
    runner = Runner(None, debug=False)
    worker = runner.create_worker(QuietStreamWorker, QuietStreamWorker.NAME)

    assert _wait_until_dead(worker.process)
    with caplog.at_level(logging.INFO, logger="sxm.player"):
        dead = runner.check_dead_workers()

    assert dead.keys() == {QuietStreamWorker.NAME}
    assert _worker_records(caplog, QuietStreamWorker.NAME) == [
        ("INFO", f"Worker {QuietStreamWorker.NAME} stopped (exitcode 0)")
    ]

    assert runner.stop_queues() >= 0


def test_check_dead_workers_logs_global_shutdown_stop_as_info(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test Runner.check_dead_workers logging a global shutdown stop as info."""
    # a worker that exits because the runner is shutting down never sets
    # its own local flag; the shared shutdown flag still marks it deliberate
    runner = Runner(None, debug=False)
    worker = runner.create_worker(SleepyWorker, SleepyWorker.NAME)

    runner.shutdown_event.set()
    assert _wait_until_dead(worker.process)
    with caplog.at_level(logging.INFO, logger="sxm.player"):
        dead = runner.check_dead_workers()

    assert dead.keys() == {SleepyWorker.NAME}
    assert _worker_records(caplog, SleepyWorker.NAME) == [
        ("INFO", f"Worker {SleepyWorker.NAME} stopped (exitcode 0)")
    ]

    assert runner.stop_queues() >= 0


def test_check_dead_workers_logs_crash_as_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test Runner.check_dead_workers logging a crash as an error."""
    runner = Runner(None, debug=False)
    worker = runner.create_worker(CrashingWorker, CrashingWorker.NAME)

    assert _wait_until_dead(worker.process)
    with caplog.at_level(logging.ERROR, logger="sxm.player"):
        dead = runner.check_dead_workers()

    assert dead.keys() == {CrashingWorker.NAME}
    assert _worker_records(caplog, CrashingWorker.NAME) == [
        ("ERROR", f"Worker {CrashingWorker.NAME} died unexpectedly (exitcode 1)")
    ]

    assert runner.stop_queues() >= 0


def test_restart_worker_respawns_from_spec_and_enforces_cooldown() -> None:
    """Test Runner.restart_worker respawning from a spec and enforcing its cooldown."""
    runner = Runner(None, debug=False)
    worker = runner.create_worker(SleepyWorker, SleepyWorker.NAME)
    spec = worker.spec
    assert spec == (SleepyWorker, (), {})

    worker.full_stop()
    worker.process.join(5)
    assert not worker.process.is_alive()
    assert runner.check_dead_workers().keys() == {SleepyWorker.NAME}

    assert runner.restart_worker(SleepyWorker.NAME, spec) is True
    replacement = runner.workers[SleepyWorker.NAME]
    assert replacement is not worker
    assert replacement.process.is_alive()

    # die again immediately: the respawn is refused inside the cooldown
    replacement.full_stop()
    replacement.process.join(5)
    assert not replacement.process.is_alive()
    runner._next_check = 0.0  # backdate the sweep throttle
    assert runner.check_dead_workers().keys() == {SleepyWorker.NAME}
    assert runner.restart_worker(SleepyWorker.NAME, spec) is False
    assert SleepyWorker.NAME not in runner.workers

    # once the cooldown elapses (simulated), the spec respawns again;
    # backdate relative to the clock instead of to epoch 0 because
    # `time.monotonic()` has no defined epoch on a fresh boot
    runner._restarts[SleepyWorker.NAME] = time.monotonic() - RESTART_COOLDOWN - 1.0
    assert runner.restart_worker(SleepyWorker.NAME, spec) is True
    assert runner.workers[SleepyWorker.NAME].process.is_alive()

    assert runner.stop_workers() == (0, 0)
    assert runner.stop_queues() >= 0


def test_restart_worker_first_restart_ignores_clock_epoch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test Runner.restart_worker allowing a first restart near the clock epoch."""
    # `time.monotonic()` has no defined epoch: on a freshly-booted (or
    # VM-restored) machine it can still be seconds away from zero, and a
    # worker that has never been restarted must not fall inside the
    # cooldown window merely because of that
    monkeypatch.setattr(time, "monotonic", lambda: 5.0)

    runner = Runner(None, debug=False)
    created = []
    monkeypatch.setattr(runner, "create_worker", lambda *_: created.append(_[1]))

    assert runner.restart_worker(SleepyWorker.NAME, (SleepyWorker, (), {})) is True
    assert created == [SleepyWorker.NAME]

    # the second restart is a real repeat and the cooldown still refuses it
    assert runner.restart_worker(SleepyWorker.NAME, (SleepyWorker, (), {})) is False
    assert created == [SleepyWorker.NAME]


def test_runner_keeps_the_previous_log_file(tmp_path: Path) -> None:
    """Test Runner renaming the log file an earlier run left."""
    log_file = tmp_path / "player.log"
    log_file.write_text("last run")

    runner = Runner(log_file, debug=False)
    runner.stop_queues()

    assert (tmp_path / "player.previous.log").read_text() == "last run"
    assert not log_file.exists()


def test_rotate_log_file_rotates_once_a_day(tmp_path: Path) -> None:
    """Test Runner.rotate_log_file rotating only when a day has passed."""
    log_file = tmp_path / "player.log"
    runner = Runner(log_file, debug=False)
    runner.stop_queues()
    log_file.write_text("day 1")

    assert runner.rotate_log_file() is False
    assert log_file.read_text() == "day 1"

    runner._next_log_rotation = time.monotonic()
    assert runner.rotate_log_file() is True
    assert (tmp_path / "player.1.log").read_text() == "day 1"

    log_file.write_text("day 2")
    assert runner.rotate_log_file() is False
    assert log_file.read_text() == "day 2"


def test_rotate_log_file_does_nothing_without_a_log_file() -> None:
    """Test Runner.rotate_log_file doing nothing when no log file is set."""
    runner = Runner(None, debug=False)
    runner.stop_queues()
    runner._next_log_rotation = time.monotonic()

    assert runner.rotate_log_file() is False
