"""
ArchiveWorker chunk-grid behavior: names must stay stable while the
stream anchor jitters, and only a sustained anchor movement may rebase
them. The ffmpeg splice is patched out; its calls are inspected."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from multiprocessing import Event
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any

from sxm.player.event_queue import EventTypes, Queue
from sxm.player.utils import from_fs_datetime
from sxm.player.workers.archiver import (
    ARCHIVE_DROPOFF,
    STALLED_PASSES_BEFORE_RESET,
    ArchiveWorker,
)

if TYPE_CHECKING:
    import pytest

# radio time of the fake recorder's position 0
PHI = datetime(2026, 12, 18, tzinfo=UTC).timestamp()
# seconds of audio the fake recorder has "recorded" at spawn time
RECORDED = 1300.0


def _build_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[ArchiveWorker, list[tuple[str, str, int, int]]]:
    splice_calls = []

    def fake_splice(input_file: str, output_file: str, start: int, end: int) -> str:
        Path(output_file).write_bytes(b"a" * 4096)
        splice_calls.append((input_file, output_file, start, end))
        return output_file

    monkeypatch.setattr("sxm.player.workers.archiver.splice_file", fake_splice)
    # the fake stream file is not audio, so the clock alone sizes the grid
    monkeypatch.setattr("sxm.player.workers.archiver.probe_duration", lambda _: None)
    # ClassVars would leak state between tests in the same process
    monkeypatch.setattr(ArchiveWorker, "last_size", {})
    monkeypatch.setattr(ArchiveWorker, "stalled_passes", {})
    monkeypatch.setattr(ArchiveWorker, "_chunk_plans", {})

    worker = ArchiveWorker(
        str(tmp_path / "streams"),
        str(tmp_path / "archive"),
        hls_stream_queue=Queue(),
        stream_data=("octane", "http://localhost:9999/stream.m3u8"),
        channels=[],
        raw_live_data=(None, None, None, None),
        startup_event=Event(),
        shutdown_event=Event(),
        local_shutdown_event=Event(),
        event_queue=Queue(),
        name="archiver_octane",
        channel_id="octane",
        processed_folder=str(tmp_path / "processed"),
    )
    return worker, splice_calls


def _write_stream_file(tmp_path: Path, size: int = 4096) -> None:
    """The rolling buffer the archiver splices from; a growing size keeps
    the stalled-buffer kill from firing between passes."""

    stream = tmp_path / "streams" / "octane.aac"
    stream.parent.mkdir(parents=True, exist_ok=True)
    stream.write_bytes(b"s" * size)


def _anchor(worker: ArchiveWorker, spawn: float, phi: float = PHI) -> None:
    """Seeds the worker state with a stream anchor: position 0 sits at
    radio time `phi`, `RECORDED` seconds after the recorder spawned."""

    worker._state.set_stream_anchor(("octane", phi, spawn))


def _archive_names(tmp_path: Path) -> list[str]:
    folder = tmp_path / "archive" / "octane"
    if not folder.exists():
        return []
    return sorted(path.name for path in folder.iterdir())


def _windows(names: list[str]) -> list[Any]:
    """Parsed `(start, end)` radio-time windows of archive chunk names."""

    parsed = []
    for name in names:
        parts = name.split(".")
        parsed.append((from_fs_datetime(parts[-3]), from_fs_datetime(parts[-2])))
    return sorted(parsed)


def test_pass_without_an_anchor_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test ArchiveWorker.loop writing nothing without a stream anchor."""

    # position 0 has no radio-time mapping until the server serves a
    # segment: naming chunks now would guess, and guessed names never
    # match later passes
    worker, splice_calls = _build_worker(tmp_path, monkeypatch)
    _write_stream_file(tmp_path)

    worker.loop()

    assert splice_calls == []
    assert _archive_names(tmp_path) == []


def test_stalled_buffer_resets_only_after_repeated_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test ArchiveWorker resetting a stalled channel only after repeated passes."""

    # an upstream playlist rewrite can stall the recorder for a while without
    # it being wedged, so one no-growth pass is tolerated; the channel is
    # reset only once the stall has lasted STALLED_PASSES_BEFORE_RESET passes
    worker, _splice_calls = _build_worker(tmp_path, monkeypatch)
    _write_stream_file(tmp_path)

    worker.loop()  # baseline sample: no previous size to compare against

    for _ in range(STALLED_PASSES_BEFORE_RESET - 1):
        worker.loop()
        assert worker.event_queue.safe_get() is None

    worker.loop()
    event = worker.event_queue.safe_get()
    assert event is not None
    assert event.msg_type == EventTypes.KILL_HLS_STREAM
    assert event.msg == "octane"


def test_growing_buffer_clears_stall_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test ArchiveWorker.loop clearing the stall count when the buffer grows."""

    # a pass with growth ends the stall episode: a later stall starts its
    # count over instead of resetting the channel on its first stalled pass
    worker, _splice_calls = _build_worker(tmp_path, monkeypatch)
    _write_stream_file(tmp_path)
    worker.loop()

    for _ in range(STALLED_PASSES_BEFORE_RESET - 1):
        worker.loop()
    assert worker.event_queue.safe_get() is None

    _write_stream_file(tmp_path, size=8192)
    worker.loop()
    assert worker.event_queue.safe_get() is None

    for _ in range(STALLED_PASSES_BEFORE_RESET - 1):
        worker.loop()
        assert worker.event_queue.safe_get() is None

    worker.loop()
    event = worker.event_queue.safe_get()
    assert event is not None
    assert event.msg_type == EventTypes.KILL_HLS_STREAM


