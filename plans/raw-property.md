# Raw Property Plan

Add a `raw` flag to songs and shows, move every existing processed file under a `raw/` folder, and migrate existing databases and files in place. `raw` means "this file is a straight splice from the archive — untrimmed, unprocessed." It is the foundation for future post-processing (e.g. smart-trim, `plans/smart-trim.md`) that will write non-raw variants beside the raw originals and flip the flag.

## Goals

1. **`raw` on every row**: a `raw` boolean on both `DBSong` and `DBEpisode`, defaulting to `True` for everything the processor splices today.
2. **New layout**: everything under `processed/` moves one level deeper — `processed/raw/<channel>/songs/…` and `processed/raw/<channel>/shows/…`. `processed/songs.db` stays where it is (it is the catalog, not a spliced file). All other structure, filenames, and relative-path storage are unchanged.
3. **One-shot migration**: existing `songs.db` files gain the column with `raw = True` for all rows, and every row's file is moved into `raw/` with its `file_path` rewritten — in one pass, automatically, the next time the database is opened.
4. **Backwards compatible**: `sxm db` (`search`, `merge`, `rebase`, `reset`) and the processor keep working; the migration is idempotent (re-running it moves nothing and sets nothing).

## Non-Goals

- Non-raw processing itself (trimming, tagging, transcoding) — this plan only creates the flag and the layout; nothing writes a non-raw file yet.
- A `raw` filter in `sxm db search` or the pydantic `Song`/`Episode` models beyond the field existing (see Files to Touch — the field is added; filtering is a follow-up).
- Changing `file_path` storage: rows store `StorageBackend` keys relative to `processed/` (now starting with `raw/…`), resolved through `get_processed_storage_backend()` (which respects `SXM_STORAGE_BACKEND`).
- Migrating `archive/` chunks, `streams/`, or `.splice_failures.json` — only `processed/` audio files move.

## Design

### The `raw` Column

Add to both tables in `src/sxm/player/models.py`:

```python
raw = Column(Boolean, nullable=False, server_default="1")
```

`server_default="1"` matters: `_add_missing_columns` in `src/sxm/player/db.py` only adds a column when it is nullable or has a server default — a non-null `raw` without a default raises there. With the default, existing rows read back as `raw = True` immediately after the `ALTER TABLE`, before any migration code runs.

The pydantic models (`Song`, `Episode`) gain `raw: bool = True` — `from_attributes=True` already maps the ORM row onto them, and the default keeps `Song(...)` / `Episode(...)` call sites (tests, `sxm db` output) source-compatible.

### New File Layout

`ProcessorWorker._splice_cut` builds `folder` from `self.processed_folder / channel` — insert one segment: `self.processed_folder / "raw" / channel`. Everything below (`songs/<Artist>/<Album>/…`, `shows/<Show>/…`) is unchanged, and `db_path` (the `os.path.relpath` stored in the row) naturally becomes `raw/<channel>/…`. New splices are therefore raw by construction, and `_process_cut` sets `raw=True` explicitly on both `DBSong(...)` and `DBEpisode(...)` so the intent is visible rather than inherited from the default.

### The Migration

Runs inside `init_db` (in `src/sxm/player/db.py`), right after `Base.metadata.create_all` + `_add_missing_columns`, and before the missing-file cleanup — order matters, because cleanup deletes rows whose files no longer resolve, and a row still pointing at the old path would be deleted before its file could move.

A new helper, `_migrate_to_raw(db_engine, base_folder)`:

1. **Column**: `_add_missing_columns` already added `raw` with `server_default="1"`; the helper backfills nothing — the default makes every pre-existing row `raw = True`. (Rows created after the migration default to `True` too, which is correct: they are raw splices.)
2. **Files**: for each row in `DBSong` and `DBEpisode`, if its `file_path` does **not** start with `raw/`, move `base_folder / file_path` to `base_folder / "raw" / file_path` (creating parent dirs, `shutil.move`), then rewrite `file_path` to `raw/<old path>`. A row whose file is missing is left alone — cleanup (already running after this) deletes the row as before, and the migration must not raise on it.
3. **Idempotency**: the `raw/` prefix check makes a second run a no-op. A partially-migrated database (crash between file move and row update) heals on the next open: the row still points at the old path, the old path no longer exists, so step 2 skips it — but the row's file now lives under `raw/`. To heal that case, the helper also tries `base_folder / "raw" / file_path` when the old path is missing: if that exists, just rewrite the row (no move). This keeps the invariant "every row's file lives under `raw/`" true after any single `init_db`.

