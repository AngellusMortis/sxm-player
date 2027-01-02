"""Database operations for the song database (`processed/songs.db`)."""

from __future__ import annotations

import asyncio
import logging
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import MetaData, create_engine, event, inspect, text
from sqlalchemy import or_ as sql_or
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from sxm.api.clients.filesystem import _validate_key
from sxm.api.storage import StorageBackend, get_processed_storage_backend
from sxm.api.storage.file import FileSystemStorageBackend
from sxm.player.db_models import DBEpisode, DBSong

if TYPE_CHECKING:
    from collections.abc import Coroutine

    from sqlalchemy.engine import Engine
    from sqlalchemy.engine.interfaces import DBAPIConnection
    from sqlalchemy.orm.session import Session
    from sqlalchemy.sql.elements import ColumnElement

# sqlite files that make up the song database alongside songs.db; they
# must be removed together when the database is reset
SQLITE_DB_SUFFIXES = ("", "-wal", "-shm")
# seconds sqlite waits for a competing writer before failing the commit;
# each processor owns its own process-local connection
SQLITE_CONNECT_TIMEOUT = 10.0

logger = logging.getLogger("sxm.player.db")


def _run[T](coro: Coroutine[Any, Any, T]) -> T:
    """Drive an async backend call from sync code."""
    return asyncio.run(coro)


async def _all_missing(
    backend: StorageBackend,
    songs: list[DBSong],
    shows: list[DBEpisode],
) -> set[str]:
    """
    Return the file paths whose backing file no longer exists.

    Checks every path concurrently in one event loop; per-row loops cost
    seconds of startup on a populated database.
    """
    keys = [cast("str", song.file_path) for song in songs] + [
        cast("str", show.file_path) for show in shows
    ]
    results = await asyncio.gather(*(backend.exists(key) for key in keys))
    return {key for key, exists in zip(keys, results, strict=True) if not exists}


def _add_missing_columns(db_engine: Engine, metadata: MetaData) -> None:
    """
    Add columns an older database file predates.

    ``create_all`` only creates missing tables, so a database from before a
    column was added keeps its old shape and the first ORM query against the
    new column fails. Columns added this way must be nullable (or carry a
    server default), which matches every column added since the first
    release.
    """
    inspector = inspect(db_engine)

    preparer = db_engine.dialect.identifier_preparer

    for table in metadata.sorted_tables:
        if not inspector.has_table(table.name):
            continue

        existing = {column["name"] for column in inspector.get_columns(table.name)}

        for column in table.columns:
            if column.name in existing:
                continue

            if column.nullable is False and column.server_default is None:
                msg = (
                    f"cannot add non-null column {table.name}.{column.name} "
                    "without a server default"
                )
                raise ValueError(msg)

            type_sql = column.type.compile(db_engine.dialect)
            with db_engine.begin() as connection:
                connection.execute(
                    text(
                        f"ALTER TABLE {preparer.format_table(table)} "
                        f"ADD COLUMN {preparer.format_column(column)} {type_sql}"
                    )
                )
            logger.warning(
                "added missing database column: %s.%s", table.name, column.name
            )


def _migrate_to_storage_keys(db_session: Session, base_folder: str) -> None:
    """Rewrite pre-storage-backend `file_path` values to storage keys."""
    migrated = 0
    for model in (DBSong, DBEpisode):
        for row in db_session.query(model).all():
            path = cast("str", row.file_path)
            if not Path(path).is_absolute():
                try:
                    _validate_key(path)
                except ValueError:
                    continue
                continue
            parts = Path(path).parts
            new_key: str | None = None
            for index in range(len(parts) - 1, -1, -1):
                if parts[index] == "processed" and index + 1 < len(parts):
                    new_key = "/".join(parts[index + 1 :])
                    break
            if new_key is None:
                try:
                    new_key = (
                        Path(path).relative_to(Path(base_folder).resolve()).as_posix()
                    )
                except ValueError:
                    new_key = "/".join(parts[1:])
            try:
                _validate_key(new_key)
            except ValueError:
                continue
            if new_key != path:
                row.file_path = new_key  # type: ignore[ty:invalid-assignment]
                migrated += 1
    if migrated > 0:
        db_session.commit()
        logger.warning("migrated file paths to storage keys: %s", migrated)