def test_anchor_jitter_keeps_chunk_names_stable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test ArchiveWorker.loop keeping chunk names stable under anchor jitter."""

    worker, splice_calls = _build_worker(tmp_path, monkeypatch)
    _write_stream_file(tmp_path)
    spawn = monotonic() - RECORDED
    _anchor(worker, spawn)

    worker.loop()
    first_pass = _archive_names(tmp_path)
    # ~1300s of audio beyond the 5s buffer offset -> 2 complete chunks
    assert len(first_pass) == 2
    assert len(splice_calls) == 2

    # segment air-time jitter moves the anchor a few seconds; the names
    # must not follow, or every pass would re-splice the whole archive
    _write_stream_file(tmp_path, size=8192)
    _anchor(worker, spawn, phi=PHI + 6)
    worker.loop()

    assert _archive_names(tmp_path) == first_pass
    assert len(splice_calls) == 2


def test_sustained_anchor_movement_rebases_chunk_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test ArchiveWorker.loop rebasing chunk names on a sustained anchor movement."""

    worker, _splice_calls = _build_worker(tmp_path, monkeypatch)
    _write_stream_file(tmp_path)
    spawn = monotonic() - RECORDED
    _anchor(worker, spawn)

    worker.loop()
    first_pass = _archive_names(tmp_path)
    assert len(first_pass) == 2

    # a real resync, well past jitter: the grid follows, older-grid
    # chunks are left in place to age out
    _write_stream_file(tmp_path, size=8192)
    _anchor(worker, spawn, phi=PHI + 40)
    worker.loop()

    assert "rebasing chunk names onto the corrected grid" in caplog.text
    rebased = _windows(_archive_names(tmp_path))
    assert len(rebased) == 4
    shift = timedelta(seconds=40)
    for start, end in _windows(first_pass):
        assert (start + shift, end + shift) in rebased


def test_recorder_restart_starts_a_fresh_grid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test ArchiveWorker.loop starting a fresh chunk grid after a recorder restart."""

    worker, splice_calls = _build_worker(tmp_path, monkeypatch)
    _write_stream_file(tmp_path)
    spawn = monotonic() - RECORDED
    _anchor(worker, spawn)

    worker.loop()
    assert len(_archive_names(tmp_path)) == 2

    # the recorder dies and respawns: the buffer is rewritten from 0 with
    # a new position-0 radio time, and the old grid is left in place
    _write_stream_file(tmp_path, size=2048)
    new_spawn = monotonic() - 1200
    worker._state.set_stream_spawn("octane", new_spawn)
    _anchor(worker, new_spawn, phi=PHI + 120)

    worker.loop()

    # 2 old-grid chunks + 1 new-grid chunk (~1200s of new audio)
    assert len(_archive_names(tmp_path)) == 3
    assert len(splice_calls) == 3


def test_chunks_stop_where_the_stream_file_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test ArchiveWorker.loop splicing only the audio the stream file holds."""

    # the clock says two chunks are complete, but the recorder fell behind
    # and the file only holds enough audio for the first
    worker, splice_calls = _build_worker(tmp_path, monkeypatch)
    monkeypatch.setattr("sxm.player.workers.archiver.probe_duration", lambda _: 700.0)
    _write_stream_file(tmp_path)
    _anchor(worker, monotonic() - RECORDED)

    worker.loop()

    assert [(start, end) for _input, _output, start, end in splice_calls] == [(5, 605)]


def test_chunks_past_retention_are_not_spliced_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test ArchiveWorker.loop leaving chunks past retention unspliced."""

    # the buffer holds a day more audio than usual, so its first two
    # chunks ended over 24 hours ago and retention has dropped them
    worker, splice_calls = _build_worker(tmp_path, monkeypatch)
    _write_stream_file(tmp_path)
    _anchor(worker, monotonic() - RECORDED - ARCHIVE_DROPOFF.total_seconds())

    worker.loop()

    starts = sorted(start for _input, _output, start, _end in splice_calls)
    assert starts[0] == 1205
    assert len(starts) == 144


def test_failed_splice_leaves_no_partial_chunk_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test ArchiveWorker.loop leaving no partial chunk after a failed splice."""

    worker, splice_calls = _build_worker(tmp_path, monkeypatch)

    # ffmpeg dies partway: the output file exists, but the splice
    # "failed" (returned None)
    def partial_splice(input_file: str, output_file: str, start: int, end: int) -> None:
        Path(output_file).write_bytes(b"a" * 512)
        splice_calls.append((input_file, output_file, start, end))

    monkeypatch.setattr("sxm.player.workers.archiver.splice_file", partial_splice)
    _write_stream_file(tmp_path)
    _anchor(worker, monotonic() - RECORDED)

    worker.loop()

    assert len(splice_calls) == 2
    # a partial chunk would shadow the retry through the exists check
    assert _archive_names(tmp_path) == []
