from datetime import timedelta
from typing import List, Tuple

from sxm_player.handlers import (
    handle_kill_hls_stream_event,
    handle_reset_sxm_event,
    handle_trigger_hls_stream_event,
    handle_update_offset_event,
)
from sxm_player.models import PlayerState
from sxm_player.queue import EventMessage, EventTypes
from sxm_player.runner import STOP_WAIT_SECS, Runner, Worker
from sxm_player.workers import (
    ArchiveWorker,
    HLSWorker,
    ProcessorWorker,
    ServerWorker,
)


class FakeWorker(Worker):
    """In-process Worker stand-in: no process is spawned, `full_stop`
    only flips a flag the tests can observe."""

    stopped = False

    def __init__(self, name: str):
        self.name = name
        self.stopped = False
        self.hls_stream_queue = None

    def full_stop(self, wait_time=STOP_WAIT_SECS) -> None:
        self.stopped = True


def _make_runner(monkeypatch) -> Tuple[Runner, List[FakeWorker]]:
    monkeypatch.setattr(
        "sxm_player.runner.configure_root_logger", lambda *args, **kwargs: None
    )
    runner = Runner(log_file=None, debug=False)

    def fake_create_worker(worker_class, name, *args, **kwargs):
        worker = FakeWorker(name)
        runner.workers[name] = worker
        created.append(worker)
        return worker

    created: List[FakeWorker] = []
    monkeypatch.setattr(runner, "create_worker", fake_create_worker)
    return runner, created


def _trigger_event(channel_id: str = "octane") -> EventMessage:
    return EventMessage("main", EventTypes.TRIGGER_HLS_STREAM, (channel_id, "HLS_AAC"))


def _trigger(runner, state, channel_id: str = "octane"):
    handle_trigger_hls_stream_event(
        _trigger_event(channel_id),
        runner,
        state,
        host="localhost",
        port=8000,
        output_folder="/tmp/sxm-player-test",
    )


def _kill(runner, state):
    handle_kill_hls_stream_event(
        EventMessage("main", EventTypes.KILL_HLS_STREAM, None), runner, state
    )


def _reset(runner, state):
    handle_reset_sxm_event(
        EventMessage(ServerWorker.NAME, EventTypes.RESET_SXM, None), runner, state
    )


def _seed_active_stream(state: PlayerState) -> None:
    state.stream_url = "http://localhost:9999/stream.m3u8"
    state.stream_channel = "octane"
    state.sxm_running = True


def test_reset_sxm_terminates_worker_and_resets_state(monkeypatch):
    # FakeWorker never spawns a process, so terminate() has nothing to signal
    monkeypatch.setattr(FakeWorker, "terminate", lambda self: True)

    state = PlayerState()
    runner, _ = _make_runner(monkeypatch)
    runner.workers[ServerWorker.NAME] = FakeWorker(ServerWorker.NAME)
    _seed_active_stream(state)

    _reset(runner, state)

    assert ServerWorker.NAME not in runner.workers
    assert state.stream_url is None
    assert state.stream_channel is None
    assert state.sxm_running is False


def test_reset_sxm_resets_state_even_without_worker(monkeypatch):
    # the supervisor prunes a crashed server worker before emitting the
    # reset, so the state reset must not depend on the worker entry existing
    state = PlayerState()
    runner, _ = _make_runner(monkeypatch)
    _seed_active_stream(state)

    _reset(runner, state)

    assert state.stream_url is None
    assert state.stream_channel is None
    assert state.sxm_running is False


def test_update_offset_event_updates_state(monkeypatch):
    # the server worker ships the metronome offset as an UPDATE_OFFSET
    # event; the state stores it and the raw-live tuple carries it out to
    # the next worker
    state = PlayerState()
    runner, _ = _make_runner(monkeypatch)

    handle_update_offset_event(
        EventMessage("sxm", EventTypes.UPDATE_OFFSET, timedelta(seconds=2)),
        runner,
        state,
    )

    assert state.get_raw_live()[3] == timedelta(seconds=2)


def test_trigger_sets_stream_channel_to_id(monkeypatch):
    state = PlayerState()
    monkeypatch.setattr(PlayerState, "get_channel", lambda self, name: object())
    runner, _ = _make_runner(monkeypatch)

    _trigger(runner, state)

    # regression: this was the whole (channel_id, protocol) tuple
    assert state.stream_channel == "octane"
    assert HLSWorker.NAME in runner.workers


def test_kill_stops_and_removes_all_stream_workers(monkeypatch):
    state = PlayerState()
    runner, _ = _make_runner(monkeypatch)
    workers = {
        name: FakeWorker(name)
        for name in (HLSWorker.NAME, ArchiveWorker.NAME, ProcessorWorker.NAME)
    }
    runner.workers.update(workers)

    _kill(runner, state)

    # regression: only the HLS worker was looked up/stopped/deleted
    assert runner.workers == {}
    assert all(worker.stopped for worker in workers.values())
    assert state.stream_channel is None
    assert state.stream_url is None


def test_start_kill_start_cycle_leaves_no_stale_workers(monkeypatch):
    state = PlayerState()
    monkeypatch.setattr(PlayerState, "get_channel", lambda self, name: object())
    runner, created = _make_runner(monkeypatch)

    _trigger(runner, state)
    for name in (ArchiveWorker.NAME, ProcessorWorker.NAME):
        runner.workers[name] = FakeWorker(name)
    first_hls = created[0]

    _kill(runner, state)
    assert runner.workers == {}

    _trigger(runner, state, channel_id="coffee")

    # fresh HLS worker, no stale entries left over from the killed stream
    assert list(runner.workers) == [HLSWorker.NAME]
    assert created[1] is not first_hls
    assert first_hls.stopped
    assert state.stream_channel == "coffee"
