import json
import logging
import os
import pathlib
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import ClassVar, Dict, List, Optional, Tuple, Union

import httpx

from sxm.models import XMCutMarker, XMEpisodeMarker, XMSong
from sxm.player.models import DBEpisode, DBSong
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

__all__ = ["ProcessorWorker"]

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
# the exposure probe asks the running local proxy (which owns the SXM
# client) over one localhost request; a short timeout keeps a wedged proxy
# from stalling the splice loop
EXPOSURE_TIMEOUT = 10.0
# an API episode's air time is its original airing, so a rebroadcast can
# surface the same episode hours later; an 8-hour window matches the episode
# while keeping daily same-titled segments apart
EXPOSURE_AIR_WINDOW = timedelta(hours=8)


class ProcessorWorker(HLSLoopedWorker):
    """Runs song/show processor"""

    NAME = "processor"

    channel_id: Optional[str] = None

    # probed durations of archive chunks, keyed by path: a chunk file is
    # immutable once written, so one probe serves the worker's lifetime
    _archive_durations: ClassVar[Dict[str, float]] = {}
    # consecutive too-small splice attempts per cut guid, to tell a
    # transient one (retry) from a permanent one (stop retrying)
    _splice_too_small: ClassVar[Dict[str, int]] = {}

    _delay: float = ARCHIVE_CHUNK.total_seconds()

    def __init__(
        self,
        processed_folder: str,
        archive_folder: str,
        *args,
        channel_id: Optional[str] = None,
        stream_folder: Optional[str] = None,
        audio_format: AudioFormat = AudioFormat.M4A,
        host: Optional[str] = None,
        port: Optional[int] = None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)

        self.processed_folder = processed_folder
        self.archive_folder = archive_folder
        # a channel-scoped processor splices one channel's archive; None
        # keeps the shared behavior of following whatever the state says
        self.channel_id = channel_id
        self.stream_folder = stream_folder
        self.audio_format = audio_format

        # the exposure probe goes over localhost to the proxy's HTTP API;
        # SXM credentials never enter this worker
        if host is None or port is None:
            self._server_url: Optional[str] = None
            self._log.debug("episode API exposure check disabled: no proxy address")
        else:
            ip = host
            if ip == "0.0.0.0":  # nosec
                ip = "127.0.0.1"
            self._server_url = f"http://{ip}:{port}"

        # known-unrecoverable cut guids for the current channel, loaded from
        # and persisted to `.splice_failures.json` beside the spliced files
        self._known_splice_failures: Optional[Dict[str, float]] = None
        self._splice_failures_path: Optional[str] = None

        # first loop runs in 90 seconds, then every ARCHIVE_CHUNK — ~30
        # seconds after each Archiver pass, once its chunks are complete
        self._next_loop = monotonic() + 90
        self._state.processed_folder = self.processed_folder

        # force db initialization
        _ = self._state.db

        pathlib.Path(self.processed_folder).mkdir(exist_ok=True, parents=True)
        pathlib.Path(self.archive_folder).mkdir(exist_ok=True, parents=True)

        self._log.info(
            f"processing {path_uri(self.archive_folder)} "
            f"into {path_uri(self.processed_folder)}"
        )

    @property
    def _channel(self) -> Optional[str]:
        """Channel this processor splices: its own scope, or the shared one."""

        return self.channel_id or self._state.stream_channel

    def _cut_pads(self) -> Tuple[timedelta, timedelta, timedelta]:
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

    def _stream_file(self) -> Optional[str]:
        """The channel's continuous stream file, if there is one."""

        if self.stream_folder is None:
            return None
        ext = self.audio_format.stream_ext
        return os.path.join(self.stream_folder, f"{self._channel}.{ext}")

    def loop(self) -> None:
        self._delay = ARCHIVE_CHUNK.total_seconds()

        if (
            self._channel is None
            or self._state.live is None
            or self.archive_folder is None
        ):
            return

        channel_archive = os.path.join(self.archive_folder, self._channel)
        pathlib.Path(channel_archive).mkdir(exist_ok=True, parents=True)

        archives = {}
        archive_files = get_files(channel_archive)
        for archive_file in archive_files:
            file_parts = archive_file.split(".")
            archive_key = f"{file_parts[1]}.{file_parts[2]}"
            archives[archive_key] = os.path.join(channel_archive, archive_file)
        self._log.debug(f"found {len(archives.keys())}")

        processed_songs = self._process_cuts(archives, self._state.live.song_cuts)
        processed_shows = self._process_cuts(archives, self._state.live.episode_markers)

        self._log.info(f"processed: {processed_songs} songs, {processed_shows} shows")

    def _path_filter(self, word: str) -> str:
        """
        Filters out known words to call issues for creating
        names for folders/files"""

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

    def _archive_duration(self, archive_file: str) -> Optional[float]:
        """A chunk's real play time, or None when it cannot be measured."""

        if archive_file in self._archive_durations:
            return self._archive_durations[archive_file]

        duration = probe_duration(archive_file)
        # failures are not cached: a chunk being written can fail to probe
        # once and report its real length on a later pass
        if duration is not None:
            self._archive_durations[archive_file] = duration
        return duration

    def _splice_failures(self) -> Optional[Dict[str, float]]:
        """
        Known-unrecoverable cut guids for the current channel, lazily
        loaded from the per-channel state file (None when channel-less)."""

        if self._channel is None:
            return None

        path = os.path.join(
            self.processed_folder, self._channel, ".splice_failures.json"
        )
        if path != self._splice_failures_path or self._known_splice_failures is None:
            self._splice_failures_path = path
            try:
                with open(path) as state_file:
                    raw = json.load(state_file)
            except (OSError, ValueError):
                # no state yet, or a hand-edited/corrupt file: start fresh
                raw = {}
            cutoff = (
                datetime.now(timezone.utc).timestamp()
                - SPLICE_FAILURE_TTL.total_seconds()
            )
            self._known_splice_failures = {
                guid: at for guid, at in raw.items() if at >= cutoff
            }

        return self._known_splice_failures

    def _record_splice_failure(
        self,
        cut: Union[XMCutMarker, XMEpisodeMarker],
        reason: str,
        level: int = logging.WARNING,
    ) -> None:
        """
        Marks a cut as permanently unsplicable: logs once at `level`, then
        persists the guid so later passes skip it instead of re-logging."""

        failures = self._splice_failures()
        if failures is None or cut.guid in failures:
            return

        self._log.log(
            level,
            f"{self._channel}: {reason} for {cut.guid}, cannot splice; will not retry",
        )
        failures[cut.guid] = datetime.now(timezone.utc).timestamp()

        path = self._splice_failures_path
        if path is None:
            return
        pathlib.Path(path).parent.mkdir(exist_ok=True, parents=True)

        # keep the file bounded on its own: newest entries within the cap
        entries = sorted(failures.items(), key=lambda item: -item[1])
        payload = dict(entries[:SPLICE_FAILURE_MAX])
        self._known_splice_failures = payload

        temp_path = f"{path}.tmp"
        with open(temp_path, "w") as state_file:
            json.dump(payload, state_file)
        os.replace(temp_path, path)

    def _resolve_splice(
        self, archives: Dict[str, str], cut: Union[XMCutMarker, XMEpisodeMarker]
    ) -> Optional[tuple]:
        """
        Picks the media sources and splice windows for a cut.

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
        if (
            anchor is not None
            and stream_file is not None
            and os.path.exists(stream_file)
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

        return self._resolve_archive_splice(archives, cut)

    def _resolve_archive_splice(
        self, archives: Dict[str, str], cut: Union[XMCutMarker, XMEpisodeMarker]
    ) -> Optional[tuple]:
        """
        Builds the per-chunk windows covering a cut's padded span.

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
            if has_later or datetime.now(timezone.utc) - end > TAIL_GRACE:
                # a cut from before the archive begins is expected after
                # every start, a hole between chunks is not
                has_earlier = any(chunk[1] <= start for chunk in chunks)
                self._record_splice_failure(
                    cut,
                    "no archive chunk holds the cut",
                    logging.WARNING if has_earlier and has_later else logging.INFO,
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

        return self._archive_windows(selected, start, end, cut, lead, has_later)

    def _archive_windows(
        self,
        selected: List[tuple],
        start: datetime,
        end: datetime,
        cut: Union[XMCutMarker, XMEpisodeMarker],
        lead: timedelta,
        has_later: bool = False,
    ) -> Optional[tuple]:
        """
        Maps the selected chunks onto their slices of a padded span.

        `has_later` says a chunk newer than the span exists, which makes a
        missing tail permanent rather than a retry-next-pass.
        """

        windows: List[tuple] = []
        out_ext: Optional[str] = None
        prev_effective_end: Optional[datetime] = None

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
                    cut, f"gap in the archive before {path_uri(archive_file)}"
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
            prev_effective_end = effective_end

            ext = os.path.splitext(archive_file)[1].lstrip(".").lower() or "m4a"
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
            now = datetime.now(timezone.utc)
            if cut_end > now:
                # the show is still airing: its tail chunks have not been
                # written yet, so this is a retry-next-pass, not an error
                self._log.debug(
                    f"{self._channel}: tail of {cut.guid} is not in the archive yet"
                )
            elif has_later or now - cut_end > TAIL_GRACE:
                # newer media exists (or the recorder is long overdue), so
                # the tail will never arrive: stop retrying this cut
                self._record_splice_failure(cut, "archive ends before the cut does")
            else:
                self._log.debug(
                    f"{self._channel}: archive ends before {cut.guid} does, "
                    "retrying later"
                )
            return None

        return (windows, out_ext)

    def _splice_cut(
        self,
        cut: Union[XMCutMarker, XMEpisodeMarker],
        windows: List[tuple],
        out_ext: str,
    ) -> Optional[tuple]:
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
        if channel is None or self.processed_folder is None:
            return None
        folder = os.path.join(self.processed_folder, channel)

        if isinstance(cut, XMEpisodeMarker):
            title = self._path_filter(cut.episode.title)
            album_or_show = self._path_filter(cut.episode.show.title)
            album_url = get_art_thumb_url(cut.episode.show.arts)

            filename = (
                f"{title}.{cut.time.strftime('%Y-%m-%d-%H.%M')}.{cut.guid}.{out_ext}"
            )
            folder = os.path.join(folder, "shows")
        elif isinstance(cut.cut, XMSong):
            title = self._path_filter(cut.cut.title)
            artist = self._path_filter(cut.cut.artists[0].name)

            if cut.cut.album is not None and cut.cut.album.title is not None:
                album_or_show = self._path_filter(cut.cut.album.title)
                album_url = get_art_thumb_url(cut.cut.album.arts)

            filename = f"{title}.{cut.guid}.{out_ext}"
            folder = os.path.join(folder, "songs", artist)
        else:
            return None

        if album_or_show is not None:
            folder = os.path.join(folder, album_or_show)

        pathlib.Path(folder).mkdir(exist_ok=True, parents=True)
        path: Optional[str] = os.path.join(folder, filename)
        self._log.debug(f"{cut.duration}: {path_uri(path)}")
        if path is not None:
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

        if path is None or pathlib.Path(path).stat().st_size < 1000:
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

        is_song = False
        # rows store paths relative to the processed folder so the
        # catalog keeps resolving wherever the output tree lives
        db_path = os.path.relpath(path, self.processed_folder)
        db_item: Union[DBSong, DBEpisode]
        if isinstance(cut, XMEpisodeMarker):
            db_item = DBEpisode(
                guid=cut.guid,
                title=title,
                show=album_or_show,
                air_time=cut.time,
                channel=channel,
                file_path=db_path,
                image_url=album_url,
            )
        elif isinstance(cut.cut, XMSong):
            is_song = True
            db_item = DBSong(
                guid=cut.guid,
                title=title,
                artist=artist,
                album=album_or_show,
                air_time=cut.time,
                channel=channel,
                file_path=db_path,
                image_url=album_url,
            )
        else:
            return None

        return (db_item, is_song)

    def _process_cut(
        self, archives: Dict[str, str], cut: Union[XMCutMarker, XMEpisodeMarker]
    ) -> bool:
        """
        Processes `archives` to splice out an
        instance of `XMMarker` if it exists"""

        if (
            self.processed_folder is None
            or self._channel is None
            or self._state.db is None
        ):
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

    def _process_cuts(
        self,
        archives: Dict[str, str],
        cuts: Union[List[XMCutMarker], List[XMEpisodeMarker]],
    ) -> int:
        """
        Processes `archives` to splice out any
        instance of `XMMarker` if it exists"""

        if self._state.live is None or self._state.db is None:
            return 0

        processed = 0
        failures = self._splice_failures()
        for cut in cuts:
            # `duration` is a timedelta, which never compares equal to
            # the float 0.0; only a zero timedelta matches here
            if cut.duration == timedelta(seconds=0):
                continue

            if failures is not None and cut.guid in failures:
                # a head-less cut was already warned and persisted: the
                # scan keeps skipping it without another word
                continue

            db_item: Union[DBSong, DBEpisode, None] = None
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

            title: Optional[str] = None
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
                if isinstance(cut, XMEpisodeMarker):
                    self._check_episode_exposed(cut, title)
        return processed

    def _check_episode_exposed(self, cut: XMEpisodeMarker, title: str) -> None:
        """
        Logs whether SXM's shows API already lists a freshly spliced live
        show, to learn whether episodes can be ripped from the API instead
        of spliced from the live stream.

        An episode is matched on its title and show name plus an air-time
        window around the cut: the API assigns an episode its own GUID,
        unrelated to the live marker's, and a rebroadcast reuses the
        original airing's entry.

        The check goes through the running local proxy's existing
        `GET /api/episodes/` search route, which owns the SXM client, so no
        credentials are needed here. Instrumentation only: every failure is
        logged and swallowed so a flaky check can never interrupt the splice
        loop.
        """

        if self._server_url is None:
            return

        show = cut.episode.show.title or cut.episode.title
        try:
            response = httpx.get(
                f"{self._server_url}/api/episodes/",
                params={"q": show},
                timeout=EXPOSURE_TIMEOUT,
            )
        except Exception:
            self._log.warning(
                f'shows API exposure check failed for "{title}" ({cut.guid})',
                exc_info=True,
            )
            return

        if response.status_code != 200:
            self._log.warning(
                f'shows API exposure: check failed for "{title}" '
                f"({cut.guid}), HTTP {response.status_code}"
            )
            return

        try:
            items = response.json()
            if not isinstance(items, list):
                raise TypeError(type(items))
        except (AttributeError, TypeError, ValueError):
            self._log.warning(
                f'shows API exposure: check failed for "{title}" '
                f"({cut.guid}), HTTP {response.status_code}"
            )
            return

        wanted_title = cut.episode.title.strip().casefold()
        wanted_show = cut.episode.show.title.strip().casefold()

        for item in items:
            if not isinstance(item, dict):
                continue
            api_title = item.get("title")
            api_show = item.get("show")
            if not isinstance(api_title, str) or not isinstance(api_show, str):
                continue
            if api_title.strip().casefold() != wanted_title:
                continue
            if wanted_show and api_show.strip().casefold() != wanted_show:
                continue
            aired_at_ms = item.get("aired_at_ms")
            if not isinstance(aired_at_ms, (int, float)) or isinstance(
                aired_at_ms, bool
            ):
                continue
            aired = datetime.fromtimestamp(aired_at_ms / 1000, timezone.utc)
            if abs(aired - cut.time) > EXPOSURE_AIR_WINDOW:
                continue
            self._log.info(f'shows API exposure: exposed "{title}" ({cut.guid})')
            return

        delay = int((datetime.now(timezone.utc) - cut.time).total_seconds())
        self._log.info(
            f'shows API exposure: not listed yet "{title}" ({cut.guid}), '
            f"aired {delay}s ago"
        )
