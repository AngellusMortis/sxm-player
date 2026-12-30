# HTTP Channel Cache Plan

Cache the HTTP server's channel lineup in the storage layer's cache backend, under its own scope and TTL, so `GET /api/channels/` stops walking the whole paged SXM catalog on every request. Asyncio-native: `load_channels_cache` / `store_channels_cache` are `async` and awaited from `SXMClientAsync.get_channels`, and the backend does no blocking I/O. Builds on `plans/storage-backend.md`: the scoped `channels/<scope>.json` key model and `CHANNEL_CACHE_TTLS` registry already exist — this plan only registers the `http` scope and enables it on the server's client.

## Goals

1. **An `http` scope on the channel cache**: `CHANNEL_CACHE_TTL_HTTP` registered in `CHANNEL_CACHE_TTLS` in `src/sxm/api/cache.py`, so `store_channels_cache("http", …)` writes `channels/http.json` with its own expiry and `load_channels_cache("http")` reads it back (miss once expired).
2. **The server's client uses it**: `ServerWorker.__init__` builds its `SXMClient` with `channel_cache=True, channel_cache_scope="http"`, so the existing `get_channels` cacheable path serves `GET /api/channels/` (unfiltered, unsorted) from disk and refetches only on TTL expiry.
3. **Startup and refreshes benefit**: `send_channel_list()` (startup + status-worker refreshes) goes through the same `get_channels(xtra_channels=True)` path, so a warm cache shortens startup and stops every refresh from re-paginating.
4. **Scope isolation**: the `http` entry never collides with the CLI's `cli` entry — each consumer's file has its own TTL, so a CLI run (24h) and the long-lived server (shorter TTL) never overwrite each other's lineup or inherit the other's freshness.
5. **Backwards compatible**: the `cli` scope, its 24h TTL, and every other consumer keep exactly today's behavior; no flag or env var is added (the server always caches, like the CLI, which passes `channel_cache=True` unconditionally).

## Non-Goals

- Changing the cache layer itself: no new backend, no key-model change, no `CacheBackend` interface change (the ABCs and filesystem backend are already `async` with `aiofiles`). `channels/<scope>.json` + `.meta` sidecar stay as implemented.
- Caching filtered or sorted views, favorites, or any non-lineup data: `get_channels`' existing rule (cacheable only when `channel_type is None and sort is None`, write only on XTRA-inclusive non-empty fetches) is unchanged.
- A cache toggle for the server: no `--no-http-channel-cache` flag and no `SXM_HTTP_CHANNEL_CACHE` env var in this change (see Open Questions).
- Refresh-ahead / stale-while-revalidate: expiry is a hard miss — the next request refetches synchronously, as today.
- Deleting the legacy `$XDG_CACHE_HOME/sxm/channels.json` file (already abandoned by the storage-backend plan).
- Touching the proxy's in-process `_channels` map or the `/api/channels/` payload shape (`channels_payload` output is identical).

## Background (Current Behavior)

- `ServerWorker.__init__` (`src/sxm/player/workers/server.py:216`) builds `SXMClient(username=…, password=…, quality=…, update_handler=…)` — no `channel_cache`, so `_channel_cache` is `False` and the disk cache is never consulted.
- `GET /api/channels/` (`ChannelsRequestHandler._channels`, `src/sxm/api/http/channels.py:194`) calls `self._sxm.get_channels(xtra_channels=True, channel_type=…, sort=…)` on every request. With `_channel_cache` off, `get_channels` always runs `iter_channels` — the full paged catalog walk, plus the XTRA fetch — and never writes the cache. The client's in-memory `_channels` map is bypassed by this route.
- `ServerWorker.send_channel_list()` calls `get_channels(xtra_channels=True)` at startup and on every status-worker refresh, so the paged walk runs there too.
- `SXMClient`/`SXMClientAsync` already accept `channel_cache` / `channel_cache_scope` (keyword-only, defaults `False` / `"cli"`); the only missing piece is registering the `http` TTL and passing those two kwargs from `ServerWorker`.
- The cache root is already resolved per process (`SXM_CACHE_DIR` exported by `_supervise` before workers spawn; `cache_root()` defaults to `platformdirs.user_cache_dir("sxm-player")`), so the server worker writes `channels/http.json` under the same root as the CLI's `channels/cli.json`.

## Design

### Scope and TTL

In `src/sxm/api/cache.py`, add one constant and one registry entry:

```python
# seconds a cached lineup stays fresh before the next call refetches it;
# the HTTP server scope trades freshness for a long-lived, low-latency proxy
CHANNEL_CACHE_TTL_HTTP = 1 * 60 * 60
CHANNEL_CACHE_TTLS: dict[str, float] = {
    "cli": CHANNEL_CACHE_TTL_CLI,
    "http": CHANNEL_CACHE_TTL_HTTP,
}
```

