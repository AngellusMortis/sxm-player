# Storage Backends Plan

Add the three backends named in `plans/storage-backend.md` ("Future Backends"): **Redis/Valkey** (`CacheBackend`), **system keyring** (`SecretsBackend`), and **Kubernetes secrets** (`SecretsBackend`). The TPM backend was dropped — the `keyring` library's default backends (macOS Keychain, GNOME Keyring, KWallet) do not use a TPM, and keyring support alone is good enough. Each backend is one phase and one commit, landed in dependency order (Redis first — it exercises the factory-selection seam every later phase reuses).

## Goals

1. **One module per backend** under `src/sxm/api/storage/`, implementing the existing `CacheBackend` / `SecretsBackend` ABCs — all `async def` — with no signature changes and no changes to `base.py`, `filesystem.py`, `paths.py`, or callers (`cache.py`, credentials code).
2. **Backend selection in the factories only**: `get_cache_backend()` / `get_secrets_backend()` pick a backend from an env var (see Selection); nothing else imports a backend module directly.
3. **Contract suite green for every backend**: each phase registers its factory in the parameterized `backend_factory` fixture in `tests/test_storage.py` so the shared set/get/delete/exists checks run against it, plus backend-specific tests for its encoding, TTL, and error contract.
4. **Optional dependencies**: each backend's third-party package is an extra in `pyproject.toml` (`redis`, `keyring`, `kubernetes`); the base install stays dependency-free beyond `platformdirs`, and importing `sxm.api.storage` never imports a backend package unless its factory is selected.
5. **Filesystem secrets warning**: once a stronger secrets backend exists, using `FileSystemSecretsBackend` emits a warning (CLI/log) that a more secure backend is available. Landed in the keyring phase (first stronger backend), not earlier.

## Non-Goals

- Changing the ABCs, the key model, or the cache/secrets contracts (TTL only on `CacheBackend`, bytes everywhere, logical string keys).
- Encrypting at rest beyond each backend's native guarantee (keyring/k8s handle it; no new crypto layer).
- Migrating existing data: a backend switch leaves the filesystem entries behind and rebuilds (cache) or re-stores (secrets) — same as the legacy `$XDG_CACHE_HOME/sxm/channels.json` abandonment.
- A config file: selection is env-only, like every other player option.
- Inter-process locking or atomic multi-key operations.
- Changing the HTTP channel cache scope/TTL (`plans/http-channel-cache.md` owns that).

## Shared Design

### Async

Every backend method is `async def` (`get`/`set`/`delete`/`exists`); no blocking I/O runs on the event loop. The filesystem backend reads/writes with `aiofiles` and runs its remaining `pathlib` metadata calls (`is_file`, `mkdir`, `chmod`, `unlink`, `stat`) via `asyncio.to_thread`. The Redis backend uses `redis.asyncio`; the keyring backend wraps `keyring`'s sync calls in `asyncio.to_thread`; the Kubernetes backend uses the async `kubernetes_asyncio` client. Callers `await` every backend call (`cache.py`'s `load_channels_cache` / `store_channels_cache` are `async`, awaited from `SXMClientAsync.get_channels`). Tests run under `pytest-asyncio` (`asyncio_mode = "auto"`) and `await` every backend call.

### Selection

Factories read one env var each, defaulting to filesystem:

- `SXM_CACHE_BACKEND` — `filesystem` (default) | `redis` | `valkey` (Valkey is just Redis protocol; both names select `RedisCacheBackend`).
- `SXM_STORAGE_BACKEND` — `filesystem` (default) only today, selected by `get_processed_storage_backend(processed_folder)` / `get_storage_backend()`; a future `StorageBackend` implementation (not cache/secrets) would be added here. `archive`/`streams` never consult it — they always use `get_filesystem_storage_backend()` (filesystem), rooted at `SXM_DATA_DIR/files` (default `platformdirs.user_data_dir("sxm-player")/files`).
- `SXM_SECRETS_BACKEND` — `filesystem` (default) | `keyring` | `kubernetes`.

