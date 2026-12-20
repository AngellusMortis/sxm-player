from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple, Type

import pytest

from sxm.player.handlers import (
    handle_hls_stderror_lines_event,
    handle_hls_stream_started_event,
    handle_kill_hls_stream_event,
    handle_reset_sxm_event,
    handle_trigger_hls_stream_event,
    handle_update_metadata_event,
    handle_update_offset_event,
    handle_update_stream_anchor_event,
)
from sxm.player.models import PlayerState
from sxm.player.queue import EventMessage, EventTypes, Queue
from sxm.player.runner import STOP_WAIT_SECS, Runner, Worker
from sxm.player.workers import (
    ArchiveWorker,
    BaseWorker,
    HLSWorker,
    ProcessorWorker,
    ServerWorker,
)


class FakeWorker(Worker):
    """In-process Worker stand-in: no process is spawned, `full_stop`
    only flips a flag the tests can observe."""

    stopped = False

    def __init__(self, name: str) -> None:
        self.name = name
        self.stopped = False
        self.hls_stream_queue: Optional[Queue] = None
        self.spawn_kwargs: dict = {}

    def full_stop(self, wait_time: float = STOP_WAIT_SECS) -> None:
        self.stopped = True


def _make_runner(monkeypatch: pytest.MonkeyPatch) -> Tuple[Runner, List[FakeWorker]]:
    monkeypatch.setattr(
        "sxm.player.runner.configure_root_logger", lambda *args, **kwargs: None
    )
    runner = Runner(log_file=None, debug=False)

    def fake_create_worker(
        worker_class: Type[BaseWorker], name: str, *args: object, **kwargs: Any
    ) -> FakeWorker:
        worker = FakeWorker(name)
        worker.spawn_kwargs = kwargs
        runner.workers[name] = worker
        created.append(worker)
        return worker

    created: List[FakeWorker] = []
    monkeypatch.setattr(runner, "create_worker", fake_create_worker)
    return runner, created


def _trigger_event(channel_id: str = "octane") -> EventMessage:
    return EventMessage("main", EventTypes.TRIGGER_HLS_STREAM, (channel_id, "HLS_AAC"))


def _trigger(runner: Runner, state: PlayerState, channel_id: str = "octane") -> None:
    handle_trigger_hls_stream_event(
        _trigger_event(channel_id),
        runner,
        state,
        host="localhost",
        port=8000,
        output_folder="/tmp/sxm-player-test",
    )


def _kill(runner: Runner, state: PlayerState) -> None:
    handle_kill_hls_stream_event(
        EventMessage("main", EventTypes.KILL_HLS_STREAM, None), runner, state
    )


def _reset(runner: Runner, state: PlayerState) -> None:
    handle_reset_sxm_event(
        EventMessage(ServerWorker.NAME, EventTypes.RESET_SXM, None), runner, state
    )


def _seed_active_stream(state: PlayerState) -> None:
    state.stream_url = "http://localhost:9999/stream.m3u8"
    state.stream_channel = "octane"
    state.sxm_running = True


def test_reset_sxm_terminates_worker_and_resets_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test handle_reset_sxm_event terminating the worker and resetting state."""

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


def test_reset_sxm_resets_state_even_without_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test handle_reset_sxm_event resetting state without a server worker."""

    # the supervisor prunes a crashed server worker before emitting the
    # reset, so the state reset must not depend on the worker entry existing
    state = PlayerState()
    runner, _ = _make_runner(monkeypatch)
    _seed_active_stream(state)

    _reset(runner, state)

    assert state.stream_url is None
    assert state.stream_channel is None
    assert state.sxm_running is False


def _stderr(lines: List[str]) -> EventMessage:
    return EventMessage("hls_octane", EventTypes.HLS_STDERROR_LINES, lines)


