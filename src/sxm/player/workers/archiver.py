"""Provide the archiver worker."""

from __future__ import annotations

import pathlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Any, ClassVar, cast, override

from sxm.api.storage import get_filesystem_storage_backend
from sxm.player.db_models import DBEpisode
from sxm.player.event_queue import EventMessage, EventTypes
from sxm.player.utils import (
    CUT_PADDING,
    CUT_TAIL_PADDING,
    METADATA_LEAD,
    AudioFormat,
    create_fs_datetime,
    from_fs_datetime,
    get_files,
    path_uri,
    probe_duration,
    splice_file,
)
from sxm.player.workers.base import HLSLoopedWorker

__all__ = ["ArchiveWorker"]

# a chunk name is channel.<start>.<end>.<ext>: three dot-separated fields
_CHUNK_PARTS = 3

ARCHIVE_DROPOFF = timedelta(hours=24)
ARCHIVE_CHUNK = timedelta(minutes=10)
ARCHIVE_BUFFER = timedelta(seconds=5)
# consecutive no-growth passes (10 minutes each) tolerated before the
# channel is reset: an upstream playlist rewrite can stall the recorder's
# the recorder for a while without the recorder being wedged, and resetting the
# channel tears its whole pipeline down for a rebuild
STALLED_PASSES_BEFORE_RESET = 3
# segment air times jitter by a few seconds pass to pass, so a fresh
# anchor measurement every pass would shift every chunk name and make
# the exists check miss — re-splicing the whole archive under
# near-identical names forever. A channel's chunk grid is locked per
# recorder spawn instead, and only a sustained movement beyond this
# tolerance (a real upstream resync or accumulated clock drift) adopts
# the fresh measurement's grid
CHUNK_REBASE_TOLERANCE = timedelta(seconds=15)