Run it on **every** `init_db` call (not just `prepare_db`): `init_db` is the single choke point — `prepare_db`, `reset_db`, `rebase_db_paths`, `search_db`, `merge_db`, and `PlayerState.db` all funnel through it, so the migration happens once for a fresh install (no rows, no-op) and once for an existing database on first open. `reset=True` clears the tables first, so the migration sees an empty database and no-ops.

**Locking**: `init_db` is already run once in the parent (`prepare_db`) before workers open their own connections, and workers pass `cleanup=False` — the migration inherits that safety. Workers still call `init_db` individually, so the migration must be cheap when already done: the `raw/` prefix check means a migrated database costs two table scans and zero file I/O.

### `merge_db` And `rebase_db_paths`

Both rewrite `file_path` and move files; they inherit the new layout for free once the migration has run (their `init_db` calls trigger it). `merge_db`'s `_source_relative_path` already handles both relative and absolute paths, and a source database migrated by its own `init_db` carries `raw/…` paths, so merged files land under `raw/` in the destination. No changes to either function beyond what the `raw` column adds (see below).

## Files to Touch

- `src/sxm/player/models.py` — `raw` column on `DBSong` and `DBEpisode`; `raw: bool = True` on `Song` and `Episode`.
- `src/sxm/player/db.py` — `_migrate_to_raw` helper + call in `init_db` (after `_add_missing_columns`, before cleanup); `merge_db` row construction passes `raw=True` explicitly (and copies `row.raw` when the source has it — decide in implementation: copy, since a merged source may be non-raw in the future; default `True` keeps it safe today).
- `src/sxm/player/workers/processor.py` — `_splice_cut` root becomes `processed_folder / "raw" / channel`; `raw=True` on both row constructors.
- `docs/player/usage.md` — the processed-folder tree gains a `raw` level; note `raw` and what it means.
- `docs/player/architecture/processor-worker.md` — layout lines and the mermaid `OUT` node gain `raw/`.
- Tests (see below).

## Tests

All runs go through `./.bin/test.sh`, plus `ruff check .`, `ruff format --check .`, `ty check --error-on-warning`. Suite style: module-level `test_<what>[_<case>]`, annotated, `-> None`, one-line docstrings, `<name>_fixture`.

- `tests/player/test_db.py` — seed a pre-migration database (create `songs.db` with the old schema via a hand-built `MetaData`, insert rows with `raw`-less columns and files at the old paths), then `init_db`:
    - rows gain `raw = True` and `file_path` prefixed with `raw/`;
    - files physically moved under `raw/`, old paths gone;
    - second `init_db` moves nothing and changes nothing;
    - a row whose file is missing is not moved, not rewritten, and cleanup still deletes it;
    - a row whose file already lives under `raw/` but whose `file_path` lacks the prefix gets its row rewritten only;
    - fresh install (`init_db` on an empty folder) creates the column and no-ops.
- `tests/player/test_processor.py` — a splice lands at `processed/raw/<channel>/songs/…` (or `shows/…`) and the row has `raw=True` and a `raw/…` `file_path`. Update the existing `relpath` assertions that pin the old layout.
- `tests/player/test_models.py` — `Song` / `Episode` default `raw` to `True`; `from_attributes` picks it up from a `DBSong` / `DBEpisode` row.

## Phased Implementation

1. **Schema + processor**: `raw` column and pydantic fields; `_splice_cut` root and row constructors. Processor tests.
2. **Migration**: `_migrate_to_raw` in `init_db`; `merge_db` raw passthrough. `test_db.py` migration tests.
3. **Docs**: `docs/player/usage.md` tree + `docs/player/architecture/processor-worker.md`; full lint/test pass.

## Risks / Open Questions

- **Crash window between move and row update**: healed by the "old path missing, `raw/` path exists" fallback (above). A crash _during_ `shutil.move` leaves either the old or the new path — both are handled (move again, or row-rewrite only).
- **`.splice_failures.json` stays put**: it lives at `processed/<channel>/` beside the audio; it is not a spliced file, so it does not move. Documented so a future reader does not expect it under `raw/`.
- **A `raw` column on a fresh install**: `create_all` builds it with the default directly; `_add_missing_columns` only fires on upgrades — both paths converge on `raw = True`.
- **Boolean storage**: sqlite has no native boolean; SQLAlchemy `Boolean` stores 0/1, and `server_default="1"` is the sqlite spelling. Confirm in implementation that the existing `Column` style (no `default=` on the ORM side) still yields the right Python value on read.