def test_hls_stderr_resets_sxm_on_a_real_503(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test handle_hls_stderror_lines_event resetting SXM on an HTTP error 503."""

    # SXM answering 503 means the client needs a restart
    monkeypatch.setattr(FakeWorker, "terminate", lambda self: True)

    state = PlayerState()
    runner, _ = _make_runner(monkeypatch)
    runner.workers[ServerWorker.NAME] = FakeWorker(ServerWorker.NAME)
    _seed_active_stream(state)

    handle_hls_stderror_lines_event(
        _stderr(["[http @ 0x5646e6d86e40] HTTP error 503 Service Unavailable"]),
        runner,
        state,
    )

    assert ServerWorker.NAME not in runner.workers
    assert state.sxm_running is False


def test_hls_stderr_resets_sxm_on_server_returned_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test handle_hls_stderror_lines_event resetting SXM on Server returned 503."""

    monkeypatch.setattr(FakeWorker, "terminate", lambda self: True)

    state = PlayerState()
    runner, _ = _make_runner(monkeypatch)
    runner.workers[ServerWorker.NAME] = FakeWorker(ServerWorker.NAME)
    _seed_active_stream(state)

    handle_hls_stderror_lines_event(
        _stderr(["Server returned 503 Service Unavailable"]), runner, state
    )

    assert ServerWorker.NAME not in runner.workers
    assert state.sxm_running is False


def test_hls_stderr_ignores_503_segment_index(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test handle_hls_stderror_lines_event ignoring a 503 segment index."""

    # real ffmpeg HLS segment-failure lines: the number is the segment
    # index, not an HTTP status, so the SXM client must stay untouched
    state = PlayerState()
    runner, _ = _make_runner(monkeypatch)
    runner.workers[ServerWorker.NAME] = FakeWorker(ServerWorker.NAME)
    _seed_active_stream(state)

    handle_hls_stderror_lines_event(
        _stderr(
            [
                "[in#0 @ 0x5646e6d77f00] Failed to open segment 503 of playlist 0",
                (
                    "[in#0 @ 0x5646e6d77f00] Segment 503 of playlist 0 "
                    "failed too many times, skipping"
                ),
            ]
        ),
        runner,
        state,
    )

    assert ServerWorker.NAME in runner.workers
    assert state.sxm_running is True


def test_hls_stderr_ignores_503_inside_a_larger_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test handle_hls_stderror_lines_event ignoring 503 inside a larger number."""

    # ffmpeg timestamp discontinuity lines carry arbitrary offsets; one
    # containing the digits 503 must not be read as an HTTP 503
    state = PlayerState()
    runner, _ = _make_runner(monkeypatch)
    runner.workers[ServerWorker.NAME] = FakeWorker(ServerWorker.NAME)
    _seed_active_stream(state)

    handle_hls_stderror_lines_event(
        _stderr(
            [
                (
                    "[aist#0:0/aac @ 0x55c21035e4c0] timestamp discontinuity "
                    "(stream id=0): -189892785, new offset= 1369350341"
                )
            ]
        ),
        runner,
        state,
    )

    assert ServerWorker.NAME in runner.workers
    assert state.sxm_running is True


def test_update_offset_event_updates_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test handle_update_offset_event storing the offset in the state."""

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


def test_trigger_sets_stream_channel_to_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test handle_trigger_hls_stream_event setting stream_channel to the channel id."""

    state = PlayerState()
    monkeypatch.setattr(PlayerState, "get_channel", lambda self, name: object())
    runner, _ = _make_runner(monkeypatch)

    _trigger(runner, state)

    # regression: this was the whole (channel_id, protocol) tuple
    assert state.stream_channel == "octane"
    assert HLSWorker.NAME in runner.workers


def test_trigger_fixed_mode_keeps_playback_port_derivation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test handle_trigger_hls_stream_event keeping the playback port derivation."""

    # one fixed-port instance's shared recorder stays at the historic
    # derivation (proxy port + 1): an implicit external contract for
    # anything already listening there
    state = PlayerState()
    monkeypatch.setattr(PlayerState, "get_channel", lambda self, name: object())
    runner, created = _make_runner(monkeypatch)

    _trigger(runner, state)

    assert created[0].spawn_kwargs["playback_port"] is None


def test_trigger_auto_mode_picks_dynamic_playback_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test handle_trigger_hls_stream_event letting auto mode pick the playback port."""

    # --port 0 coexistence: the shared recorder gets playback_port=0 and
    # picks its own free UDP port in the worker process
    state = PlayerState()
    monkeypatch.setattr(PlayerState, "get_channel", lambda self, name: object())
    runner, created = _make_runner(monkeypatch)

    handle_trigger_hls_stream_event(
        _trigger_event("octane"),
        runner,
        state,
        host="localhost",
        port=8000,
        output_folder="/tmp/sxm-player-test",
        auto_ports=True,
    )

    assert created[0].spawn_kwargs["playback_port"] == 0


def test_trigger_puts_unix_sockets_in_the_output_folder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test handle_trigger_hls_stream_event putting sockets in the output folder."""

    # with an output folder every unix socket lands in its sockets
    # subfolder instead of the shared temp dir
    state = PlayerState()
    monkeypatch.setattr(PlayerState, "get_channel", lambda self, name: object())
    runner, created = _make_runner(monkeypatch)

    handle_trigger_hls_stream_event(
        _trigger_event("octane"),
        runner,
        state,
        host="localhost",
        port=8000,
        output_folder=str(tmp_path),
    )

    assert created[0].spawn_kwargs["socket_folder"] == str(tmp_path / "sockets")


def test_kill_stops_and_removes_all_stream_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test handle_kill_hls_stream_event stopping and removing all stream workers."""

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


def test_start_kill_start_cycle_leaves_no_stale_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test a trigger, kill and trigger cycle leaving no stale workers."""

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


def _stream_started(src: str, channel_id: str = "octane") -> EventMessage:
    return EventMessage(
        src,
        EventTypes.HLS_STREAM_STARTED,
        (channel_id, f"udp://127.0.0.1:{10000 + len(channel_id)}"),
    )


def test_scoped_kill_removes_only_that_channels_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test handle_kill_hls_stream_event removing only the killed channel's pipeline."""

    # a scoped kill tears down hls_/archiver_/processor_<channel> only;
    # other channels' pipelines and the shared stream state survive
    state = PlayerState()
    runner, _ = _make_runner(monkeypatch)
    _seed_active_stream(state)
    stopped = {}
    for name in (
        "hls_octane",
        "archiver_octane",
        "processor_octane",
        "hls_nitro",
        "archiver_nitro",
        "processor_nitro",
    ):
        worker = FakeWorker(name)
        runner.workers[name] = worker
        stopped[name] = worker

    handle_kill_hls_stream_event(
        EventMessage("hls_octane", EventTypes.KILL_HLS_STREAM, "octane"),
        runner,
        state,
    )

    for name in ("hls_octane", "archiver_octane", "processor_octane"):
        assert name not in runner.workers
        assert stopped[name].stopped
    for name in ("hls_nitro", "archiver_nitro", "processor_nitro"):
        assert name in runner.workers
        assert not stopped[name].stopped

    # the shared state is not part of a scoped teardown
    assert state.stream_channel == "octane"
    assert state.stream_url is not None


def test_scoped_stream_started_spawns_scoped_archiver_and_processor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test handle_hls_stream_started_event spawning a scoped archiver and processor."""

    # a scoped recorder announcing itself spawns archiver_<channel> and
    # processor_<channel>, bound to that channel, without touching the
    # shared stream state
    state = PlayerState()
    runner, created = _make_runner(monkeypatch)
    _seed_active_stream(state)

    handle_hls_stream_started_event(
        _stream_started("hls_octane"),
        runner,
        state,
        output_folder="/tmp/sxm-player-test",
        reset_songs=False,
    )

    archiver = runner.workers.get("archiver_octane")
    processor = runner.workers.get("processor_octane")
    assert archiver in created
    assert processor in created
    assert isinstance(archiver, FakeWorker)
    assert isinstance(processor, FakeWorker)
    assert archiver.spawn_kwargs["channel_id"] == "octane"
    assert processor.spawn_kwargs["channel_id"] == "octane"
    assert archiver.spawn_kwargs["stream_folder"] == "/tmp/sxm-player-test/streams"
    assert processor.spawn_kwargs["archive_folder"] == "/tmp/sxm-player-test/archive"

    # the announcement came from the scoped recorder's own msg tuple
    assert archiver.spawn_kwargs["stream_data"] == (
        "octane",
        f"udp://127.0.0.1:{10000 + len('octane')}",
    )

    # the shared pipeline is untouched: no singleton spawns, no state swap
    assert ArchiveWorker.NAME not in runner.workers
    assert ProcessorWorker.NAME not in runner.workers
    assert state.stream_channel == "octane"
    assert state.stream_url == "http://localhost:9999/stream.m3u8"


def test_scoped_stream_started_skips_existing_pipeline_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test handle_hls_stream_started_event skipping existing pipeline workers."""

    # a respawned recorder announcing itself must not duplicate an
    # archiver/processor pair that is already running
    state = PlayerState()
    runner, created = _make_runner(monkeypatch)
    existing = FakeWorker("archiver_octane")
    runner.workers["archiver_octane"] = existing

    handle_hls_stream_started_event(
        _stream_started("hls_octane"),
        runner,
        state,
        output_folder="/tmp/sxm-player-test",
        reset_songs=False,
    )

    assert runner.workers["archiver_octane"] is existing
    archivers = [w for w in created if w.name == "archiver_octane"]
    assert archivers == []
    assert "processor_octane" in runner.workers


def test_legacy_stream_started_spawns_shared_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test handle_hls_stream_started_event spawning the shared pipeline."""

    # the shared recorder keeps its behavior: stream data updates and the
    # singleton archiver/processor spawn
    state = PlayerState()
    runner, created = _make_runner(monkeypatch)

    handle_hls_stream_started_event(
        _stream_started(HLSWorker.NAME),
        runner,
        state,
        output_folder="/tmp/sxm-player-test",
        reset_songs=True,
    )

    assert state.stream_channel == "octane"
    assert state.stream_url == f"udp://127.0.0.1:{10000 + len('octane')}"
    assert [w.name for w in created] == [ArchiveWorker.NAME, ProcessorWorker.NAME]


def test_scoped_stream_started_forwards_proxy_address_to_processor_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test handle_hls_stream_started_event forwarding the proxy address when scoped."""

    # the processor asks the local proxy's HTTP API to probe episode
    # exposure, so it needs the proxy address and nothing more; the
    # archiver does not carry it
    state = PlayerState()
    runner, _ = _make_runner(monkeypatch)
    _seed_active_stream(state)

    handle_hls_stream_started_event(
        _stream_started("hls_octane"),
        runner,
        state,
        output_folder="/tmp/sxm-player-test",
        reset_songs=False,
        host="10.0.0.5",
        port=1234,
    )

    processor = runner.workers["processor_octane"]
    archiver = runner.workers["archiver_octane"]
    assert isinstance(processor, FakeWorker)
    assert isinstance(archiver, FakeWorker)
    assert processor.spawn_kwargs["host"] == "10.0.0.5"
    assert processor.spawn_kwargs["port"] == 1234
    assert "host" not in archiver.spawn_kwargs
    assert "port" not in archiver.spawn_kwargs


def test_legacy_stream_started_forwards_proxy_address_to_processor_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test handle_hls_stream_started_event forwarding the proxy address when shared."""

    state = PlayerState()
    runner, _ = _make_runner(monkeypatch)

    handle_hls_stream_started_event(
        _stream_started(HLSWorker.NAME),
        runner,
        state,
        output_folder="/tmp/sxm-player-test",
        reset_songs=True,
        host="10.0.0.5",
        port=1234,
    )

    archiver = runner.workers[ArchiveWorker.NAME]
    processor = runner.workers[ProcessorWorker.NAME]
    assert isinstance(archiver, FakeWorker)
    assert isinstance(processor, FakeWorker)
    assert "host" not in archiver.spawn_kwargs
    assert "port" not in archiver.spawn_kwargs
    assert processor.spawn_kwargs["host"] == "10.0.0.5"
    assert processor.spawn_kwargs["port"] == 1234


def test_legacy_kill_broadcast_skips_scoped_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test handle_kill_hls_stream_event skipping scoped workers on a shared kill."""

    # a shared-stream kill must not set the local shutdown of any scoped
    # pipeline: HLSStatusSubscriber stops on any KILL it receives
    state = PlayerState()
    runner, _ = _make_runner(monkeypatch)
    queues: List[Queue] = []
    shared = FakeWorker("archiver")
    shared.channel_id = None
    shared.hls_stream_queue = Queue()
    scoped = FakeWorker("archiver_octane")
    scoped.channel_id = "octane"
    scoped.hls_stream_queue = Queue()
    queues.extend([shared.hls_stream_queue, scoped.hls_stream_queue])
    runner.workers[shared.name] = shared
    runner.workers[scoped.name] = scoped

    try:
        _kill(runner, state)

        killed = shared.hls_stream_queue.safe_get()
        assert killed is not None
        assert killed.msg_type == EventTypes.KILL_HLS_STREAM
        # a None message means the scoped queue stayed empty, as intended
        assert scoped.hls_stream_queue.safe_get() is None
    finally:
        for queue in queues:
            queue.safe_close()


def test_metadata_routes_to_matching_scoped_workers(
    monkeypatch: pytest.MonkeyPatch, xm_live_channel: Dict[str, Any]
) -> None:
    """Test handle_update_metadata_event routing metadata to matching scoped workers."""

    # live metadata rides to every shared subscriber and to the one scoped
    # pipeline bound to that channel; other channels' pipelines skip it
    state = PlayerState()
    monkeypatch.setattr(
        PlayerState, "get_channel", lambda self, name: SimpleNamespace(id="octane")
    )
    runner, _ = _make_runner(monkeypatch)

    queues: List[Queue] = []
    targets = {}
    for name, channel_id in (
        ("archiver", None),
        ("archiver_octane", "octane"),
        ("archiver_nitro", "nitro"),
    ):
        worker = FakeWorker(name)
        worker.channel_id = channel_id
        worker.hls_stream_queue = Queue()
        queues.append(worker.hls_stream_queue)
        runner.workers[name] = worker
        targets[name] = worker

    try:
        handle_update_metadata_event(
            EventMessage("sxm", EventTypes.UPDATE_METADATA, xm_live_channel),
            runner,
            state,
        )

        # the guid payload resolves to the catalog id before routing
        assert state.stream_channel == "octane"

        for name, worker in targets.items():
            queue = worker.hls_stream_queue
            assert queue is not None
            event = queue.safe_get()
            if name == "archiver_nitro":
                assert event is None
            else:
                assert event is not None
                assert event.msg_type == EventTypes.UPDATE_METADATA
    finally:
        for queue in queues:
            queue.safe_close()


def test_scoped_stream_started_records_the_recorders_spawn_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test handle_hls_stream_started_event recording a scoped recorder's spawn time."""

    # the stream file is recreated when its recorder spawns, so the spawn
    # time is recorded before any anchor can arrive for it
    state = PlayerState()
    runner, _ = _make_runner(monkeypatch)
    monkeypatch.setattr("sxm.player.handlers.monotonic", lambda: 500.0)

    handle_hls_stream_started_event(
        _stream_started("hls_octane"),
        runner,
        state,
        output_folder="/tmp/sxm-player-test",
        reset_songs=False,
    )

    assert state.get_stream_spawn("octane") == 500.0


def test_legacy_stream_started_records_the_shared_streams_spawn_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test handle_hls_stream_started_event recording the shared stream's spawn time."""

    state = PlayerState()
    runner, _ = _make_runner(monkeypatch)
    monkeypatch.setattr("sxm.player.handlers.monotonic", lambda: 500.0)

    handle_hls_stream_started_event(
        _stream_started(HLSWorker.NAME),
        runner,
        state,
        output_folder="/tmp/sxm-player-test",
        reset_songs=True,
    )

    assert state.get_stream_spawn("octane") == 500.0


def test_update_stream_anchor_computes_phi_and_routes_to_the_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test handle_update_stream_anchor_event computing phi and routing by channel."""

    # the anchor's radio time minus the local time since spawn places the
    # stream file's position 0 in radio time (phi); the anchor stores under
    # the channel and rides to that channel's scoped pipeline only
    state = PlayerState()
    runner, _ = _make_runner(monkeypatch)
    monkeypatch.setattr("sxm.player.handlers.monotonic", lambda: 500.0)

    target = FakeWorker("hls_octane")
    target.channel_id = "octane"
    target.hls_stream_queue = Queue()
    other = FakeWorker("hls_nitro")
    other.channel_id = "nitro"
    other.hls_stream_queue = Queue()
    runner.workers[target.name] = target
    runner.workers[other.name] = other

    handle_hls_stream_started_event(
        _stream_started("hls_octane"),
        runner,
        state,
        output_folder="/tmp/sxm-player-test",
        reset_songs=False,
    )

    try:
        # the recorder spawned at mono 500; a segment served at mono 520
        # aired at radio time 1000, so position 0 is radio time 980
        handle_update_stream_anchor_event(
            EventMessage(
                "sxm", EventTypes.UPDATE_STREAM_ANCHOR, ("octane", 1000.0, 520.0)
            ),
            runner,
            state,
        )

        assert state.get_stream_anchor("octane") == (980.0, 500.0)

        event = target.hls_stream_queue.safe_get(timeout=5)
        assert event is not None
        assert event.msg_type == EventTypes.UPDATE_STREAM_ANCHOR
        assert event.msg == ("octane", 980.0, 500.0)
        # the scoped broadcast never reaches another channel's pipeline
        assert other.hls_stream_queue.safe_get() is None
    finally:
        target.hls_stream_queue.safe_close()
        other.hls_stream_queue.safe_close()


def test_update_stream_anchor_without_spawn_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test handle_update_stream_anchor_event ignoring an anchor with no spawn time."""

    # an anchor whose recorder never announced itself has no spawn time to
    # subtract, so it is dropped instead of anchoring garbage
    state = PlayerState()
    runner, _ = _make_runner(monkeypatch)
    worker = FakeWorker("hls_octane")
    worker.channel_id = "octane"
    worker.hls_stream_queue = Queue()
    runner.workers[worker.name] = worker

    try:
        handle_update_stream_anchor_event(
            EventMessage(
                "sxm", EventTypes.UPDATE_STREAM_ANCHOR, ("octane", 1000.0, 520.0)
            ),
            runner,
            state,
        )

        assert state.get_stream_anchor("octane") is None
        assert worker.hls_stream_queue.safe_get() is None
    finally:
        worker.hls_stream_queue.safe_close()


def test_scoped_kill_clears_that_channels_stream_timing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test handle_kill_hls_stream_event clearing the killed channel's stream timing."""

    state = PlayerState()
    runner, _ = _make_runner(monkeypatch)
    state.set_stream_spawn("octane", 100.0)
    state.set_stream_anchor(("octane", 500.0, 100.0))
    state.set_stream_spawn("nitro", 150.0)

    handle_kill_hls_stream_event(
        EventMessage("hls_octane", EventTypes.KILL_HLS_STREAM, "octane"),
        runner,
        state,
    )

    assert state.get_stream_spawn("octane") is None
    assert state.get_stream_anchor("octane") is None
    # other channels' pipelines are untouched by a scoped kill
    assert state.get_stream_spawn("nitro") == 150.0


def test_shared_kill_clears_the_shared_streams_timing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test handle_kill_hls_stream_event clearing the shared stream's timing."""

    state = PlayerState()
    runner, _ = _make_runner(monkeypatch)
    _seed_active_stream(state)
    state.set_stream_spawn("octane", 100.0)
    state.set_stream_anchor(("octane", 500.0, 100.0))

    _kill(runner, state)

    assert state.get_stream_spawn("octane") is None
    assert state.get_stream_anchor("octane") is None


RAW_XTRA_TUNE_PAYLOAD = {
    # a raw tune/peek response shares the channel-xtra type but describes
    # stream sources, not a timeline of cuts
    "type": "channel-xtra",
    "id": "guid-1",
    "streams": [{"GUID": "stream-guid", "Tier": "premium"}],
}

TIMELINED_XTRA_PAYLOAD = {
    # the synthesized payload an XTRA channel's update handler emits once it
    # has clips: a normal cut timeline, type and all
    "type": "channel-xtra",
    "id": "guid-1",
    "episodes": [],
    "items": [
        {
            "id": "cut-1",
            "timestamp": "2021-07-15T00:00:00.000Z",
            "duration": 40000,
            "cutFlags": ["SONG"],
            "name": "Sample Song",
            "artistName": "Sample Artist",
        }
    ],
}


def test_metadata_gate_ignores_raw_xtra_tune_payloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test handle_update_metadata_event ignoring raw XTRA tune payloads."""

    state = PlayerState()
    runner, _ = _make_runner(monkeypatch)

    handle_update_metadata_event(
        EventMessage("sxm", EventTypes.UPDATE_METADATA, RAW_XTRA_TUNE_PAYLOAD),
        runner,
        state,
    )

    assert state.live is None
    assert state.stream_channel is None


def test_metadata_gate_accepts_xtra_payloads_with_a_timeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test handle_update_metadata_event accepting XTRA payloads with a timeline."""

    state = PlayerState()
    monkeypatch.setattr(
        PlayerState, "get_channel", lambda self, name: SimpleNamespace(id="octane")
    )
    runner, _ = _make_runner(monkeypatch)

    handle_update_metadata_event(
        EventMessage("sxm", EventTypes.UPDATE_METADATA, TIMELINED_XTRA_PAYLOAD),
        runner,
        state,
    )

    assert state.live is not None
    assert state.stream_channel == "octane"
    # the XTRA timeline is readable like a linear one
    assert state.live.song_cuts[0].cut.title == "Sample Song"
