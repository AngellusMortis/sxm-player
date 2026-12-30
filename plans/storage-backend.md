# Storage Backend Plan

A reusable key/value storage layer with two interfaces — **cache** and **secrets** — and a filesystem implementation that maps a key to a file. Today the only cache is the channel lineup (`sxm/api/cache.py`), which hardcodes its path and file handling; the passwordless-auth work needs a secrets store. This layer gives both a common home and a seam for future backends (OS keyring, in-memory for tests, remote stores) without touching callers.

## Goals

1. **Two base interfaces, one per storage kind:** `CacheBackend` (entries carry a TTL; expired entries read as missing, and failures degrade to a miss) and `SecretsBackend` (values persist until deleted; failures surface). Both keyed by a logical string key and deal in opaque bytes.
2. **A reusable filesystem backend:** `FileSystemStorageBackend` resolves a key to a file under a root directory and does safe atomic file I/O. It knows nothing about cache-vs-secrets semantics.
3. **Two concrete filesystem implementations** built on that backend — `FileSystemCacheBackend` and `FileSystemSecretsBackend` — each adding its kind's policy (expiry/lenient errors vs. strict errors/restrictive modes) and implementing its base interface.
4. **One default storage root:** `${XDG_CACHE_HOME}/sxm-player`, falling back to `~/.cache/sxm-player`, globally overridable with `--cache-dir` / `SXM_CACHE_DIR`.
5. **Fold in the existing channel cache, scoped to the CLI:** the channel-lineup cache (`sxm/api/cache.py`) is migrated onto `FileSystemCacheBackend` in the same change — no second, parallel cache implementation remains. The cache is **scoped per consumer** (logical key namespace + its own TTL): the CLI's lineup cache becomes scope `cli` with the existing 24h TTL. Its other behavior (format version check, never-store-empty, best-effort errors, opt-in via `channel_cache=True`) is preserved, and every caller, docstring, test, and doc that names the old path is updated. The HTTP server will get its own `http` scope and TTL later (see Future Work); scoping is built in now so that needs no redesign.
6. **Built for more backends:** interface modules import nothing from the filesystem module; factories pick the implementation; a backend-agnostic contract test suite lets every future backend be verified the same way. Planned follow-ups: **cache** — Redis/Valkey; **secrets** — system keyring, TPM, Kubernetes secrets (see Future Backends).
7. Frozen dependency set: stdlib plus `platformdirs` for OS-correct base directories (already in the lockfile transitively via the CLI stack; added as a direct dependency), Python ≥3.12 syntax (`str | None`, `tuple[...]`, `timedelta` throughout; `typing` generics stay in tests only).

## Non-Goals

- Encryption at rest or a credential vault. The filesystem secrets backend is restricted-permission files (0700 dir, 0600 files), nothing more.
- Inter-process locking. Atomic replaces prevent torn files; concurrent writers are last-writer-wins (token-rotation locking is the passwordless plan's concern).
- Migrating or deleting the legacy `$XDG_CACHE_HOME/sxm/channels.json` file (a cache; it is simply abandoned and rebuilt at the new path).
- Changing the `SXMClient` public constructor beyond what channel caching already needs (a backend injection seam may be added, optional and keyword).
- Caching the HTTP server's `/api/channels/` catalog in this change. The endpoint calls `get_channels` upstream on every request today; it gets its own cache scope and TTL later (see Future Work).

## Layout

```
src/sxm/api/storage/
  __init__.py     # public exports + backend factories
  base.py         # CacheBackend, SecretsBackend (ABCs only)
  filesystem.py   # FileSystemStorageBackend + cache/secrets subclasses
  paths.py        # default root resolution (env/XDG) + process override
```

## Future Backends

Not implemented in this change, but the two ABCs and the factories must fit these without signature changes (each gets its own module and its own run of the contract suite):

- **Cache — Redis / Valkey** (`CacheBackend`): native TTL via `SET key value EX ttl` / `GET` returning nil on expiry maps directly onto `set(key, value, ttl)` + `get(key) -> None`. Logical keys are namespaced under an app prefix. Does not use the storage root or `--cache-dir`; its own connection settings (env/config) select it.
- **Secrets — system keyring** (`SecretsBackend`): service name `sxm-player`, key as the keyring username/attribute; keyring stores text, so bytes are encoded/decoded inside the backend; “not found” maps to `None`, delete of a missing entry is a no-op; size limits are the backend's business.
- **Secrets — TPM** (`SecretsBackend`): sealed blobs keyed by logical key (persistent handle / sealed-data store); opaque bytes fit the interface. Machine-bound: unavailable outside the provisioned host by design.
- **Secrets — Kubernetes secrets** (`SecretsBackend`): key → data entry in a k8s Secret (namespace/config supplied to the backend); API transport handles base64, so the interface still sees bytes. Permissions come from the cluster/RBAC rather than 0600/0700.

Implications already respected by the design: keys stay logical strings (no `Path` in the ABCs), values are bytes (each backend does its own encoding), TTL exists only on `CacheBackend`, and backend selection lives in the factories rather than in callers — so a future config/env switch can pick a non-filesystem backend without touching `cache.py` or credentials code.

The filesystem secrets backend is the MVP: once a stronger secrets backend exists (keyring/TPM/k8s), using the filesystem secrets backend should emit a warning (CLI/log) telling the user a more secure backend is available. No such warning in this change.

## Future Work: HTTP Channel Cache

Not in this change, but the design must already accommodate it:

- The HTTP server's `ServerWorker` builds its `SXMClient` without `channel_cache` today, and the `GET /api/channels/` route calls `get_channels(xtra_channels=True)` upstream on every request (the client's in-memory `_channels` map is bypassed by that route).
- Follow-up: enable the channel cache on the server's client with scope `http` and its own TTL — which will differ from the CLI's 24h (candidate: 1h, to be decided). The route then serves from the cache and refetches only on TTL expiry, with no changes to the cache layer beyond registering the scope/TTL.
- Scope isolation matters: without it, a CLI run (24h freshness) and the long-lived server would overwrite each other's cached lineup and inherit whichever TTL was written last.

