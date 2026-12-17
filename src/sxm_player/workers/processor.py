import os
import pathlib
from datetime import timedelta
from time import monotonic
from typing import Dict, List, Optional, Union

from sxm.models import XMCutMarker, XMEpisodeMarker, XMSong

from sxm_player.models import DBEpisode, DBSong
from sxm_player.utils import (
    from_fs_datetime,
    get_art_thumb_url,
    get_files,
    splice_file,
)
from sxm_player.workers.archiver import ARCHIVE_CHUNK
from sxm_player.workers.base import HLSLoopedWorker

__all__ = ["ProcessorWorker"]

MAX_DUPLICATE_COUNT = 3
CUT_PADDING = timedelta(seconds=20)


class ProcessorWorker(HLSLoopedWorker):
    """Runs song/show processor"""

    NAME = "processor"

    channel_id: Optional[str] = None

    _delay: float = ARCHIVE_CHUNK.total_seconds()

    def __init__(
        self,
        processed_folder: str,
        archive_folder: str,
        *args,
        channel_id: Optional[str] = None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)

        self.processed_folder = processed_folder
        self.archive_folder = archive_folder
        # a channel-scoped processor splices one channel's archive; None
        # keeps the shared behavior of following whatever the state says
        self.channel_id = channel_id

        # first loop runs in 90 seconds, then every ARCHIVE_CHUNK — ~30
        # seconds after each Archiver pass, once its chunks are complete
        self._next_loop = monotonic() + 90
        self._state.processed_folder = self.processed_folder

        # force db initialization
        _ = self._state.db

        pathlib.Path(self.processed_folder).mkdir(exist_ok=True, parents=True)
        pathlib.Path(self.archive_folder).mkdir(exist_ok=True, parents=True)

        self._log.info(f"processing {self.archive_folder} into {self.processed_folder}")

    @property
    def _channel(self) -> Optional[str]:
        """Channel this processor splices: its own scope, or the shared one."""

        return self.channel_id or self._state.stream_channel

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

        archive = None
        start = cut.time + CUT_PADDING
        splice_start = timedelta(seconds=0)
        padded_duration = cut.duration + CUT_PADDING
        end = start + padded_duration
        splice_end = timedelta(seconds=0)

        for archive_key, archive_file in archives.items():
            archive_start, archive_end = [
                from_fs_datetime(i) for i in archive_key.split(".")
            ]

            if archive_start < start and archive_end > end:
                archive = archive_file
                splice_start = start - archive_start
                splice_end = splice_start + padded_duration
                break

        if archive is not None:
            self._log.debug(f"found archive {archive}")

            # the output keeps the archive chunk's container: a legacy mp3
            # chunk splices to mp3, an m4a chunk to m4a
            out_ext = "mp3" if archive.endswith(".mp3") else "m4a"

            title = None
            album_or_show = None
            album_url = None
            artist = None
            filename = None
            folder = os.path.join(self.processed_folder, self._channel)

            if isinstance(cut, XMEpisodeMarker):
                title = self._path_filter(cut.episode.title)
                album_or_show = self._path_filter(cut.episode.show.title)
                album_url = get_art_thumb_url(cut.episode.show.arts)

                filename = (
                    f"{title}.{cut.time.strftime('%Y-%m-%d-%H.%M')}."
                    f"{cut.guid}.{out_ext}"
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
                return False

            if album_or_show is not None:
                folder = os.path.join(folder, album_or_show)

            pathlib.Path(folder).mkdir(exist_ok=True, parents=True)
            path: Optional[str] = os.path.join(folder, filename)
            self._log.debug(f"{cut.duration}: {path}")
            if path is not None:
                self._log.debug(
                    f"Splice song: (Song: {start}, {end}, {cut.duration}), "
                    f"(Archive: {archive}, {splice_start}, {splice_end}"
                )
                path = splice_file(
                    archive,
                    path,
                    int(splice_start.total_seconds()),
                    int(splice_end.total_seconds()),
                )

            if path is not None:
                if pathlib.Path(path).stat().st_size < 1000:
                    self._log.error(
                        f"spliced file too small, deleting {path}: {archive}"
                    )
                    pathlib.Path(path).unlink()
                    return False

                is_song = False
                # rows store paths relative to the processed folder so the
                # catalog keeps resolving wherever the output tree lives
                db_path = os.path.relpath(path, self.processed_folder)
                if isinstance(cut, XMEpisodeMarker):
                    db_item: Union[DBSong, DBEpisode] = DBEpisode(
                        guid=cut.guid,
                        title=title,
                        show=album_or_show,
                        air_time=cut.time,
                        channel=self._channel,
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
                        channel=self._channel,
                        file_path=db_path,
                        image_url=album_url,
                    )
                else:
                    return False

                self._state.db.add(db_item)
                self._state.db.commit()
                self._log.debug(f"inserted cut {is_song}: {db_item.guid}")
                return True
        return False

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
