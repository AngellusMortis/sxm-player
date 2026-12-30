# File Storage Plan

Add a second, file-oriented backend system alongside the key/value `CacheBackend` / `SecretsBackend` pair: a `StorageBackend` ABC for reading (and writing) whole files by logical key, with a filesystem implementation. The current `FileSystemStorageBackend` key-to-file store is split into two pieces: the I/O machinery becomes a reusable `FileSystemClient`, and the filesystem `StorageBackend` implementation reuses the old name, `FileSystemStorageBackend`.

## Goals

1. **A `StorageBackend` ABC** in `src/sxm/api/storage/base.py`, async like the other two ABCs: bytes and text reads/writes, filesystem-style `ls`/`stat`/`copy`/`move`, and an `async` context-manager `open` for streaming file objects — so file access is a swappable backend, not a `pathlib` call in every caller.
2. **`FileSystemClient`** — the existing `FileSystemStorageBackend` body (key validation, `path_for`, `get_file`, `read`, `write`, `delete`, `exists`, `modified_at`, `_mkdir_parents`, `_atomic_write`) moved verbatim into a new class in `filesystem.py`. It knows nothing about cache/secrets semantics or the `StorageBackend` interface; it is a client, not a backend.
3. **Cache/secrets backends compose the client**: `FileSystemCacheBackend` and `FileSystemSecretsBackend` take a `FileSystemClient` in `__init__` and delegate all file I/O to it (composition, not inheritance). Their TTL/meta and strict/lenient logic stays put.
4. **`FileSystemStorageBackend` implements `StorageBackend`** in a new `src/sxm/api/storage/file.py`, taking a `FileSystemClient` and delegating every ABC method to it — the same client shape the cache/secrets backends use.
5. **Factory selection**: `get_storage_backend()` in `__init__.py` selects on `SXM_STORAGE_BACKEND` (`filesystem` default, the only value for now), mirroring `get_cache_backend()` / `get_secrets_backend()`; unknown values raise `ValueError`.
6. **No behavior change**: same roots, modes, atomic writes, key validation, and `aiofiles`/`asyncio.to_thread` discipline as today; `tests/test_storage.py` stays green (updated for the new constructors).

## Non-Goals

- Other `StorageBackend` implementations (S3, HTTP, …): the ABC and filesystem impl only; future backends are their own phases, like `plans/storage-backends.md`.
- Streaming/chunked reads beyond the `open` context manager, globbing, or recursive operations: `open` yields one file at a time; `ls` is one level only.
- Migrating existing `pathlib` call sites (`processor.py` state files, `command.py` config read) onto `StorageBackend` — they keep working; adopting the backend is a follow-up.
- Changing the `CacheBackend` / `SecretsBackend` ABCs, the key model, or the `plans/storage-backends.md` phases.

## Design

### `StorageBackend` ABC (`base.py`)

```python
class StorageBackend(ABC):
    # whole-file reads: bytes or text, None only when the key is missing
    @abstractmethod
    async def read_bytes(self, key: str) -> bytes | None: ...
    @abstractmethod
    async def read_text(self, key: str, *, encoding: str = "utf-8") -> str | None: ...

    # whole-file writes: atomic; failures raise
    @abstractmethod
    async def write_bytes(self, key: str, data: bytes) -> None: ...
    @abstractmethod
    async def write_text(
        self, key: str, data: str, *, encoding: str = "utf-8"
    ) -> None: ...

    # filesystem-style actions
    @abstractmethod
    async def ls(self, key: str) -> list[str]: ...  # entry names in a dir key, sorted
    @abstractmethod
    async def stat(self, key: str) -> FileStat: ...  # size/mtime/is_dir for a file key
    @abstractmethod
    async def copy(self, source_key: str, dest_key: str) -> None: ...
    @abstractmethod
    async def move(self, source_key: str, dest_key: str) -> None: ...
    @abstractmethod
    async def delete(self, key: str) -> None: ...  # missing is a no-op

    # streaming: one file at a time, async context manager
    @abstractmethod
    @asynccontextmanager
    async def open(self, key: str, mode: str = "rb") -> AsyncIterator[Any]: ...

    async def exists(self, key: str) -> bool:
        return await self.stat(key) is not None
```

Strict like `SecretsBackend`: reads return `None` only for a missing key, writes raise on I/O errors. `FileStat` is a small frozen dataclass (`size: int`, `mtime: float`, `is_dir: bool`) in `base.py` so callers never see a `pathlib`/`os.stat_result`. `ls` raises `FileNotFoundError` for a missing dir and `NotADirectoryError` for a file key; `stat` raises `FileNotFoundError` for a missing key. `open` takes `mode` in `{"rb", "r", "wb", "w", "ab", "a"}` and yields an `aiofiles` handle — the caller `await`s `read()`/`write()` on it, which is the only streaming surface (no chunked `read_bytes` generator).

The old `read`/`write` ABC methods are dropped in favor of the explicit `read_bytes`/`write_bytes` pair; the cache/secrets backends keep their own `get`/`set` names.

### `FileSystemClient` (`filesystem.py`)

The current `FileSystemStorageBackend` class, renamed, unchanged except the name: `__init__(root, *, dir_mode=0o755, file_mode=0o644)`, `path_for`, `get_file`, `read`, `write`, `delete`, `exists`, `modified_at`, `_mkdir_parents`, `_atomic_write`, and the module-level `_validate_key`. It is not an ABC implementation and is never exported as a backend.

