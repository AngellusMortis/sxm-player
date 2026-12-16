import time

import pytest

from sxm_player.queue import JOIN_THREAD_TIMEOUT, EventMessage, EventTypes
from sxm_player.runner import Runner
from sxm_player.workers import (
    HLSLoopedWorker,
    InterruptableWorker,
    SXMLoopedWorker,
)


class SleepyWorker(InterruptableWorker):
    # stands in for the real workers: runs until told to shut down, and
    # pushes one event onto the shared queue before idling
    NAME = "sleepy_worker"

    def run(self):
        self.push_event(EventMessage(self.name, EventTypes.SXM_STATUS, "startup"))

        while not (self.shutdown_event.is_set() or self.local_shutdown_event.is_set()):
            time.sleep(0.01)


class StubbornWorker(InterruptableWorker):
    # never watches its shutdown event, so it can only die by SIGTERM
    NAME = "stubborn_worker"

    def run(self):
        while True:
            time.sleep(0.01)


class CrashingWorker(InterruptableWorker):
    # dies right after signalling startup, like a worker whose setup fails
    NAME = "crashing_worker"

    def run(self):
        raise ValueError("worker exploded")


class QuietStatusWorker(SXMLoopedWorker):
    # drains its status feed and exits on the first loop tick
    NAME = "quiet_status_worker"

    def loop(self):
        self.local_shutdown_event.set()


class QuietStreamWorker(HLSLoopedWorker):
    NAME = "quiet_stream_worker"

    def loop(self):
        self.local_shutdown_event.set()


@pytest.fixture
def no_signals(monkeypatch):
    # Runner.__enter__ installs SIGINT/SIGTERM handlers; the in-process
    # context-manager tests must not take over the pytest process's signals
    monkeypatch.setattr("sxm_player.runner.init_signals", lambda *a, **k: None)


def test_create_worker_starts_process_and_reports_events():
    runner = Runner(None, False)

    worker = runner.create_worker(SleepyWorker, SleepyWorker.NAME)

    assert worker.name == "sleepy_worker"
    assert worker in runner.workers.values()
    assert worker.process.is_alive()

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


def test_stop_workers_gracefully_shuts_down():
    runner = Runner(None, False)
    runner.create_worker(SleepyWorker, SleepyWorker.NAME)

    num_failed, num_terminated = runner.stop_workers()

    # the worker exits on the shutdown event, so no termination is needed
    assert (num_failed, num_terminated) == (0, 0)
    assert runner.workers == {}
    assert runner.stop_queues() >= 0


def test_stop_workers_terminates_hung_worker():
    runner = Runner(None, False)
    runner.create_worker(StubbornWorker, StubbornWorker.NAME)

    num_failed, num_terminated = runner.stop_workers()

    # the stubborn worker only dies via SIGTERM, which stop_workers reports
    assert (num_failed, num_terminated) == (0, 1)
    assert runner.stop_queues() >= 0


def test_stop_queues_counts_leftover_events():
    runner = Runner(None, False)
    runner.event_queue.safe_put(
        EventMessage("test-src", EventTypes.SXM_STATUS, "leftover")
    )

    assert runner.stop_queues() == 1


def test_stop_queues_abandons_wedged_feeder():
    # a feeder parked before it could write anything (its write lock held
    # elsewhere) is invisible to drain(), so the queue looks empty at
    # close time; stop_queues must abandon the stuck join instead of
    # hanging the shutdown on it forever
    runner = Runner(None, False)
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


def test_runner_context_manager_stops_workers(no_signals):
    with Runner(None, False) as runner:
        runner.create_worker(SleepyWorker, SleepyWorker.NAME)

    assert runner.workers == {}


def test_runner_exit_propagates_exceptions(no_signals):
    with pytest.raises(RuntimeError), Runner(None, False):
        raise RuntimeError("boom")


def test_stop_workers_reports_crashed_worker():
    runner = Runner(None, False)
    runner.create_worker(CrashingWorker, CrashingWorker.NAME)

    num_failed, num_terminated = runner.stop_workers()

    # terminated == 2 marks a worker found dead with a nonzero exit code
    assert (num_failed, num_terminated) == (0, 2)
    assert runner.stop_queues() >= 0


def test_full_stop_terminates_hung_worker():
    runner = Runner(None, False)
    worker = runner.create_worker(StubbornWorker, StubbornWorker.NAME)

    worker.full_stop(wait_time=0.1)
    worker.process.join(5)

    assert not worker.process.is_alive()

    num_failed, num_terminated = runner.stop_workers()
    assert (num_failed, num_terminated) == (0, 2)
    assert runner.stop_queues() >= 0


def test_debug_mode_swaps_in_debug_logging():
    runner = Runner(None, True)
    runner.create_worker(SleepyWorker, SleepyWorker.NAME)

    assert runner.log_level == "DEBUG"

    runner.stop_workers()
    runner.stop_queues()


def test_subscriber_workers_get_dedicated_queues():
    runner = Runner(None, False)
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
