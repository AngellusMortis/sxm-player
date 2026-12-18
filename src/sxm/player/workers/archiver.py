import os
import pathlib
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import ClassVar, Dict, List, Optional, Set, Tuple, cast

from sxm.player.models import DBEpisode
from sxm.player.queue import EventMessage, EventTypes
from sxm.player.utils import (
    CUT_PADDING,
    CUT_TAIL_PADDING,
    METADATA_LEAD,
    create_fs_datetime,
    from_fs_datetime,
    get_files,
    path_uri,
    splice_file,
)
from sxm.player.workers.base import HLSLoopedWorker

__all__ = ["ArchiveWorker"]

ARCHIVE_DROPOFF = timedelta(hours=24)
ARCHIVE_CHUNK = timedelta(minutes=10)
ARCHIVE_BUFFER = timedelta(seconds=5)


class ArchiveWorker(HLSLoopedWorker):
    NAME = "archiver"

    stream_folder: str
    archive_folder: str
    channel_id: Optional[str] = None
    last_size: ClassVar[Dict[str, int]] = {}

    _delay: float = ARCHIVE_CHUNK.total_seconds()

    def __init__(
        self,
        stream_folder: str,
        archive_folder: str,
        *args,
        channel_id: Optional[str] = None,
        export_mp3: bool = False,
        processed_folder: Optional[str] = None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)

        # first loop runs in 11 minutes (ARCHIVE_CHUNK + 1 minute) to
        # ensure a full 10 minutes of audio exists
        self._next_loop = monotonic() + ARCHIVE_CHUNK.total_seconds() + 60

        self.stream_folder = stream_folder
        self.archive_folder = archive_folder
        # the processed folder lets retention consult the song database:
        # chunks an unspliced show still needs are spared from cleanup
        self.processed_folder = processed_folder
        self._state.processed_folder = processed_folder
        # the HLS recorder's rolling buffers end in .aac (or .mp3 when
        # exporting), and the archive chunks they splice into end in .m4a
        # (or .mp3); legacy .mp3 stream files are culled as strays
        self.stream_ext = "mp3" if export_mp3 else "aac"
        self.chunk_ext = "mp3" if export_mp3 else "m4a"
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
    def _channel(self) -> Optional[str]:
        """Channel this archiver watches: its own scope, or the shared one."""

        return self.channel_id or self._state.stream_channel

    def loop(self) -> None:
        if self._channel is None or self.stream_folder is None:
            self.local_shutdown_event.set()
            return

        deleted = 0
        archived = None

        if self.channel_id is not None:
            # a scoped archiver owns exactly one stream file and never
            # touches (or deletes) any other channel's file
            stream_file = os.path.join(
                self.stream_folder, f"{self.channel_id}.{self.stream_ext}"
            )
            if os.path.exists(stream_file):
                archived, removed = self._process_file(stream_file)
                deleted += removed
        else:
            for stream_file in get_files(self.stream_folder):
                abs_path = os.path.join(self.stream_folder, stream_file)
                archived, removed = self._process_file(abs_path)
                deleted += removed

        self._log.info(
            f"archived: deleted files: {deleted}, archived files: {archived}"
        )

    def _process_file(self, abs_path) -> Tuple[int, int]:
        archived = 0
        deleted = 0

        if not self._validate_name(abs_path):
            deleted += 1
        elif self._validate_size(abs_path):
            archived, removed = self._process_stream_file(abs_path)
            deleted += removed

        return (archived, deleted)

    def _validate_name(self, abs_path: str) -> bool:
        stream_file = os.path.basename(abs_path)
        file_parts = stream_file.split(".")
        if file_parts[-1] != self.stream_ext or file_parts[0] != self._channel:
            # the stream file lives in the streams folder; unlink the
            # original absolute path, not the bare basename (which would
            # point somewhere in the worker's current working directory)
            pathlib.Path(abs_path).unlink()
            return False
        return True

    def _validate_size(self, stream_file) -> bool:
        if not self._check_size(stream_file):
            self._log.error("archive not increasing, resetting channel")
            self.push_event(
                EventMessage(self.name, EventTypes.KILL_HLS_STREAM, self.channel_id)
            )
            return False
        return True

    def _check_size(self, abs_path: str) -> bool:
        current = pathlib.Path(abs_path).stat().st_size
        if (
            self.last_size.get(abs_path) is not None
            and self.last_size[abs_path] == current
        ):
            return False

        self.last_size[abs_path] = current
        return True

    def _chunk_window(self, archive_file: str) -> Optional[Tuple[datetime, datetime]]:
        """A chunk name's time span: `channel.<start>.<end>.<ext>`."""

        file_parts = archive_file.split(".")
        if len(file_parts) < 3:
            return None
        try:
            start = from_fs_datetime(file_parts[-3])
            end = from_fs_datetime(file_parts[-2])
        except ValueError:
            return None
        return (start, end)

    def _pending_show_windows(self) -> List[Tuple[datetime, datetime]]:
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

        done_guids: Set[str] = set()
        if self._state.db is not None:
            done_guids = {
                cast(str, episode.guid)
                for episode in self._state.db.query(DBEpisode).all()
            }

        windows: List[Tuple[datetime, datetime]] = []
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

    def _delete_old_archives(
        self, archive_folder: str, archive_base: str, current_file: str
    ) -> int:
        """Deletes any old versions of archive that is about to be made"""

        archive_files = get_files(archive_folder)
        pending_shows = self._pending_show_windows()

        now = datetime.now(timezone.utc)
        removed: int = 0
        for archive_file in archive_files:
            abs_path = os.path.join(archive_folder, archive_file)
            # age by modification time, not access time: reading a file
            # bumps atime, which would keep freshly-read old files alive forever
            modified_time = datetime.fromtimestamp(
                pathlib.Path(abs_path).stat().st_mtime, tz=timezone.utc
            )

            age = now - modified_time
            if age > ARCHIVE_DROPOFF:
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
            if (
                archive_file.startswith(archive_base) and archive_file != current_file
            ) or age > ARCHIVE_DROPOFF:
                self._log.debug(f"deleted old archive: {path_uri(abs_path)}")
                pathlib.Path(abs_path).unlink()
                removed += 1
        return removed

    def _process_stream_file(self, abs_path) -> Tuple[int, int]:
        """
        Processes stream file by creating an archive from
        it if necessary"""

        channel_id = self._channel
        if channel_id is None or self.archive_folder is None:
            return (0, 0)
        channel_archive = os.path.join(self.archive_folder, channel_id)

        # one full ARCHIVE_CHUNK of audio must exist beyond the initial
        # ARCHIVE_BUFFER offset before any chunk is eligible
        buffer_seconds = ARCHIVE_BUFFER.total_seconds()
        chunk_seconds = ARCHIVE_CHUNK.total_seconds()

        anchor = self._state.get_stream_anchor(channel_id)
        if anchor is not None:
            # the anchor maps the stream file's position 0 to radio time:
            # a recorder restart rewrites the file from position 0 while
            # the run's original start time no longer describes it. p
            # seconds of audio exist since the recorder spawned, so the
            # chunk names stay truthful even across restarts
            phi, spawn = anchor
            creation_time = datetime.fromtimestamp(
                phi + buffer_seconds, tz=timezone.utc
            )
            span = (monotonic() - spawn) - 2 * buffer_seconds
        else:
            # no anchor recorded yet: fall back to the legacy mapping of
            # position 0 to the channel's first live update
            now = self._state.radio_time or datetime.now(timezone.utc)
            # mtime, not atime: splice_file reads the stream file every cycle,
            # which keeps bumping atime forward and would make start_time drift
            start_time = self._state.start_time or datetime.fromtimestamp(
                pathlib.Path(abs_path).stat().st_mtime, tz=timezone.utc
            )

            creation_time = start_time + ARCHIVE_BUFFER
            span = ((now - ARCHIVE_BUFFER) - creation_time).total_seconds()

        chunks = int(span / chunk_seconds)

        archived = 0
        removed = 0
        for i in range(chunks):
            chunk_start = creation_time + timedelta(seconds=chunk_seconds * i)
            chunk_end = creation_time + timedelta(seconds=chunk_seconds * (i + 1))

            archive_base = f"{channel_id}.{create_fs_datetime(chunk_start)}"
            archive_filename = (
                f"{archive_base}.{create_fs_datetime(chunk_end)}.{self.chunk_ext}"
            )
            archive_output = os.path.join(channel_archive, archive_filename)
            if pathlib.Path(archive_output).exists():
                continue

            pathlib.Path(channel_archive).mkdir(exist_ok=True, parents=True)
            removed += self._delete_old_archives(
                channel_archive, archive_base, archive_filename
            )
            if (
                splice_file(
                    abs_path,
                    archive_output,
                    int(buffer_seconds + chunk_seconds * i),
                    int(buffer_seconds + chunk_seconds * (i + 1)),
                )
                is not None
            ):
                archived += 1

        return (archived, removed)