Phase 2 adds the filesystem actions the ABC needs, all via `asyncio.to_thread` / `aiofiles`: `read_text`/`write_text` (utf-8 default, via `aiofiles` text mode), `ls` (`Path.iterdir` in a thread, names sorted, dirs-only), `stat` (`Path.stat` in a thread → `FileStat`), `copy` (`shutil.copyfile` + parent mkdir, in a thread), `move` (`Path.replace` in a thread, parent mkdir first), and `open` (`aiofiles.open` with `mode`, mkdir-parents for write modes). The existing `read`/`write` stay as the cache/secrets backends' primitives.

### Cache / Secrets via Composition

```python
class FileSystemCacheBackend(CacheBackend):
    def __init__(
        self, client: FileSystemClient, *, default_ttl: float | None = None
    ) -> None: ...

    # get -> _expiry + client.read; set -> client.write + _write_meta
    # delete -> client.delete + _delete_meta; _meta_path / _write_meta /
    # _delete_meta / _expiry / _evict via client.path_for / client._mkdir_parents /
    # client._atomic_write


class FileSystemSecretsBackend(SecretsBackend):
    def __init__(self, client: FileSystemClient) -> None: ...

    # get -> client.read; set -> client.write; delete -> client.delete
```

`get_cache_backend()` / `get_secrets_backend()` build the client with the right modes (`0o755`/`0o644` for cache, `0o700`/`0o600` for secrets) and wrap it. The `root` attribute tests poke (`cache.root`) moves to `cache.client.root`; `path_for` calls in `_meta_path` go through `client.path_for`.

### `FileSystemStorageBackend` (`file.py`)

```python
class FileSystemStorageBackend(StorageBackend):
    def __init__(self, client: FileSystemClient) -> None: ...
    async def read_bytes(self, key: str) -> bytes | None:
        return await self.client.read(key)

    async def read_text(self, key: str, *, encoding: str = "utf-8") -> str | None:
        return await self.client.read_text(key, encoding=encoding)

    async def write_bytes(self, key: str, data: bytes) -> None:
        await self.client.write(key, data)

    async def write_text(self, key: str, data: str, *, encoding: str = "utf-8") -> None:
        await self.client.write_text(key, data, encoding=encoding)

    async def ls(self, key: str) -> list[str]:
        return await self.client.ls(key)

    async def stat(self, key: str) -> FileStat:
        return await self.client.stat(key)

    async def copy(self, source_key: str, dest_key: str) -> None:
        await self.client.copy(source_key, dest_key)

    async def move(self, source_key: str, dest_key: str) -> None:
        await self.client.move(source_key, dest_key)

    async def delete(self, key: str) -> None:
        await self.client.delete(key)

    @asynccontextmanager
    async def open(self, key: str, mode: str = "rb") -> AsyncIterator[Any]:
        async with self.client.open(key, mode) as file:
            yield file
```

Thin delegation only; no key validation, TTL, or mode logic of its own — all of that lives in the client.

### Wiring

- `__init__.py`: export `StorageBackend`, `FileSystemClient`, `FileSystemStorageBackend`, and `get_storage_backend()` (selects on `SXM_STORAGE_BACKEND`, default `filesystem` → `FileSystemStorageBackend(FileSystemClient(storage_root() / "files"))`).
- `paths.py`: `files_root()` returns `storage_root() / "files"`, mirroring `cache_root()` / `secrets_root()`.
- `tests/test_storage.py`: `_make_cache_backend` / `_make_secrets_backend` build a `FileSystemClient` first; `FileSystemStorageBackend` joins the `backend_factory` params (read/write/delete/exists contract) plus a test that `FileSystemCacheBackend`/`FileSystemSecretsBackend` delegate to the injected client (a recording fake client). New `StorageBackend` tests: `read_bytes`/`read_text` round-trips (binary and utf-8, missing → `None`); `write_bytes`/`write_text` overwrite; `ls` returns sorted entry names and raises for a file key; `stat` reports size/mtime/`is_dir`; `copy` duplicates without removing the source, `move` removes it; `open` reads a file line-by-line and writes via `wb`/`w` then reads back via `rb`/`r`.
- `docs/api.md`: one line naming the file backend alongside cache/secrets (check its current storage paragraph first).

## Phased Implementation

1. **Client extraction**: rename `FileSystemStorageBackend` → `FileSystemClient`; convert `FileSystemCacheBackend` / `FileSystemSecretsBackend` to composition; update factories, exports, and `tests/test_storage.py`. No behavior change; full suite green.
2. **StorageBackend**: add the ABC + `FileStat` to `base.py`, the client additions (`read_text`/`write_text`/`ls`/`stat`/`copy`/`move`/`open`), `FileSystemStorageBackend` in `file.py`, `files_root()`, `get_storage_backend()`, and the `backend_factory` contract test plus the new `StorageBackend` tests.
3. **Docs**: `docs/api.md` storage paragraph; `ruff`/`ty`/`rumdl` + full `./.bin/test.sh` pass.

## Risks / Open Questions

- **Whole-file reads**: `read_bytes`/`read_text` are fine for config/state files; large archives (spliced audio) must not route through them — use `open` for streaming instead. Settle in phase 2 whether `open`'s `aiofiles` handle is enough or a chunked `read_bytes` generator is needed.
- **Client injection vs. root constructor**: cache/secrets tests construct backends by root today; the plan changes that to `FileSystemClient(root)` — every call site (factories, `tests/test_cache.py`) must be updated in phase 1, or the refactor will leave a stray `FileSystemCacheBackend(tmp_path)` breaking.
- **`modified_at`**: kept on the client only; `stat` covers the ABC side.
- **Name collision**: `FileSystemStorageBackend` previously meant the key-to-file store; after this change it means the `StorageBackend` impl. `FileSystemClient` is the store. Grep for both names after phase 1 to catch stale references.