TTL choice: **1h** (candidate from the storage-backend plan). The server is long-lived and its lineup is only used for channel names/ids (segment routing, status refresh), so staleness beyond an hour buys nothing; the CLI keeps 24h because it is short-lived and its staleness is user-visible. Settle the value in phase 1 if a review prefers 15m/6h — it is one constant.

### Enabling It on the Server

`ServerWorker.__init__` (`src/sxm/player/workers/server.py`):

```python
self.sxm = SXMClient(
    username=username,
    password=password,
    quality=quality,
    update_handler=self._make_update_handler(),
    channel_cache=True,
    channel_cache_scope="http",
)
```

No other code changes: `get_channels`'s `cacheable` guard already requires `channel_type is None and sort is None`, and the write already requires an XTRA-inclusive, non-empty fetch — exactly what `_channels` and `send_channel_list` do. Filtered/sorted requests (`?channel_type=…`, `?sort=…`) keep hitting upstream, matching the CLI.

### Files to Touch

- `src/sxm/api/cache.py` — `CHANNEL_CACHE_TTL_HTTP` constant + `CHANNEL_CACHE_TTLS["http"]` entry; module docstring updated to name both scopes. `load_channels_cache` / `store_channels_cache` stay `async` (awaited from `SXMClientAsync.get_channels`).
- `src/sxm/player/workers/server.py` — two kwargs on the `SXMClient` construction.
- `src/sxm/api/client.py` — the two `channel_cache_scope` docstring copies updated to name the `http` scope/TTL (they currently say "the HTTP server will use its own scope").
- `docs/player/usage.md` — mention the HTTP channel cache under the archiving/processing or proxy section (check current section names first).
- `docs/usage.md` / `docs/api.md` — cache paragraph updated to mention the `http` scope if it names scopes/TTLs.
- Tests (see below).

## Tests

All runs go through `./.bin/test.sh`, plus `ruff check .`, `ruff format --check .`, `ty check --error-on-warning`. Test style: module-level `test_<what>[_<case>]`, annotated, `-> None`, one-line docstrings, `<name>_fixture`.

- `tests/test_cache.py` (all `async def`, `await` the cache helpers):
    - `http` scope round-trip: `await store_channels_cache("http", …)` writes `channels/http.json` + a `.meta` sidecar whose expiry is `CHANNEL_CACHE_TTL_HTTP` from now; `await load_channels_cache("http")` returns the channels.
    - `http` scope expires: an entry aged past `CHANNEL_CACHE_TTL_HTTP` reads as a miss, while the same-aged `cli` entry (24h) still reads.
    - `http` and `cli` scopes do not collide: storing to one leaves the other's entry untouched.
- `tests/player/test_server_worker.py` (confirm the existing module name):
    - `ServerWorker` builds its client with `channel_cache=True` and `channel_cache_scope="http"` (assert on the constructed `SXMClient`'s attributes, or a mock of `SXMClient`).
    - `send_channel_list` with a warm `http` cache calls `get_channels` but makes no upstream fetch (fake `iter_channels` / `FakeSXM` counter, mirroring the `test_client.py` cache tests).
    - `GET /api/channels/` with a warm `http` cache serves from disk; a filtered request (`channel_type` set) still fetches upstream.

## Phased Implementation

1. **Scope**: `CHANNEL_CACHE_TTL_HTTP` + registry entry in `cache.py`; cache tests for round-trip, expiry, and scope isolation.
2. **Wire**: `channel_cache=True, channel_cache_scope="http"` on `ServerWorker`'s client; `send_channel_list` / `GET /api/channels/` tests.
3. **Docs**: `client.py` docstrings, `docs/player/usage.md`, `docs/usage.md`/`docs/api.md` as needed; full lint/test pass.

## Risks / Open Questions

- **TTL value**: 1h is a guess; a shorter TTL reduces stale channel names (new channels, renames) but refetches more often. The constant makes it a one-line change.
- **Cache poisoning on partial fetch**: an XTRA-inclusive fetch that returns a truncated catalog still writes (existing "never store empty" rule only guards the empty case). Pre-existing CLI behavior; unchanged here.
- **Startup latency**: on first run (cold cache) the server still pays the full paged walk; the cache only helps the second start. Acceptable.
- **Toggle**: if `--no-http-channel-cache` / `SXM_HTTP_CHANNEL_CACHE` is wanted later, it is a `ServerWorker` kwarg threaded through `main`/`server` like `precache` — out of scope here.
- **Pruning**: an abandoned `http.json` stays on disk forever; harmless, like the legacy CLI file.
