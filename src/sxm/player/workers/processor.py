"""Provide the archive processor worker."""

from __future__ import annotations

import json
import logging
import os
import pathlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Any, ClassVar, override

from sxm.api.storage import (
    get_filesystem_storage_backend,
    get_processed_storage_backend,
)
from sxm.models import XMCutMarker, XMEpisodeMarker, XMSong
from sxm.player.db_models import DBEpisode, DBSong
from sxm.player.utils import (
    CUT_PADDING,
    CUT_TAIL_PADDING,
    METADATA_LEAD,
    XTRA_HEAD_PAD,
    XTRA_TAIL_PAD,
    AudioFormat,
    from_fs_datetime,
    get_art_thumb_url,
    get_files,
    path_uri,
    probe_duration,
    splice_file,
    splice_files,
)
from sxm.player.workers.archiver import ARCHIVE_CHUNK
from sxm.player.workers.base import HLSLoopedWorker
from sxm.player.xm_cut import embed_xm_cut

__all__ = ["ProcessorWorker"]

# a spliced file smaller than this is a bad splice, not a short cut
_MIN_SPLICE_BYTES = 1000

MAX_DUPLICATE_COUNT = 5
# consecutive archive chunks are expected to butt together exactly; anything
# beyond this gap is a real hole in the recording (a recorder outage), and
# splicing across it would silently eat part of the cut
CONTINUITY_TOLERANCE = timedelta(seconds=1)
# a cut whose head predates the archive's earliest coverage can never be
# spliced: no recording of its start exists. Recording that guid in a
# per-channel state file lets the scan skip it instead of re-warning on
# every pass. Entries expire so a restored archive folder eventually gets
# its retry, and the file stays small on its own
SPLICE_FAILURE_TTL = timedelta(hours=24)
SPLICE_FAILURE_MAX = 1000
# a cut whose tail is missing from an archive that has no newer chunks is
# only given up on once it ended this long ago: the recorder may just be
# lagging or stalled and still deliver the tail
TAIL_GRACE = timedelta(hours=1)
# a splice that comes out too small gets this many retries before it is
# recorded as a permanent failure: a transient bad probe can heal on the
# next pass, but a cut that comes out tiny twice would otherwise retry
# and re-warn every pass forever
TOO_SMALL_RETRIES = 1