## Interfaces (`base.py`)

Exactly two ABCs. Keys are logical relative strings (see Key Model); values are `bytes`; no filesystem types leak into either interface.

```python
class CacheBackend(ABC):
    @abstractmethod
    def get(self, key: str) -> bytes | None:
        """Value, or None when missing, unreadable, or expired (TTL passed)."""

    @abstractmethod
    def set(self, key: str, value: bytes, ttl: float | None = None) -> None:
        """Store a value; expires ttl seconds after write, or uses the
        backend's default TTL. None (and no default) means no expiry."""

    @abstractmethod
    def delete(self, key: str) -> None: ...

    def exists(self, key: str) -> bool:
        return self.get(key) is not None
```

```python
class SecretsBackend(ABC):
    @abstractmethod
    def get(self, key: str) -> bytes | None:
        """Stored value, or None when absent. I/O errors are not masked."""

    @abstractmethod
    def set(self, key: str, value: bytes) -> None:
        """Persist; failures raise (the caller must know the secret was not saved)."""

    @abstractmethod
    def delete(self, key: str) -> None: ...

    def exists(self, key: str) -> bool:
        return self.get(key) is not None
```

Encoding (JSON, utf-8) stays with callers (`cache.py`, credentials code); the backends store bytes. **TTL lives on the cache interface** (secrets never expire): the caller passes `ttl` at `set` or configures a backend default (`FileSystemCacheBackend(root, default_ttl=...)`), and the backend is responsible for returning `None` from `get` once the TTL has passed — so the caller simply sees a miss and regenerates upstream. This maps naturally onto backends with native TTLs (in-memory expiry stamps, Redis `SET ... EX`) and keeps TTL policy out of every call site.

## Filesystem Backend (`filesystem.py`)

### `FileSystemStorageBackend`

The reusable key-to-file layer. Takes a root directory and optional directory/ file creation modes; no knowledge of cache or secrets.

- `path_for(key) -> Path`: validates and maps the key to `root / key` (nested `a/b` keys allowed).
- `get_file(key) -> Path | None`: the existing file for a key, or `None`.
- `read(key) -> bytes | None`, `write(key, data) -> None`, `delete(key) -> None`, `exists(key) -> bool`, `modified_at(key) -> float | None`.
- `write` creates parent directories as needed and is **atomic**: a temp file in the same directory (created with `tempfile.mkstemp`, so never wider than 0600), chmod to the configured file mode, then `os.replace`. A crash or a concurrent reader never sees a partial file.
- `delete` removes the file; missing files are a no-op.
- Creation modes are applied explicitly to directories/files the backend creates (chmod, not just umask-dependent `mkdir(mode=...)`). An existing user-specified root directory is never chmodded.

### `FileSystemCacheBackend(FileSystemStorageBackend, CacheBackend)`