Unknown values raise `ValueError` naming the valid set (fail loudly, not silently filesystem). A selected backend's package is imported lazily inside the factory (or the backend's `__init__`), so the base install's `import sxm.api.storage` and the filesystem path never pay for it.

### Key Model

Backends keep logical `/`-separated keys. Each maps a key to its native namespace:

- Redis/Valkey: `sxm-player:<key>` (colon-joined, so `channels/cli.json` → `sxm-player:channels/cli.json`).
- Keyring: service `sxm-player`, username = key.
- Kubernetes: a single Secret `sxm-player` in the configured namespace; key → `data` entry.

### Dependency Pattern

Each backend gets its own extra (e.g. `redis = ["redis>=…"]`) and its own `just lock` refresh in its phase. Versions pinned from the lockfile at implementation time; frozen-dependency rule still applies (no `uv lock --upgrade`).

## Phase 1: Redis / Valkey Cache Backend

**Commit**: `feat: Add Redis/Valkey cache backend`

### Module: `src/sxm/api/storage/redis.py`

```python
class RedisCacheBackend(CacheBackend):
    def __init__(
        self, client: redis.asyncio.Redis, *, prefix: str = "sxm-player"
    ) -> None: ...
    async def get(
        self, key: str
    ) -> bytes | None: ...  # client.get; None on expiry/miss
    async def set(
        self, key: str, value: bytes, ttl: float | None = None
    ) -> None: ...  # SET … EX ttl
    async def delete(self, key: str) -> None: ...
```

- Native TTL: `SET key value EX ttl` (int seconds; `ttl` rounds up so a fractional TTL never becomes an immediate expiry); `ttl=None` → plain `SET`, no expiry. `default_ttl` constructor arg mirrors `FileSystemCacheBackend`.
- Lenient contract: connection/IO errors on `get`/`set`/`delete` are logged at DEBUG and swallowed (cache = miss), matching `FileSystemCacheBackend`.
- Client is injected (not constructed inside) so tests use `fakeredis`'s async client or a real server; the factory builds it from `SXM_CACHE_URL` (default `redis://localhost:6379/0`).

### Wiring

- `pyproject.toml`: `redis = ["redis>=…"]` extra; `just lock`.
- `__init__.py`: `get_cache_backend()` selects on `SXM_CACHE_BACKEND` (`redis`/`valkey` → `RedisCacheBackend` from `SXM_CACHE_URL`); export `RedisCacheBackend`.
- `tests/test_storage.py`: register `_make_redis_backend` in `backend_factory` params (guarded by importorskip / `fakeredis`); TTL test — `set(ttl=…)` expires, `ttl=None` persists; prefix test — key `channels/cli.json` stored as `sxm-player:channels/cli.json`; lenient test — a dead connection reads as a miss.

## Phase 2: System Keyring Secrets Backend

**Commit**: `feat: Add system keyring secrets backend`

### Module: `src/sxm/api/storage/keyring.py`

```python
class KeyringSecretsBackend(SecretsBackend):
    def __init__(self, *, service: str = "sxm-player") -> None: ...
    async def get(
        self, key: str
    ) -> (
        bytes | None
    ): ...  # keyring.get_password via asyncio.to_thread; None on "not found"
    async def set(
        self, key: str, value: bytes
    ) -> None: ...  # keyring.set_password via asyncio.to_thread
    async def delete(self, key: str) -> None: ...  # no-op when missing
```

- Keyring stores text: encode bytes as base64 inside the backend (decode on read), so the interface still sees opaque bytes.
- Strict contract: `set`/`delete` raise on backend errors; `get` returns `None` only for "not found" (`keyring.errors.PasswordDeleteError` on delete of a missing entry is a no-op).
- Use `keyring`'s default backend (secret-service / macOS Keychain / Windows Credential Manager); no backend pinning in this phase.