class ProcessorWorker(HLSLoopedWorker):
    """Runs song/show processor."""

    NAME = "processor"

    channel_id: str | None = None

    # probed durations of archive chunks, keyed by path: a chunk file is
    # immutable once written, so one probe serves the worker's lifetime
    _archive_durations: ClassVar[dict[str, float]] = {}
    # consecutive too-small splice attempts per cut guid, to tell a
    # transient one (retry) from a permanent one (stop retrying)
    _splice_too_small: ClassVar[dict[str, int]] = {}

    _delay: float = ARCHIVE_CHUNK.total_seconds()

    def __init__(
        self,
        processed_folder: str,
        archive_folder: str,
        *args: Any,
        channel_id: str | None = None,
        stream_folder: str | None = None,
        audio_format: AudioFormat = AudioFormat.M4A,
        archive_songs: bool | None = None,
        archive_shows: bool | None = None,
        show_allowlist: frozenset[str] | None = None,
        show_denylist: frozenset[str] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)

        self.processed_folder = processed_folder
        self.archive_folder = archive_folder
        # archive/streams always filesystem; processed respects
        # SXM_STORAGE_BACKEND
        self.archive_backend = get_filesystem_storage_backend(archive_folder)
        self.processed_backend = get_processed_storage_backend(processed_folder)
        self.stream_backend = (
            get_filesystem_storage_backend(stream_folder)
            if stream_folder is not None
            else None
        )
        # a channel-scoped processor splices one channel's archive; None
        # keeps the shared behavior of following whatever the state says
        self.channel_id = channel_id
        self.stream_folder = stream_folder
        self.audio_format = audio_format
        self.archive_songs = True if archive_songs is None else archive_songs
        self.archive_shows = True if archive_shows is None else archive_shows
        # case-fold once here so the per-pass check only folds the marker's
        # title; a non-empty list means only matching shows splice
        self.show_allowlist = frozenset(
            title.casefold() for title in (show_allowlist or ())
        )
        self.show_denylist = frozenset(
            title.casefold() for title in (show_denylist or ())
        )

        # known-unrecoverable cut guids for the current channel, loaded from
        # and persisted to `.splice_failures.json` beside the spliced files
        self._known_splice_failures: dict[str, float] | None = None
        self._splice_failures_path: str | None = None

        # first loop runs in 90 seconds, then every ARCHIVE_CHUNK — ~30
        # seconds after each Archiver pass, once its chunks are complete
        self._next_loop = monotonic() + 90
        self._state.processed_folder = self.processed_folder

        # force db initialization
        _ = self._state.db

        pathlib.Path(self.processed_folder).mkdir(exist_ok=True, parents=True)
        pathlib.Path(self.archive_folder).mkdir(exist_ok=True, parents=True)
        if self.stream_folder is not None:
            pathlib.Path(self.stream_folder).mkdir(exist_ok=True, parents=True)

        self._log.info(
            f"processing {path_uri(self.archive_folder)} "
            f"into {path_uri(self.processed_folder)}"
        )

    @property
    def _channel(self) -> str | None:
        """Channel this processor splices: its own scope, or the shared one."""
        return self.channel_id or self._state.stream_channel

    def _cut_pads(self) -> tuple[timedelta, timedelta, timedelta]:
        """
        Splice geometry for the processor's channel.

        Returns `(metadata lead, head pad, tail pad)`. Linear air-time
        stamps run ahead of the audio by `METADATA_LEAD` and drift, so
        cuts get wide padding. XTRA timestamps are exact clip starts on
        the stitched timeline, so no lead applies and the pads only
        absorb a couple seconds of stream-anchor jitter.
        """
        channel = None

        if self._channel is not None:
            channel = self._state.get_channel(self._channel)
        if channel is not None and channel.is_xtra:
            return (timedelta(), XTRA_HEAD_PAD, XTRA_TAIL_PAD)
        return (METADATA_LEAD, CUT_PADDING, CUT_TAIL_PADDING)

    def _stream_file(self) -> str | None:
        """Get the channel's continuous stream file, if there is one."""
        if self.stream_folder is None:
            return None
        ext = self.audio_format.stream_ext
        return str(Path(self.stream_folder) / f"{self._channel}.{ext}")

    @override
    def loop(self) -> None:
        self._delay = ARCHIVE_CHUNK.total_seconds()

        if self._channel is None or self._state.live is None:
            return
        # with both passes off the worker idles: no archive scan, no splice
        if not self.archive_songs and not self.archive_shows:
            return

        channel_archive = str(Path(self.archive_folder) / self._channel)
        pathlib.Path(channel_archive).mkdir(exist_ok=True, parents=True)

        archives = {}
        archive_files = get_files(channel_archive)
        for archive_file in archive_files:
            file_parts = archive_file.split(".")
            archive_key = f"{file_parts[1]}.{file_parts[2]}"
            archives[archive_key] = str(Path(channel_archive) / archive_file)
        self._log.debug(f"found {len(archives.keys())}")

        processed_songs = 0
        processed_shows = 0
        if self.archive_songs:
            processed_songs = self._process_cuts(archives, self._state.live.song_cuts)
        if self.archive_shows:
            processed_shows = self._process_cuts(
                archives, self._state.live.episode_markers
            )

        self._log.info(f"processed: {processed_songs} songs, {processed_shows} shows")

    def _path_filter(self, word: str) -> str:
        """
        Filter out known words to call issues for creating.

        names for folders/files.
        """
        return (
            word.replace("Counterfeit.", "Counterfeit")
            .replace("F**ker", "Fucker")
            .replace("Trust?", "Trust")
            .replace("P.O.D.", "POD")
            .replace("//", "-")
            .replace("@", "")
            .replace("(", "")
            .replace(")", "")
            .replace('"', "")
            .strip()
        )

    def _archive_duration(self, archive_file: str) -> float | None:
        """Measure a chunk's real play time, or None when it cannot be measured."""
        if archive_file in self._archive_durations:
            return self._archive_durations[archive_file]

        duration = probe_duration(archive_file)
        # failures are not cached: a chunk being written can fail to probe
        # once and report its real length on a later pass
        if duration is not None:
            self._archive_durations[archive_file] = duration
        return duration

    def _splice_failures(self) -> dict[str, float] | None:
        """
        Known-unrecoverable cut guids for the current channel, lazily.

        loaded from the per-channel state file (None when channel-less).
        """
        if self._channel is None:
            return None

        path = str(
            Path(self.processed_folder) / self._channel / ".splice_failures.json"
        )
        if path != self._splice_failures_path or self._known_splice_failures is None:
            self._splice_failures_path = path
            try:
                with pathlib.Path(path).open() as state_file:
                    raw = json.load(state_file)
            except (OSError, ValueError):
                # no state yet, or a hand-edited/corrupt file: start fresh
                raw = {}
            cutoff = datetime.now(UTC).timestamp() - SPLICE_FAILURE_TTL.total_seconds()
            self._known_splice_failures = {
                guid: at for guid, at in raw.items() if at >= cutoff
            }

        return self._known_splice_failures

    def _record_splice_failure(
        self,
        cut: XMCutMarker | XMEpisodeMarker,
        reason: str,
        level: int = logging.WARNING,
    ) -> None:
        """
        Mark a cut as permanently unsplicable: logs once at `level`, then.

        persists the guid so later passes skip it instead of re-logging.
        """
        failures = self._splice_failures()

        if failures is None or cut.guid in failures:
            return

        self._log.log(
            level,
            f"{self._channel}: {reason} for {cut.guid}, cannot splice; will not retry",
        )
        failures[cut.guid] = datetime.now(UTC).timestamp()

        path = self._splice_failures_path
        if path is None:
            return
        pathlib.Path(path).parent.mkdir(exist_ok=True, parents=True)

        # keep the file bounded on its own: newest entries within the cap
        entries = sorted(failures.items(), key=lambda item: -item[1])
        payload = dict(entries[:SPLICE_FAILURE_MAX])
        self._known_splice_failures = payload

        temp_path = f"{path}.tmp"
        with pathlib.Path(temp_path).open("w") as state_file:
            json.dump(payload, state_file)
        pathlib.Path(temp_path).replace(path)

    def _resolve_splice(
        self, archives: dict[str, str], cut: XMCutMarker | XMEpisodeMarker
    ) -> tuple[Any, ...] | None:
        """
        Pick the media sources and splice windows for a cut.

        Returns `(windows, out_ext)` where `windows` is a list of
        `(source, start_seconds, end_seconds)` tuples ordered along the cut —
        one window per archive chunk it spans, or a single window when the
        continuous stream file covers it. Returns `None` when the cut cannot
        be spliced yet (media not on disk) or the archive cannot cover it.
        """
        # prefer splicing from the continuous stream file when its timing is

        # known: the archive chunks are fixed windows with their own encode
        # seams, while the stream file is one unbroken timeline whose
        # position 0 is anchored in radio time
        channel = self._channel
        if channel is None:
            return None
        anchor = self._state.get_stream_anchor(channel)
        stream_file = self._stream_file()
        predates_stream_file = False
        if (
            anchor is not None
            and stream_file is not None
            and pathlib.Path(stream_file).exists()
        ):
            phi, spawn = anchor
            lead, head_pad, tail_pad = self._cut_pads()
            cut_epoch = cut.time.timestamp() + lead.total_seconds()
            head = head_pad.total_seconds()
            tail = tail_pad.total_seconds()
            p_start = cut_epoch - phi - head
            p_end = cut_epoch + cut.duration.total_seconds() + tail - phi
            if p_start < -1.0:
                # the cut aired before the stream file started; the archive
                # chunks may still hold it
                predates_stream_file = True
                self._log.debug(
                    f"{self._channel}: cut predates the stream file, "
                    "falling back to the archive"
                )
            elif p_end > monotonic() - spawn:
                # the cut's media is not on disk yet; try again next pass
                return None
            else:
                # the wall clock says the media is there, but a stalled
                # recorder may have written less than that: trust the
                # file's real length when it can be measured
                written = probe_duration(stream_file)
                if written is not None and p_end > written:
                    self._log.debug(
                        f"{self._channel}: stream file holds {written:.0f}s, "
                        f"cut needs {p_end:.0f}s; trying again next pass"
                    )
                    return None
                out_ext = self.audio_format.value
                return ([(stream_file, int(p_start), int(p_end))], out_ext)

        return self._resolve_archive_splice(
            archives, cut, predates_stream_file=predates_stream_file
        )

    def _resolve_archive_splice(
        self,
        archives: dict[str, str],
        cut: XMCutMarker | XMEpisodeMarker,
        *,
        predates_stream_file: bool = False,
    ) -> tuple[Any, ...] | None:
        """
        Build the per-chunk windows covering a cut's padded span.

        A cut longer than one archive chunk (a show) or one straddling a
        chunk boundary arrives as several windows, each on its own chunk's
        timeline. Chunks must cover the padded span continuously — a real
        gap in the recording means the cut is skipped whole rather than
        spliced with a hole in the middle.
        """
        chunks = []

        for archive_key, archive_file in archives.items():
            named_start, named_end = [
                from_fs_datetime(i) for i in archive_key.split(".")
            ]
            chunks.append((named_start, named_end, archive_file))

        chunks.sort(key=lambda chunk: chunk[0])

        lead, head_pad, tail_pad = self._cut_pads()
        start = cut.time + lead - head_pad
        end = cut.time + lead + cut.duration + tail_pad

        # a chunk starting at/after the padded span's end proves the recorder
        # moved on, so nothing can backfill a hole or tail inside the span
        has_later = any(chunk[0] >= end for chunk in chunks)

        selected = [chunk for chunk in chunks if chunk[1] > start and chunk[0] < end]
        if not selected:
            if has_later or datetime.now(UTC) - end > TAIL_GRACE:
                # a cut that aired before the archive's earliest chunk is
                # expected after every start, a hole between chunks is not;
                # an empty archive is the startup case too, since the
                # archiver writes its first chunk minutes after launch. A
                # cut predating the stream file aired before this run
                # recorded anything, so it is expected too
                archive_begins_after = (
                    predates_stream_file or not chunks or chunks[0][0] > start
                )
                self._record_splice_failure(
                    cut,
                    "no archive chunk holds the cut",
                    logging.INFO if archive_begins_after else logging.WARNING,
                )
            return None

        if selected[0][0] > start:
            # the archive begins inside the padded span: the cut's head is
            # not on disk and no later chunk can ever backfill it. Expected
            # for every cut that aired around recorder start, so not a
            # warning
            self._record_splice_failure(
                cut, "archive begins after the start of the cut", logging.INFO
            )
            return None

        return self._archive_windows(
            selected,
            start,
            end,
            cut,
            lead,
            has_later=has_later,
            has_chunks=bool(chunks),
            predates_stream_file=predates_stream_file,
        )

    def _archive_windows(
        self,
        selected: list[tuple[Any, ...]],
        start: datetime,
        end: datetime,
        cut: XMCutMarker | XMEpisodeMarker,
        lead: timedelta,
        *,
        has_later: bool = False,
        has_chunks: bool = True,
        predates_stream_file: bool = False,
    ) -> tuple[Any, ...] | None:
        """
        Map the selected chunks onto their slices of a padded span.

        `has_later` says a chunk newer than the span exists, which makes a
        missing tail permanent rather than a retry-next-pass. `has_chunks`
        says any chunk exists at all: before the archiver's first pass the
        archive is empty and an old cut's missing tail is not proof it
        will never arrive. `predates_stream_file` says the cut aired before
        this run's recording started, so a permanent failure is expected
        and logged at info rather than warning.
        """
        windows: list[tuple[Any, ...]] = []

        out_ext: str | None = None
        prev_effective_end: datetime | None = None

        for named_start, named_end, archive_file in selected:
            duration = self._archive_duration(archive_file)
            if duration is None:
                # an unprobeable chunk is assumed to hold its whole named
                # window rather than discarding the cut: a failed splice
                # retries on a later pass, a skipped cut is lost
                self._log.debug(
                    f"could not probe {path_uri(archive_file)}, "
                    "assuming its named window"
                )
                real_end = named_end
            else:
                real_end = named_start + timedelta(seconds=duration)
            # a chunk never holds media past its named window; a short probe
            # (a recorder restart cut the media) is what shrinks it below that
            effective_end = min(named_end, real_end)

            if (
                prev_effective_end is not None
                and named_start - prev_effective_end > CONTINUITY_TOLERANCE
            ):
                # a real gap: stitching would eat part of the cut, so skip it
                # whole. A chunk after the hole already exists and chunks
                # are written in order, so it can never be backfilled:
                # record it instead of re-warning every pass
                self._record_splice_failure(
                    cut,
                    f"gap in the archive before {path_uri(archive_file)}",
                    logging.INFO if predates_stream_file else logging.WARNING,
                )
                return None
            if (
                prev_effective_end is not None
                and named_start < prev_effective_end - CONTINUITY_TOLERANCE
            ):
                # duplicate coverage: a near-identical chunk from an older
                # naming grid (pre-drift-lock archives or a rebased grid)
                # overlaps the kept chunk's media; splicing both would
                # repeat that span, so only the first of each overlapping
                # run is used
                self._log.debug(
                    f"{self._channel}: skipping overlapping archive chunk "
                    f"{path_uri(archive_file)} (duplicate of a kept chunk)"
                )
                continue
            prev_effective_end = effective_end  # type: ignore[ty:unsound-assignment]  # effective_end is min() of Any

            ext = Path(archive_file).suffix.lstrip(".").lower() or "m4a"
            if out_ext is None:
                out_ext = ext
            elif out_ext != ext:
                # pieces with mixed containers cannot be joined losslessly
                self._log.warning(
                    f"{self._channel}: archive mixes {ext} and {out_ext} "
                    f"chunks, cannot splice {cut.guid}"
                )
                return None

            # this chunk's share of the padded span, on the chunk's own
            # timeline. `real_end` clamps the tail of a chunk a recorder
            # restart cut short
            chunk_start = max(start, named_start)
            chunk_end = min(end, named_end, real_end)
            if chunk_end <= chunk_start:
                continue

            local_start = (chunk_start - named_start).total_seconds()
            local_end = local_start + (chunk_end - chunk_start).total_seconds()
            windows.append((archive_file, int(local_start), int(local_end)))

        if not windows or out_ext is None:
            return None

        # the windows cover `start` through `prev_effective_end` continuously
        # (holes bail out above). The cut itself must be fully covered; a
        # short last chunk may clip the padding, but never the cut
        cut_end = cut.time + lead + cut.duration
        if prev_effective_end is None or prev_effective_end < cut_end:
            now = datetime.now(UTC)
            if cut_end > now:
                # the show is still airing: its tail chunks have not been
                # written yet, so this is a retry-next-pass, not an error
                self._log.debug(
                    f"{self._channel}: tail of {cut.guid} is not in the archive yet"
                )
            elif (has_later or now - cut_end > TAIL_GRACE) and has_chunks:
                # newer media exists (or the recorder is long overdue), so
                # the tail will never arrive: stop retrying this cut
                self._record_splice_failure(
                    cut,
                    "archive ends before the cut does",
                    logging.INFO if predates_stream_file else logging.WARNING,
                )
            else:
                self._log.debug(
                    f"{self._channel}: archive ends before {cut.guid} does, "
                    "retrying later"
                )
            return None

        return (windows, out_ext)

    def _splice_cut(
        self,
        cut: XMCutMarker | XMEpisodeMarker,
        windows: list[tuple[Any, ...]],
        out_ext: str,
    ) -> tuple[Any, ...] | None:
        """
        Splices a cut out of its media windows and builds its DB row.

        Returns `(db_item, is_song)` or `None` when the cut type is unknown
        or the produced file is unusable.
        """
        title = None

        album_or_show = None
        album_url = None
        artist = None
        channel = self._channel
        if channel is None:
            return None
        folder = str(Path(self.processed_folder) / channel)

        if isinstance(cut, XMEpisodeMarker):
            title = self._path_filter(cut.episode.title)
            album_or_show = self._path_filter(cut.episode.show.title)
            album_url = get_art_thumb_url(cut.episode.show.arts)

            filename = (
                f"{title}.{cut.time.strftime('%Y-%m-%d-%H.%M')}.{cut.guid}.{out_ext}"
            )
            folder = str(Path(folder) / "shows")
        elif isinstance(cut.cut, XMSong):
            title = self._path_filter(cut.cut.title)
            artist = self._path_filter(cut.cut.artists[0].name)

            if cut.cut.album is not None and cut.cut.album.title is not None:
                album_or_show = self._path_filter(cut.cut.album.title)
                album_url = get_art_thumb_url(cut.cut.album.arts)

            filename = f"{title}.{cut.guid}.{out_ext}"
            folder = str(Path(folder) / "songs" / artist)
        else:
            return None

        if album_or_show is not None:
            folder = str(Path(folder) / album_or_show)

        pathlib.Path(folder).mkdir(exist_ok=True, parents=True)
        path: str | None = str(Path(folder) / filename)
        self._log.debug(f"{cut.duration}: {path_uri(path)}")
        if True:  # path is always str here
            for source, splice_start_seconds, splice_end_seconds in windows:
                self._log.debug(
                    f"Splice song: (Song: {cut.time}, {cut.duration}), "
                    f"(Source: {path_uri(source)}, {splice_start_seconds}, "
                    f"{splice_end_seconds})"
                )
            path = (
                splice_file(windows[0][0], path, windows[0][1], windows[0][2])
                if len(windows) == 1
                else splice_files(windows, path)
            )

        if path is None or pathlib.Path(path).stat().st_size < _MIN_SPLICE_BYTES:
            reason = "splice failed"
            if path is not None:
                pathlib.Path(path).unlink()
                self._log.error(
                    f"spliced file too small, deleting {path_uri(path)}: "
                    f"{path_uri(windows[0][0])}"
                )
                reason = "spliced file came out too small"
            attempts = self._splice_too_small.get(cut.guid, 0) + 1
            self._splice_too_small[cut.guid] = attempts
            if attempts > TOO_SMALL_RETRIES:
                # the resolved window was proven to exist, so a second
                # failure is not transient: stop retrying the cut
                self._record_splice_failure(cut, f"{reason} {attempts} times")
            return None

        embed_xm_cut(Path(path), cut)

        return self._db_item_for_cut(
            cut, title, artist, album_or_show, album_url, path, channel
        )

    def _db_item_for_cut(
        self,
        cut: XMCutMarker | XMEpisodeMarker,
        title: str | None,
        artist: str | None,
        album_or_show: str | None,
        album_url: str | None,
        path: str,
        channel: str,
    ) -> tuple[Any, ...] | None:
        """Build the DB row for a spliced cut, or `None` for an unknown cut type."""
        # rows store the storage-backend key: the path relative to the
        # processed folder, as FileSystemStorageBackend consumers resolve it
        db_path = os.path.relpath(path, self.processed_folder).replace(os.sep, "/")
        if isinstance(cut, XMEpisodeMarker):
            return (
                DBEpisode(
                    guid=cut.guid,
                    title=title,
                    show=album_or_show,
                    air_time=cut.time,
                    channel=channel,
                    file_path=db_path,
                    image_url=album_url,
                ),
                False,
            )
        if isinstance(cut.cut, XMSong):
            return (
                DBSong(
                    guid=cut.guid,
                    title=title,
                    artist=artist,
                    album=album_or_show,
                    air_time=cut.time,
                    channel=channel,
                    file_path=db_path,
                    image_url=album_url,
                ),
                True,
            )
        return None

    def _process_cut(
        self, archives: dict[str, str], cut: XMCutMarker | XMEpisodeMarker
    ) -> bool:
        """
        Process `archives` to splice out an.

        instance of `XMMarker` if it exists.
        """
        if self._channel is None or self._state.db is None:
            return False

        splice = self._resolve_splice(archives, cut)
        if splice is None:
            return False

        windows, out_ext = splice
        self._log.debug(
            f"found {len(windows)} source(s) starting at {path_uri(windows[0][0])}"
        )

        built = self._splice_cut(cut, windows, out_ext)
        if built is None:
            return False

        db_item, is_song = built
        self._state.db.add(db_item)
        self._state.db.commit()
        self._log.debug(f"inserted cut {is_song}: {db_item.guid}")
        return True

    def _show_allowed(self, cut: XMEpisodeMarker) -> bool:
        """Return whether an episode marker passes the show allow/deny lists."""
        title = cut.episode.show.title.casefold()
        if self.show_allowlist:
            return title in self.show_allowlist
        if self.show_denylist:
            return title not in self.show_denylist
        return True

    def _process_cuts(
        self,
        archives: dict[str, str],
        cuts: list[XMCutMarker] | list[XMEpisodeMarker],
    ) -> int:
        """
        Process `archives` to splice out any.

        instance of `XMMarker` if it exists.
        """
        if self._state.live is None or self._state.db is None:
            return 0

        processed = 0
        failures = self._splice_failures()
        for cut in cuts:
            # `duration` is a timedelta, which never compares equal to
            # the float 0.0; only a zero timedelta matches here
            if cut.duration == timedelta(seconds=0):
                continue

            if isinstance(cut, XMEpisodeMarker) and not self._show_allowed(cut):
                # a show filtered out by the allow/deny list is skipped
                # silently: not a splice failure, and no DBEpisode row is
                # ever written for it
                self._log.debug(
                    f"skipping show {cut.episode.show.title!r} "
                    f"(guid {cut.guid}): filtered by archive show list"
                )
                continue

            if failures is not None and cut.guid in failures:
                # a head-less cut was already warned and persisted: the
                # scan keeps skipping it without another word
                continue

            db_item: DBSong | DBEpisode | None = None
            if isinstance(cut, XMEpisodeMarker):
                db_item = (
                    self._state.db.query(DBEpisode).filter_by(guid=cut.guid).first()
                )
            elif isinstance(cut.cut, XMSong):
                existing = (
                    self._state.db.query(DBSong)
                    .filter_by(title=cut.cut.title, artist=cut.cut.artists[0].name)
                    .all()
                )

                if len(existing) >= MAX_DUPLICATE_COUNT:
                    continue

                db_item = self._state.db.query(DBSong).filter_by(guid=cut.guid).first()

            if db_item is not None:
                continue

            title: str | None = None
            if isinstance(cut, XMEpisodeMarker):
                title = cut.episode.title
            elif isinstance(cut.cut, XMSong):
                title = cut.cut.title

            if title is None:
                title = "unknown"
            self._log.debug(f"processing {title}: {cut.time}: {cut.duration}{cut.guid}")
            success = self._process_cut(archives, cut)

            if success:
                processed += 1
        return processed