def init_db(
    base_folder: str,
    *,
    cleanup: bool | None = True,
    reset: bool | None = False,
) -> Session:
    """Initialize song database connection."""
    from sxm.player.db_models import Base  # noqa: PLC0415

    Path(base_folder).mkdir(exist_ok=True, parents=True)

    song_db = Path(base_folder) / "songs.db"

    if reset is True and Path(song_db).exists():
        logger.info("Reseting database...")
        for suffix in SQLITE_DB_SUFFIXES:
            Path(f"{song_db}{suffix}").unlink(missing_ok=True)

    db_engine = create_engine(
        f"sqlite:///{song_db}",
        # NullPool matches Home Assistant's file-backed sqlite setup: no
        # connection is shared across threads, each checkout opens fresh
        poolclass=NullPool,
        connect_args={"timeout": SQLITE_CONNECT_TIMEOUT},
    )

    @event.listens_for(db_engine, "connect")
    def _tune_sqlite_connection(
        dbapi_connection: DBAPIConnection, _record: object
    ) -> None:
        # per-connection pragmas, mirroring Home Assistant's sqlite dialect
        # setup: WAL lets readers proceed during a writer's commit, NORMAL
        # keeps commits durable across process death without an fsync storm,
        # and the 16MB page cache covers the processor's catalog scans
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA cache_size=-16384")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()

    Base.metadata.create_all(db_engine)
    _add_missing_columns(db_engine, Base.metadata)
    db_session = sessionmaker(bind=db_engine)()
    _migrate_to_storage_keys(db_session, base_folder)

    if cleanup is True:
        removed = 0
        backend = get_processed_storage_backend(base_folder)
        songs = db_session.query(DBSong).all()
        shows = db_session.query(DBEpisode).all()
        # check every row's file in one event loop; running one loop per
        # row costs seconds of startup on a populated database
        missing = _run(_all_missing(backend, songs, shows))
        for song in songs:
            if song.file_path in missing:
                removed += 1
                db_session.delete(song)

        for show in shows:
            if show.file_path in missing:
                removed += 1
                db_session.delete(show)

        if removed > 0:
            logger.warning("deleted missing songs/shows: %s", removed)
            db_session.commit()

    logger.info("Database initialized")
    return db_session


def _close_session(db_session: Session) -> None:
    """Close a session and dispose its engine."""
    db_session.close()
    # cast: get_bind also allows a Connection, but init_db always binds an
    # engine and only the engine has dispose()
    cast("Engine", db_session.get_bind()).dispose()


def prepare_db(processed_folder: str, *, reset: bool = False) -> None:
    """
    Run once-per-run song database housekeeping.

    Spawning processors run this reset and missing-file cleanup once, in the
    parent, before any worker opens its own connection; a worker running it
    per-process would unlink songs.db underneath another process's open
    connection.
    """
    db_session = init_db(processed_folder, cleanup=True, reset=reset)
    _close_session(db_session)


def reset_db(processed_folder: str) -> None:
    """Drop the song database and recreate its schema, leaving audio files."""
    db_session = init_db(processed_folder, cleanup=False, reset=True)
    _close_session(db_session)