- Directory: `<storage-root>/cache`; dirs 0755, files 0644 (minus umask).
- Constructor takes `default_ttl: float | None = None` (seconds).
- TTL: `set(key, value, ttl)` uses the per-entry `ttl` if given, else the backend's `default_ttl`; if both are `None` the entry never expires.
- Expiry is enforced on `get`: an entry whose TTL has passed is treated exactly like a missing file and returns `None` (and is not served stale). The expiry timestamp is persisted beside the value (a `<key>.meta` sidecar JSON written atomically alongside the value; absent when there is no TTL). Expired entries are cleaned up lazily on access.
- Best-effort contract (matches today's `cache.py`): write/delete/read `OSError`s are logged at DEBUG and swallowed — an unwritable cache degrades to a miss, never a failed command.

### `FileSystemSecretsBackend(FileSystemStorageBackend, SecretsBackend)`

- Directory: `<storage-root>/secrets`; dirs 0700, files 0600.
- No expiry (TTL exists only on `CacheBackend`; secrets persist until deleted).
- Strict contract: `set`/`delete` I/O errors raise; `get` returns `None` only for "missing", not for permission/read errors. Never log values.

### Key Model

- Keys are `/`-separated relative paths (`channels.json`, `hls/key-123`).
- Rejected: empty key, absolute paths, empty segments, `.` or `..` segments, NUL/backslash characters. Validation rejects rather than silently rewriting.
- After joining `root / key`, the resolved path must stay inside the resolved root (defeats symlink escape if a directory was tampered with).
- Cache TTL sidecars reserve the `.meta` suffix; keys ending in `.meta` are rejected (or sidecars live in a separate metadata namespace) so a value key can never collide with another key's expiry metadata.

## Default Location and Overrides (`paths.py`)

Base directories come from **`platformdirs`**, not hand-rolled XDG env checks. `platformdirs.user_cache_dir("sxm-player")` resolves to `${XDG_CACHE_HOME}/sxm-player` (falling back to `~/.cache/sxm-player`) on Linux, and the platform-native cache directory on macOS for free. No direct `XDG_CACHE_HOME` / `Path.home()` parsing in our code.

Resolution order for the storage root:

1. Explicitly configured root for this process (`configure(root)` — called by the CLI when `--cache-dir` is set).
2. `SXM_CACHE_DIR` environment variable (absolute or `~`-expanded; relative paths rejected with a clear error).
3. `platformdirs.user_cache_dir("sxm-player")`.

Default root layout:

```
<root>/
  cache/     # channel lineup and other disposable data
  secrets/   # persistent credentials/tokens
```

`SXM_CACHE_DIR` is the single override for the whole root (so secrets move with cache). Factories in `storage/__init__.py`: `get_cache_backend() -> CacheBackend` and `get_secrets_backend() -> SecretsBackend` return the filesystem implementations rooted at the resolved root. Future backends add a selection point there (env var / config) without changing either ABC or callers.

`platformdirs` is added to `[project] dependencies` (it is already present transitively in `uv.lock`/`pylock.toml`); refresh the lockfiles with `just lock` without bumping pins.

## Integration

- **`src/sxm/api/cache.py` (fold-in, not optional)** — delete the direct path/file handling (`_cache_root`, `channels_cache_path`, `mkdir`, temp-file, `os.replace`) and delegate everything to `get_cache_backend()`. The cache becomes scoped:
    - Keys are namespaced per consumer: `channels/cli.json` now, `channels/http.json` for the future HTTP cache (`<root>/cache/channels/cli.json` on disk).
    - Each scope has its own TTL. The CLI scope keeps the existing `CHANNEL_CACHE_TTL_CLI = 24 * 60 * 60` (the old `CHANNEL_CACHE_TTL` constant in `cache.py`); TTL is passed per entry to the backend (`set(key, data, ttl=CHANNEL_CACHE_TTL_CLI)`) so different scopes can carry different TTLs on the same backend.
    - `load_channels_cache(scope)` / `store_channels_cache(scope, channels)` take the scope (or a small `ChannelCache` helper bound to a scope does); `load_channels_cache` gets `None` from the backend once the scope's TTL has passed, forcing the client to refetch and rewrite. Keep the version check and "never store empty" rules in `cache.py` (payload format, not backend concern).
    - `SXMClient` / `SXMClientAsync` gain an optional `channel_cache_scope: str = "cli"` (keyword-only, backward compatible: existing `channel_cache=True` callers keep the CLI scope and 24h TTL; the CLI passes `"cli"` explicitly). Both constructors already take `channel_cache: bool = False` as a keyword-only argument, so this slots alongside it.
    - Update: the `cache.py` module docstring; the `channel_cache` docstrings on `SXMClient`/`SXMClientAsync` in `src/sxm/api/client.py` (two copies naming the old path); the comment in `tests/test_cli.py`'s `isolated_channel_cache` fixture; the cache-path assertions in `tests/test_client.py`; and the cache paragraph in `docs/usage.md` (line 126: "The lineup is cached for a day in `$XDG_CACHE_HOME/sxm/channels.json`"). The TTL-expiry test for the channel cache (age the entry past the CLI TTL) must keep passing through the new backend.
- **CLI (`src/sxm/cli.py`)** — add a shared `OPTION_CACHE_DIR` cyclopts option: `--cache-dir`, `envvar="SXM_CACHE_DIR"`, existing-directory-or-creatable path (like the existing `OPTION_USERNAME` / `OPTION_PASSWORD` `Annotated[...]` options). Add it to the `channels` group and its `now-playing` subcommand (mind `GroupApp` option hoisting — leading options bind to the default command) and call `storage.configure(...)` before building the client.
- **Player CLI (`src/sxm/player/cli.py`)** — same option on `main` and `server`; `_supervise` applies it and exports `SXM_CACHE_DIR` in the environment before workers are spawned (spawned workers inherit env, not module globals), so every worker resolves the same root.
- **Passwordless-auth follow-up** — `plans/passwordless-auth.md` currently places credentials at `$XDG_CONFIG_HOME/sxm/credentials.json`. Once this lands, that plan's `credentials.py` should sit on `SecretsBackend` (`secrets/credentials.json` under the storage root); update that plan's storage section when implementing.

## Tests

All runs go through `./.bin/test.sh`, plus `ruff check .`, `ruff format --check .`, `ty check --error-on-warning`.

- `tests/test_storage.py`:
    - A backend-agnostic contract suite (functions parameterized by a backend factory), so future backends reuse the same checks: set/get round-trip, missing key, overwrite, delete, bytes fidelity, `exists`.
    - Filesystem-specific: key validation (traversal, absolute, empty, nested), symlink escape, atomic replace (no partial content), mode application, cache TTL (entry reads as `None` once expired per-entry or via `default_ttl`; unexpired reads value; no-TTL entries persist), cache lenient on unwritable/IO errors, secrets strict and 0600/0700.
    - Root resolution: `SXM_CACHE_DIR` vs platformdirs default (`XDG_CACHE_HOME` overridden in tests on Linux), process override precedence, relative path rejection.
- Fold-in coverage: all existing channel-cache tests (`tests/test_client.py`, `tests/test_cli.py`) pass with the new scoped path (`tmp_path` → `sxm-player/cache/channels/cli.json`); `isolated_channel_cache` continues to work via `XDG_CACHE_HOME`. Add: two scopes do not collide (distinct files, independent TTLs), CLI TTL expiry yields a miss and refetch, and the client defaults to the `cli` scope.
- CLI tests: `--cache-dir` flag writes there, `SXM_CACHE_DIR` works, flag beats env, player/server accept the option (and propagate env to workers).

## Phased Implementation

1. `storage/base.py`, `storage/filesystem.py`, `storage/paths.py`, factories, and the contract + filesystem + resolution tests.
2. Fold the existing channel cache into the layer: rewire `sxm/api/cache.py` onto `get_cache_backend()` (removing its hand-rolled path/file code), scope its keys/TTL to the CLI, add `channel_cache_scope` to the client, then update `client.py` docstrings, the `test_client.py`/`test_cli.py` path assertions and fixture comments, and the `docs/usage.md` cache paragraph in the same step so no stale `$XDG_CACHE_HOME/sxm/channels.json` reference survives.
3. CLI wiring: `--cache-dir`/`SXM_CACHE_DIR` on base CLI and player/server, process override + env propagation to spawned workers; CLI tests.
4. Docs (`docs/usage.md` cache path + option, `docs/player/usage.md`, `docs/api.md` for the new public classes, README if it names the cache path), add `platformdirs` to dependencies + `just lock`, and full lint/test pass.

## Risks / Open Questions

- **Option naming:** `--cache-dir` now also holds secrets. Keeping the requested name for compatibility with the ask; a future alias `--storage-dir` could be added if the mismatch bites.
- **Legacy cache file** at `$XDG_CACHE_HOME/sxm/channels.json` is left behind and never read again; harmless, but docs should mention the new path.
- **Relative `SXM_CACHE_DIR`:** reject rather than resolve, matching the existing XDG absolute-path check in `cache.py`; make the error actionable.