### Wiring

- `pyproject.toml`: `keyring = ["keyring>=…"]` extra; `just lock`.
- `__init__.py`: `get_secrets_backend()` selects on `SXM_SECRETS_BACKEND` (`keyring` → `KeyringSecretsBackend`); export it.
- **Filesystem warning**: when `SXM_SECRETS_BACKEND` is unset/`filesystem`, `get_secrets_backend()` logs a WARNING ("filesystem secrets backend is a plaintext file; set `SXM_SECRETS_BACKEND=keyring` for a stronger store") — once, at factory time. (CLI surfacing of the warning is a follow-up if the log is not enough.)
- `tests/test_storage.py`: register `_make_keyring_backend` in `backend_factory` (mock `keyring` module or `keyring`'s `keyutils` test backend); binary round-trip through base64; delete-of-missing is a no-op; factory warning fires for `filesystem`.

## Phase 3: Kubernetes Secrets Backend

**Commit**: `feat: Add Kubernetes secrets backend`

### Module: `src/sxm/api/storage/kubernetes.py`

```python
class KubernetesSecretsBackend(SecretsBackend):
    def __init__(self, *, namespace: str, name: str = "sxm-player", client: …) -> None: ...
    async def get(self, key: str) -> bytes | None: ...   # read data entry; None when absent
    async def set(self, key: str, value: bytes) -> None: ...  # patch data entry (base64 handled by API)
    async def delete(self, key: str) -> None: ...        # remove data entry; no-op when absent
```

- One Secret `sxm-player` in the configured namespace; `key` → `data` entry. Transport handles base64, so the interface still sees bytes.
- Strict contract: `set`/`delete` raise on API errors; `get` returns `None` only for a missing entry/Secret.
- Client injected; config from `SXM_SECRETS_NAMESPACE` / `KUBECONFIG` (default: in-cluster or kubeconfig).

### Wiring

- `pyproject.toml`: `kubernetes = ["kubernetes-asyncio>=…"]` extra; `just lock`.
- `__init__.py`: `get_secrets_backend()` selects `kubernetes`; export `KubernetesSecretsBackend`.
- `tests/test_storage.py`: register `_make_kubernetes_backend` (mock the API client); base64 round-trip; missing Secret reads as `None`; delete-of-missing is a no-op.

## Tests (All Phases)

All runs go through `./.bin/test.sh`, plus `ruff check .`, `ruff format --check .`, `ty check --error-on-warning`. Test style: module-level `test_<what>[_<case>]`, annotated, `-> None`, one-line docstrings, `<name>_fixture`.

- Contract: `backend_factory` params gain each backend (importorskip-guarded where the extra is absent), so every backend reuses the existing set/get/delete/exists checks. All tests are `async def` under `pytest-asyncio` auto mode and `await` every backend call.
- Per phase: the backend-specific tests listed above, plus a factory-selection test (`SXM_*_BACKEND` picks the right class; unknown value raises `ValueError`).

## Risks / Open Questions

- **Redis TTL rounding**: fractional TTLs round up (`EX` takes int seconds); a 0.5s TTL living ~1s is fine for a cache, but document it.
- **Keyring size limits**: some backends cap entry size (e.g. 255 chars on macOS Keychain); the channel lineup is ~100KB — secrets are credentials/tokens, not lineups, so this is a non-issue unless secrets grow. Backend's business, per the storage-backend plan.
- **Kubernetes write granularity**: patching one `data` entry rewrites the Secret; concurrent writers are last-writer-wins, same as filesystem.
- **Dependency weight**: each extra pulls a real client; the base install stays lean only if imports stay lazy — verify `import sxm.api.storage` with only `platformdirs` installed.
- **Order**: Redis first because it exercises the selection seam; keyring second because it also lands the filesystem-secrets warning; Kubernetes is independent of keyring and could swap with it.