def search_db(
    processed_folder: str,
    query: str,
    *,
    channel: str | None = None,
    kind: str = "all",
    limit: int = 20,
) -> list[dict[str, Any]]:
    """
    Search the song database for a song or show by text.

    Matches ``query`` case-insensitively against title, artist, album, or
    show, or exactly against guid, across both tables. Results are newest
    first and carry a resolved absolute path plus whether the file exists.
    Raises ``FileNotFoundError`` when no ``songs.db`` exists yet.
    """
    if not (Path(processed_folder) / "songs.db").exists():
        msg = f"no song database at {Path(processed_folder) / 'songs.db'}"
        raise FileNotFoundError(msg)

    # escape LIKE wildcards so they stay literal in the query
    pattern = (
        "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    )

    db_session = init_db(processed_folder, cleanup=False)
    results: list[dict[str, Any]] = []

    def _matches(
        columns: list[ColumnElement[bool]], guid_column: ColumnElement[bool]
    ) -> ColumnElement[bool]:
        return sql_or(
            *[column.ilike(pattern, escape="\\") for column in columns],
            guid_column == query,
        )

    if kind in ("all", "song"):
        song_query = db_session.query(DBSong).filter(
            _matches([DBSong.title, DBSong.artist, DBSong.album], DBSong.guid)
        )
        if channel is not None:
            song_query = song_query.filter(DBSong.channel == channel)
        results.extend(
            {
                "kind": "song",
                "guid": cast("str", song.guid),
                "title": cast("str", song.title),
                "artist": cast("str", song.artist),
                "album": cast("str | None", song.album),
                "channel": cast("str", song.channel),
                "air_time": song.air_time,
                "file_path": cast("str", song.file_path),
            }
            for song in song_query.all()
        )

    if kind in ("all", "episode"):
        episode_query = db_session.query(DBEpisode).filter(
            _matches([DBEpisode.title, DBEpisode.show], DBEpisode.guid)
        )
        if channel is not None:
            episode_query = episode_query.filter(DBEpisode.channel == channel)
        results.extend(
            {
                "kind": "episode",
                "guid": cast("str", episode.guid),
                "title": cast("str", episode.title),
                "show": cast("str | None", episode.show),
                "channel": cast("str", episode.channel),
                "air_time": episode.air_time,
                "file_path": cast("str", episode.file_path),
            }
            for episode in episode_query.all()
        )

    _close_session(db_session)

    def _sort_key(result: dict[str, Any]) -> datetime:
        air_time = cast("datetime | None", result["air_time"])
        return air_time or datetime.min.replace(tzinfo=UTC)

    results.sort(key=_sort_key, reverse=True)

    backend = get_processed_storage_backend(processed_folder)
    for result in results:
        # only filesystem backends resolve keys to absolute paths; other
        # backends report the key itself
        if isinstance(backend, FileSystemStorageBackend):
            result["path"] = str(backend.client.path_for(result["file_path"]))
        else:
            result["path"] = result["file_path"]
        result["exists"] = _run(backend.exists(result["file_path"]))

    return results[:limit]


@dataclass(frozen=True)
class MergeResult:
    """Counts for a `merge_db` run."""

    moved: int
    duplicates: int
    dropped: int


def _source_relative_path(file_path: str, source_folder: Path) -> Path:
    """
    Resolve a stored `file_path` to a path relative to the source database.

    Relative paths already resolve against the source folder. Absolute
    paths are assumed to predate the relative-path convention: the suffix
    after the last `processed` component is the tree-relative path, else
    the path relativizes against the source folder, else the leading `/`
    is stripped.
    """
    if not Path(file_path).is_absolute():
        return Path(file_path)

    parts = Path(file_path).parts
    for index in range(len(parts) - 1, -1, -1):
        if parts[index] == "processed":
            if index + 1 < len(parts):
                return Path(*parts[index + 1 :])
            return Path(parts[-1])

    try:
        return Path(file_path).relative_to(source_folder)
    except ValueError:
        return Path(*parts[1:])


def _disambiguate(relative_path: Path, guid: str) -> Path:
    """Insert `.<guid>` before the extension so two rows can share a name."""
    return relative_path.with_name(f"{relative_path.stem}.{guid}{relative_path.suffix}")


def merge_db(destination_folder: str, source_db: Path) -> MergeResult:
    """
    Merge another `songs.db` into the destination database.

    Every source row's file moves into the destination tree at the same
    relative path, then the row is inserted with its path rewritten
    relative to the destination. Rows whose guid is already present are
    skipped, rows whose file is missing are dropped, and inserted rows
    are deleted from the source database so re-running is a no-op.
    """
    source_folder = source_db.parent
    source_session = init_db(str(source_folder), cleanup=False)
    dest_session = init_db(destination_folder, cleanup=False)

    moved = 0
    duplicates = 0
    dropped = 0
    inserted: list[tuple[type[DBSong | DBEpisode], str]] = []

    for model in (DBSong, DBEpisode):
        rows = source_session.query(model).order_by(model.air_time.asc()).all()
        for row in rows:
            guid = cast("str", row.guid)
            relative_path = _source_relative_path(
                cast("str", row.file_path), source_folder
            )
            source_file = source_folder / relative_path

            if not source_file.exists():
                dropped += 1
                continue

            if dest_session.query(model).filter_by(guid=guid).one_or_none() is not None:
                duplicates += 1
                continue

            dest_relative = relative_path
            dest_file = Path(destination_folder) / dest_relative
            if dest_file.exists() and dest_file.resolve() != source_file.resolve():
                dest_relative = _disambiguate(relative_path, guid)
                dest_file = Path(destination_folder) / dest_relative

            dest_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source_file), str(dest_file))

            dest_session.add(
                model(
                    guid=guid,
                    title=cast("str", row.title),
                    air_time=row.air_time,
                    channel=cast("str", row.channel),
                    file_path=str(dest_relative),
                    image_url=cast("str | None", row.image_url),
                    **(
                        {
                            "artist": cast("str", row.artist),
                            "album": cast("str | None", row.album),
                        }
                        if model is DBSong
                        else {"show": cast("str | None", row.show)}
                    ),
                )
            )
            inserted.append((model, guid))
            moved += 1

    dest_session.commit()
    for model, guid in inserted:
        source_session.query(model).filter_by(guid=guid).delete()
    source_session.commit()

    _close_session(source_session)
    _close_session(dest_session)
    return MergeResult(moved=moved, duplicates=duplicates, dropped=dropped)