class ArchiveWorker(HLSLoopedWorker):
    """Archive live streams to disk."""

    NAME = "archiver"

    stream_folder: str
    archive_folder: str
    channel_id: str | None = None
    last_size: ClassVar[dict[str, int]] = {}
    # consecutive no-growth passes per stream file, keyed like last_size;
    # a growth observation clears the entry
    stalled_passes: ClassVar[dict[str, int]] = {}
    # locked chunk grids, channel -> (recorder spawn, position-0 creation
    # time); ClassVar to mirror last_size's shared-instance behavior
    _chunk_plans: ClassVar[dict[str, tuple[float, datetime]]] = {}

    _delay: float = ARCHIVE_CHUNK.total_seconds()

    def __init__(
        self,
        stream_folder: str,
        archive_folder: str,
        *args: Any,
        channel_id: str | None = None,
        audio_format: AudioFormat = AudioFormat.M4A,
        processed_folder: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)

        # first loop runs in 11 minutes (ARCHIVE_CHUNK + 1 minute) to
        # ensure a full 10 minutes of audio exists
        self._next_loop = monotonic() + ARCHIVE_CHUNK.total_seconds() + 60

        self.stream_folder = stream_folder
        self.archive_folder = archive_folder
        # archive and streams always use filesystem, ignoring
        # SXM_STORAGE_BACKEND
        self.stream_backend = get_filesystem_storage_backend(stream_folder)
        self.archive_backend = get_filesystem_storage_backend(archive_folder)
        # the processed folder lets retention consult the song database:
        # chunks an unspliced show still needs are spared from cleanup
        self.processed_folder = processed_folder
        self._state.processed_folder = processed_folder
        # the HLS recorder's rolling buffers end in .aac (or .mp3 for that
        # format), and the archive chunks they splice into end in the
        # chosen container's extension (`.m4a` by default); legacy .mp3
        # stream files are culled as strays
        self.stream_ext = audio_format.stream_ext
        self.chunk_ext = audio_format.value
        # a channel-scoped archiver watches one stream file; None keeps
        # the shared behavior of following whatever the state says
        self.channel_id = channel_id

        pathlib.Path(self.stream_folder).mkdir(exist_ok=True, parents=True)
        pathlib.Path(self.archive_folder).mkdir(exist_ok=True, parents=True)

        self._log.info(
            f"archiving streams from {path_uri(self.stream_folder)} "
            f"into {path_uri(self.archive_folder)}"
        )

    @property
    def _channel(self) -> str | None:
        """Channel this archiver watches: its own scope, or the shared one."""
        return self.channel_id or self._state.stream_channel

    @override
    def loop(self) -> None:
        channel = self._channel
        if channel is None:
            self.local_shutdown_event.set()
            return

        # retention is independent of splicing: chunks age out even
        # while the anchor gate holds new splices back (a fresh
        # recording, or the first pass after a restart)
        deleted = self._delete_old_archives(str(Path(self.archive_folder) / channel))
        archived = None

        if self.channel_id is not None:
            # a scoped archiver owns exactly one stream file and never
            # touches (or deletes) any other channel's file
            stream_file = str(
                Path(self.stream_folder) / f"{self.channel_id}.{self.stream_ext}"
            )
            if pathlib.Path(stream_file).exists():
                archived, removed = self._process_file(stream_file)
                deleted += removed
        else:
            for stream_file in get_files(self.stream_folder):
                abs_path = str(Path(self.stream_folder) / stream_file)
                archived, removed = self._process_file(abs_path)
                deleted += removed

        self._log.info(
            f"archived: deleted files: {deleted}, archived files: {archived}"
        )

    def _process_file(self, abs_path: str) -> tuple[int, int]:
        archived = 0
        deleted = 0

        if not self._validate_name(abs_path):
            deleted += 1
        elif self._validate_size(abs_path):
            archived = self._process_stream_file(abs_path)

        return (archived, deleted)

    def _validate_name(self, abs_path: str) -> bool:
        stream_file = pathlib.Path(abs_path).name
        file_parts = stream_file.split(".")
        if file_parts[-1] != self.stream_ext or file_parts[0] != self._channel:
            # the stream file lives in the streams folder; unlink the
            # original absolute path, not the bare basename (which would
            # point somewhere in the worker's current working directory)
            pathlib.Path(abs_path).unlink()
            return False
        return True

    def _validate_size(self, stream_file: str) -> bool:
        if self._check_size(stream_file):
            return True

        stalled = self.stalled_passes.get(stream_file, 0) + 1
        self.stalled_passes[stream_file] = stalled
        if stalled < STALLED_PASSES_BEFORE_RESET:
            self._log.warning(
                f"archive not increasing (stalled pass {stalled} of "
                f"{STALLED_PASSES_BEFORE_RESET}), waiting before resetting channel"
            )
            return False

        self._log.error("archive not increasing, resetting channel")
        self.push_event(
            EventMessage(self.name, EventTypes.KILL_HLS_STREAM, self.channel_id)
        )
        return False

    def _check_size(self, abs_path: str) -> bool:
        current = pathlib.Path(abs_path).stat().st_size
        if self.last_size.get(abs_path) == current:
            return False

        self.last_size[abs_path] = current
        self.stalled_passes.pop(abs_path, None)
        return True

    def _chunk_window(self, archive_file: str) -> tuple[datetime, datetime] | None:
        """Parse a chunk name's time span: `channel.<start>.<end>.<ext>`."""
        file_parts = archive_file.split(".")
        if len(file_parts) < _CHUNK_PARTS:
            return None
        try:
            start = from_fs_datetime(file_parts[-3])
            end = from_fs_datetime(file_parts[-2])
        except ValueError:
            return None
        return (start, end)

    def _pending_show_windows(self) -> list[tuple[datetime, datetime]]:
        """
        Time spans of shows the processor cannot splice yet.

        A show airing now, or aired but not yet spliced, still needs its
        archive chunks; deleting them would make it forever unprocessable.
        Spans are padded well past the processor's splice window so the
        boundary chunks survive cleanup too.
        """
        live = self._state.live

        if live is None:
            return []

        done_guids: set[str] = set()
        if self._state.db is not None:
            done_guids = {
                cast("str", episode.guid)
                for episode in self._state.db.query(DBEpisode).all()
            }

        windows: list[tuple[datetime, datetime]] = []
        for marker in live.episode_markers:
            if marker.guid in done_guids:
                continue
            if marker.duration == timedelta(seconds=0):
                continue
            windows.append(
                (
                    marker.time + METADATA_LEAD - CUT_PADDING,
                    marker.time + METADATA_LEAD + marker.duration + CUT_TAIL_PADDING,
                )
            )
        return windows

    def _delete_old_archives(self, archive_folder: str) -> int:
        """Delete archive chunks past their 24-hour retention."""
        # the channel archive folder is created on the first splice; a
        # fresh install (or the first pass after wiping the archive)
        # has nothing to prune yet
        if not pathlib.Path(archive_folder).is_dir():
            return 0
        archive_files = get_files(archive_folder)
        pending_shows = self._pending_show_windows()

        now = datetime.now(UTC)
        removed: int = 0
        for archive_file in archive_files:
            abs_path = Path(archive_folder) / archive_file
            # age by modification time, not access time: reading a file
            # bumps atime, which would keep freshly-read old files alive forever
            modified_time = datetime.fromtimestamp(
                pathlib.Path(abs_path).stat().st_mtime, tz=UTC
            )

            age = now - modified_time
            if age <= ARCHIVE_DROPOFF:
                continue

            # a show that has aired but not been spliced still needs its
            # chunks; they are kept until the processor catches up
            chunk_window = self._chunk_window(archive_file)
            if chunk_window is not None and any(
                chunk_window[1] > window[0] and chunk_window[0] < window[1]
                for window in pending_shows
            ):
                self._log.debug(
                    f"kept old archive for a pending show: {path_uri(abs_path)}"
                )
                continue

            self._log.debug(f"deleted old archive: {path_uri(abs_path)}")
            pathlib.Path(abs_path).unlink()
            removed += 1
        return removed

    def _chunk_plan(
        self, channel_id: str, spawn: float, fresh_creation: datetime
    ) -> datetime:
        """
        Lock the radio-time grid a channel's chunk names are built on.

        The anchor's implied position-0 creation time jitters a few
        seconds between measurements, but the locked grid keeps chunk
        names stable for a recorder's whole life, so the exists check
        actually recognizes last pass's chunks. Older chunks from a
        superseded grid are left to age out — the stream file still
        holds their media, and the processor skips overlapping
        duplicate chunks when splicing.
        """
        plan = self._chunk_plans.get(channel_id)

        if plan is not None and plan[0] == spawn:
            planned = plan[1]
            drift = abs((fresh_creation - planned).total_seconds())
            if drift <= CHUNK_REBASE_TOLERANCE.total_seconds():
                return planned
            self._log.warning(
                f"{channel_id}: stream anchor moved by {drift:.1f}s, "
                "rebasing chunk names onto the corrected grid"
            )
        self._chunk_plans[channel_id] = (spawn, fresh_creation)
        return fresh_creation

    def _process_stream_file(self, abs_path: str) -> int:
        """
        Process stream file by creating an archive from.

        it if necessary.
        """
        channel_id = self._channel

        if channel_id is None:
            return 0
        channel_archive = Path(self.archive_folder) / channel_id

        anchor = self._state.get_stream_anchor(channel_id)
        if anchor is None:
            # position 0 has no radio-time mapping until the server serves
            # a segment — a fresh recording, or the anchor not yet
            # re-established after a restart. Naming chunks without it
            # would only guess, and guessed names never match later passes
            self._log.debug(
                f"{channel_id}: no stream anchor yet, skipping archive pass"
            )
            return 0

        # one full ARCHIVE_CHUNK of audio must exist beyond the initial
        # ARCHIVE_BUFFER offset before any chunk is eligible
        buffer_seconds = ARCHIVE_BUFFER.total_seconds()
        chunk_seconds = ARCHIVE_CHUNK.total_seconds()

        # the anchor maps the stream file's position 0 to radio time:
        # a recorder restart rewrites the file from position 0 while
        # the run's original start time no longer describes it. p
        # seconds of audio exist since the recorder spawned, so the
        # chunk names stay truthful even across restarts
        phi, spawn = anchor
        creation_time = self._chunk_plan(
            channel_id,
            spawn,
            datetime.fromtimestamp(phi + buffer_seconds, tz=UTC),
        )
        recorded = monotonic() - spawn
        # a recorder that fell behind has written less than the clock says,
        # and a chunk spliced past the end of the file comes out short
        written = probe_duration(abs_path)
        available = recorded if written is None else min(recorded, written)
        span = available - 2 * buffer_seconds

        chunks = int(span / chunk_seconds)

        archived = 0

        for i in range(chunks):
            # retention has already dropped a chunk this old, and splicing
            # it again would hand it a fresh 24 hours
            chunk_age = recorded - (buffer_seconds + chunk_seconds * (i + 1))
            if chunk_age > ARCHIVE_DROPOFF.total_seconds():
                continue

            chunk_start = creation_time + timedelta(seconds=chunk_seconds * i)
            chunk_end = creation_time + timedelta(seconds=chunk_seconds * (i + 1))

            archive_base = f"{channel_id}.{create_fs_datetime(chunk_start)}"
            archive_filename = (
                f"{archive_base}.{create_fs_datetime(chunk_end)}.{self.chunk_ext}"
            )
            archive_output = str(Path(channel_archive) / archive_filename)
            if pathlib.Path(archive_output).exists():
                continue

            pathlib.Path(channel_archive).mkdir(exist_ok=True, parents=True)
            if (
                splice_file(
                    abs_path,
                    archive_output,
                    int(buffer_seconds + chunk_seconds * i),
                    int(buffer_seconds + chunk_seconds * (i + 1)),
                )
                is None
            ):
                # a failed splice can leave a partial file behind, and a
                # partial chunk would shadow the retry (the exists check
                # above) with truncated media
                if pathlib.Path(archive_output).exists():
                    pathlib.Path(archive_output).unlink()
            else:
                archived += 1

        return archived
