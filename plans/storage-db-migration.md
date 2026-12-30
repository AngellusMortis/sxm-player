# Storage DB Migration Plan

Migrate the song/show lookup to using `FileSystemStorageBackend`: the path stored in the database becomes the key for the storage backend. No column rename is necessary — `file_path` keeps its name and now holds a logical key instead of a path relative to `processed/`.

After the migration lands, `sxm db rebase` can be cleaned up and removed: a persistent migration detects the old pre-storage-backend format (absolute paths, or paths not yet keys) and migrates it automatically, making absolute paths relative keys.

## Goals

1. **The database stores keys.** `DBSong.file_path` and `DBEpisode.file_path` hold a `StorageBackend` key (e.g. `octane/songs/<Artist>/<Album>/<Title>.<guid>.m4a`) — the same string a `StorageBackend` consumer passes to `read_bytes` / `open` / `stat` / `exists`. No column rename; `file_path` stays.
2. **Lookups go through `FileSystemStorageBackend`.** The processor's splice writes the file through the backend (or records the key it wrote), and every existence check in `db.py` (`init_db` cleanup, `search_db`) resolves via the backend instead of `Path.exists()`.
3. **`sxm db rebase` is removed.** `rebase_db_paths` and the `rebase` command in `db_cli.py` go away, along with their tests and docs.
4. **A persistent, automatic migration.** On every `init_db` open, rows whose `file_path` is absolute (or otherwise not a valid storage key) are converted to relative keys — idempotently, like the existing `raw/` migration — so a database written before this change keeps working with no manual step.
5. **No behavior change for fresh installs.** New splices write keys directly; the migration is a no-op on an empty or already-migrated database.

## Non-Goals

- Renaming `file_path` to `key` (deliberately not — see Goals 1).
- Changing the key layout: keys keep the current `<channel>/songs|shows/…` structure (and the `raw/` prefix if `plans/raw-property.md` lands first).
- Migrating `merge_db`'s file movement to the backend (it keeps `shutil.move` and the `_source_relative_path` heuristic; only the `file_path` it writes becomes a key — see Design).
- Making `sxm db search` output change shape beyond the `path`/`exists` fields (see Design).
- Async-ifying `db.py`: `init_db`, `search_db`, `merge_db` stay sync; the async backend is driven from sync code with a small helper (see Design).

## Design

### The Key

`ProcessorWorker._db_item_for_cut` already computes `os.path.relpath(path, self.processed_folder)` — that string _is_ the key. The change is only in how the file is written and how rows are resolved:

- `_splice_cut` writes the spliced file through `FileSystemStorageBackend` (a `FileSystemClient` rooted at `processed_folder`) instead of a bare `Path` splice, or keeps the splice but records `db_path` as the key and moves the result into the backend root. The file's on-disk location does not change — only the lookup path does.
- `init_db`'s missing-file cleanup checks `backend.exists(key)` instead of `(db_folder / file_path).exists()`.
- `search_db` resolves `result["path"]` via the backend's `stat` and sets `exists` from `backend.exists(key)`.

The backend is async, so `db.py` gets a tiny sync bridge:

```python
def _run(coro):  # asyncio.run, or a cached loop
    return asyncio.run(coro)
```

Decide in implementation whether `asyncio.run` per call is acceptable or a module-level loop is needed (the processor already runs in a worker process; `init_db` is called once per process).

### The Migration

Run on **every** `init_db` call (after `_add_missing_columns`, before cleanup), mirroring `_migrate_to_raw`:

1. **Detect:** a row is pre-storage-backend if its `file_path` is absolute (`Path(file_path).is_absolute()`) or fails the storage key validation (contains `..`, a leading `/`, or a `.meta` suffix — reuse `FileSystemClient._validate_key`).
2. **Convert:** an absolute path becomes the suffix after the last `processed` component (the same heuristic `_source_relative_path` already uses), else `os.path.relpath(path, base_folder)`; relative but invalid paths are left alone (cleanup deletes the row if its file is missing, as today). Write the new `file_path` and commit.
3. **Idempotency:** a row whose `file_path` is already a valid key is untouched, so a second `init_db` is a no-op. A row whose file was moved but whose row was not updated (crash mid-migration) heals on the next open by re-deriving the key from the absolute path.

