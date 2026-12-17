import os
import pathlib
from datetime import timedelta
from time import monotonic
from typing import ClassVar, Dict, List, Optional, Union

from sxm.models import XMCutMarker, XMEpisodeMarker, XMSong

from sxm_player.models import DBEpisode, DBSong
from sxm_player.utils import (
    from_fs_datetime,
    get_art_thumb_url,
    get_files,
    path_uri,
    probe_duration,
    splice_file,
)
from sxm_player.workers.archiver import ARCHIVE_CHUNK
from sxm_player.workers.base import HLSLoopedWorker

__all__ = ["ProcessorWorker"]

MAX_DUPLICATE_COUNT = 3
CUT_PADDING = timedelta(seconds=20)
# a stream-file splice pads each side of the cut: the anchor maps the file's
# position 0 to radio time only approximately (ffmpeg startup latency is
# absorbed in phi), so over-capture a few seconds rather than clip a song
STREAM_SPLICE_GUARD = timedelta(seconds=10)


class ProcessorWorker(HLSLoopedWorker):
    """Runs song/show processor"""

    NAME = "processor"

    channel_id: Optional[str] = None

    # probed durations of archive chunks, keyed by path: a chunk file is
    # immutable once written, so one probe serves the worker's lifetime
    _archive_durations: ClassVar[Dict[str, Optional[float]]] = {}

    _delay: float = ARCHIVE_CHUNK.total_seconds()

    def __init__(
        self,
        processed_folder: str,
        archive_folder: str,
        *args,
        channel_id: Optional[str] = None,
        stream_folder: Optional[str] = None,
        export_mp3: bool = False,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)

        self.processed_folder = processed_folder
        self.archive_folder = archive_folder
        # a channel-scoped processor splices one channel's archive; None
        # keeps the shared behavior of following whatever the state says
        self.channel_id = channel_id
        self.stream_folder = stream_folder
        self.export_mp3 = export_mp3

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

    def _stream_file(self) -> Optional[str]:
        """The channel's continuous stream file, if there is one."""

        if self.stream_folder is None:
            return None
        ext = "mp3" if self.export_mp3 else "aac"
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
            .strip()
        )

    def _archive_duration(self, archive_file: str) -> Optional[float]:
        """A chunk's real play time, or None when it cannot be measured."""

        if archive_file not in self._archive_durations:
            self._archive_durations[archive_file] = probe_duration(archive_file)
        return self._archive_durations[archive_file]

    def _resolve_splice(
        self, archives: Dict[str, str], cut: Union[XMCutMarker, XMEpisodeMarker]
    ) -> Optional[tuple]:
        """
        Picks the media source and splice window for a cut.

        Returns `(source, start_seconds, end_seconds, out_ext)` or `None`
        when the cut cannot be spliced yet (media not on disk) or no
        archive chunk covers it.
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
            cut_epoch = cut.time.timestamp()
            guard = STREAM_SPLICE_GUARD.total_seconds()
            p_start = cut_epoch - phi - guard
            p_end = p_start + cut.duration.total_seconds() + 2 * guard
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
                out_ext = "mp3" if self.export_mp3 else "m4a"
                return (stream_file, int(p_start), int(p_end), out_ext)

        start = cut.time + CUT_PADDING
        padded_duration = cut.duration + CUT_PADDING
        end = start + padded_duration

        for archive_key, archive_file in archives.items():
            archive_start, archive_end = [
                from_fs_datetime(i) for i in archive_key.split(".")
            ]

            if archive_start < start and archive_end > end:
                splice_start = start - archive_start
                splice_end = splice_start + padded_duration

                # a chunk's name can promise more media than it holds (a
                # recorder restart rewrote its source stream), so the
                # splice window is checked against the measured media:
                # past the real end there is nothing to take, and a window
                # that overruns it is trimmed to what exists
                duration = self._archive_duration(archive_file)
                if duration is None:
                    self._log.debug(
                        f"skipping unreadable archive chunk {path_uri(archive_file)}"
                    )
                    continue
                if splice_start.total_seconds() >= duration:
                    self._log.debug(
                        f"{self._channel}: cut is past the real end of "
                        f"{path_uri(archive_file)}, skipping"
                    )
                    continue
                if (
                    duration - splice_start.total_seconds()
                    < cut.duration.total_seconds()
                ):
                    self._log.debug(
                        f"{self._channel}: cut does not fit before the real "
                        f"end of {path_uri(archive_file)}, skipping"
                    )
                    continue
                if splice_end.total_seconds() > duration:
                    self._log.debug(
                        f"{self._channel}: trimming splice window to the "
                        f"real end of {path_uri(archive_file)}"
                    )
                    splice_end = timedelta(seconds=duration)

                # the output keeps the archive chunk's container: a legacy
                # mp3 chunk splices to mp3, an m4a chunk to m4a
                out_ext = "mp3" if archive_file.endswith(".mp3") else "m4a"
                return (
                    archive_file,
                    int(splice_start.total_seconds()),
                    int(splice_end.total_seconds()),
                    out_ext,
                )

        return None

    def _splice_cut(
        self,
        cut: Union[XMCutMarker, XMEpisodeMarker],
        source: str,
        splice_start_seconds: int,
        splice_end_seconds: int,
        out_ext: str,
    ) -> Optional[tuple]:
        """
        Splices a cut out of `source` and builds its DB row.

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
            self._log.debug(
                f"Splice song: (Song: {cut.time}, {cut.duration}), "
                f"(Source: {path_uri(source)}, {splice_start_seconds}, "
                f"{splice_end_seconds})"
            )
            path = splice_file(
                source,
                path,
                splice_start_seconds,
                splice_end_seconds,
            )

        if path is None or pathlib.Path(path).stat().st_size < 1000:
            if path is not None:
                self._log.error(
                    f"spliced file too small, deleting {path_uri(path)}: "
                    f"{path_uri(source)}"
                )
                pathlib.Path(path).unlink()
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

        source, splice_start_seconds, splice_end_seconds, out_ext = splice
        self._log.debug(f"found source {path_uri(source)}")

        built = self._splice_cut(
            cut, source, splice_start_seconds, splice_end_seconds, out_ext
        )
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
        for cut in cuts:
            # `duration` is a timedelta, which never compares equal to
            # the float 0.0; only a zero timedelta matches here
            if cut.duration == timedelta(seconds=0):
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
        return processed