`reset=True` clears the tables first, so the migration sees an empty database and no-ops. The migration is logged at WARNING with the row count, like `_add_missing_columns`.

### `merge_db`

`_source_relative_path` already produces a relative path; after this change it produces a key. `merge_db` keeps moving files with `shutil.move` but writes `file_path=str(dest_relative)` (a key, since `dest_relative` is already tree-relative). Its `init_db` calls trigger the migration on the source database first, so absolute source paths are keys by the time rows are read.

### `sxm db` CLI

- Remove the `rebase` command from `db_cli.py` and `rebase_db_paths` from `db.py`.
- `search` keeps its shape: `file_path` is now the key, `path` is the backend-resolved absolute path, `exists` comes from the backend.
- `reset` and `merge` are unchanged.

## Files to Touch

- `src/sxm/player/db.py` — `_migrate_to_storage_keys` + call in `init_db`; cleanup and `search_db` via the backend; delete `rebase_db_paths`.
- `src/sxm/player/workers/processor.py` — `_splice_cut` writes via the backend (or records the key); `_db_item_for_cut` keeps `relpath` as the key.
- `src/sxm/player/db_cli.py` — remove the `rebase` command.
- `src/sxm/api/storage/__init__.py` (or a small helper in `db.py`) — a `get_processed_storage_backend(processed_folder)` factory, since the backend root is `processed/` itself, not the storage root.
- `docs/player/usage.md` — Song Database section: drop `rebase` from the `sxm db` list; note `file_path` is a storage key.
- `docs/player/architecture/processor-worker.md` — splices write through `FileSystemStorageBackend`; the row stores the key.
- Tests (see below).

## Tests

- `tests/player/test_db.py`:
    - `init_db` on a database seeded with an absolute `file_path` rewrites it to the key after the last `processed` component, and a second `init_db` is a no-op.
    - `init_db` cleanup deletes rows whose key does not exist in the backend.
    - `search_db` reports `exists` correctly for keys present/absent.
    - Remove the `rebase_db_paths` tests.
- `tests/player/test_processor.py`: a spliced cut stores a key that `FileSystemStorageBackend.exists` resolves.
- `tests/player/test_db_cli.py`: `sxm db rebase` is gone; `search` still works.

## Phased Implementation

1. **Keys:** processor writes through the backend; `init_db` cleanup and `search_db` resolve via `exists`/`stat`. Tests for key round-trips.
2. **Migration:** `_migrate_to_storage_keys` in `init_db`; absolute and invalid keys converted, idempotent. Tests for absolute paths and re-open.
3. **Cleanup:** remove `rebase_db_paths` and the `rebase` command; docs updated; full lint/test pass.

## Risks / Open Questions

- **Sync vs. async:** `db.py` is sync and the backend is async; the bridge (`asyncio.run` per call vs. a shared loop) is the main implementation choice. Decide in phase 1.
- **Key validation vs. legacy paths:** a legacy relative path like `octane/songs/...` is already a valid key, so detection only fires on absolute or invalid values — the migration cannot distinguish "relative path" from "key", which is fine since they are the same string.
- **`processed` heuristic:** an absolute path with no `processed` component falls back to `relpath` against `base_folder`; a path under a _different_ old root (the case `rebase` handled) falls back to stripping the leading `/` — decide in phase 2 whether that fallback is worth keeping or whether `relpath` alone suffices.
- **Ordering with `raw/`:** if `plans/raw-property.md` lands first, the migration must run after it (or absorb the `raw/` prefix check); settle in phase 2.
