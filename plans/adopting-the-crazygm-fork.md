# Adopting TheCrazyGM's Fork

Analysis and adoption plan for the fork at
[TheCrazyGM/sxm-client](https://github.com/TheCrazyGM/sxm-client), authored by
Michael Garcia (`thecrazygm@gmail.com`, GitHub TheCrazyGM). The fork diverged
from upstream at merge-base `dd25b56` (August 2025), carries 26 commits
upstream does not have, and fell 25 commits behind; its last work was November 2025. Everything of value in it was authored by Michael Garcia.

Scope: **code fixes and features only**. Excluded: project structure and
tooling churn, and anything owned by the upcoming Python/dependency
modernization pass (the fork is on pydantic v2 and a newer Python; upstream is
frozen on `pydantic<2` and py3.9-era pins until that pass).

## What Upstream Gained While The Fork Drifted

Adopting is _hand-adaptation_, not merging. The fork never saw a year of
upstream work, so every fork change must be re-fit onto current code:

- XTRA-channel support and the edge-gateway API (browse catalog, device
  auth chain), see the
  [edge-gateway modernization plan](edge-gateway-modernization.md)
- message-code re-auth flow (201/208/204 session events)
- dict-backed channel catalog with fast lookup
  (`8f449f0`)
- elaborate `__del__` teardown and the metronome task in `SXMClientAsync`

## Source Commits

| Commit                                     | Subject                                                                          |
| ------------------------------------------ | -------------------------------------------------------------------------------- |
| `c8d443e20871c797ec6a9d2fc1604249214267d8` | feat: Improve library quality and add CLI features                               |
| `1ed20fd90c12ac443c72e8d3a2854ce49223e112` | refactor: improve HLS playlist and segment handling with better URL resolution   |
| `b9c305e4a64383d5750875876a3a6d9a1030fb3a` | feat: add now playing JSON endpoint and quiet logging option                     |
| `4ebc145d251e53fae4b970edb8c1bb8a27880c59` | fix: ensure event loop exists when making async calls synchronous                |
| `4381a37246c0b52f7e967cbc6772058de808787b` | fix: ensure event loop exists for async operations in SXM client and HTTP server |
| `43ecd5978726e894145d3402563b124e21814f45` | fix: improve type safety and session handling in SXMClientAsync                  |
| `d2fe1914edb68259ecf2fc5e3c6a2f686047f3c7` | feat: add HLS failover and improve playlist caching with graceful degradation    |
| `b3d295608e49f635072bc58adf7e3b305b71eafb` | fix: correct quality option envvar and improve precache flag usage               |

Each work item cites its full 40-char source SHA. The fork's commits are
reachable locally through a `thecrazygm` git remote (added alongside the
existing `phracker` one). If that remote is ever removed, re-add and re-fetch
before chasing SHAs: removing a remote drops its remote-tracking refs.

## Attribution Strategy

Goal: Michael Garcia keeps authorship credit wherever practical.

1. A `thecrazygm` remote is added alongside the existing `phracker` one:
   `git remote add thecrazygm https://github.com/TheCrazyGM/sxm-client.git`,
   then `git fetch thecrazygm`. Already done.
2. When a fork commit's diff applies with only minor conflicts, prefer
   `git cherry-pick -x <sha>`. `-x` appends `(cherry picked from commit …)` to
   the message and the author field is preserved.
3. Most items will **not** apply cleanly — the fork predates `src/sxm/` layout
   changes, the edge-gateway client, and a year of smaller refactors — so
   expect to hand-adapt. For those, author the commit normally (Conventional
   Commits subject, matching the fork's own subject where sensible) and add
   this footer to the message:

    ```
    Adapted from TheCrazyGM/sxm-client commit <full 40-char SHA>.

    Co-authored-by: Michael Garcia <thecrazygm@gmail.com>
    ```

    `Co-authored-by` is the credit GitHub recognizes; the prose line keeps the
    exact source traceable.

4. Never attribute adapted-only work as a clean cherry-pick. If more than a
   trivial amount of rework happens, use the footer route instead of `-x`.

## Work Items

Ordered by value. Items 1–4 are independent and small; item 5 is the largest;
item 6 is mechanical. Every item lands as its own commit with its own tests.

_Items 1 and 2 are **implemented** (pending the live smoke test)._

### 1. Repair The Playlist-Cache Task Lifecycle In `http.py`

Source: `d2fe1914edb68259ecf2fc5e3c6a2f686047f3c7` (the http.py portion).

Upstream's HLS proxy has three defects today:

- `set_active` assigns a local `active_channel_id` without `nonlocal`, so the
  assignment is dead code and acknowledged with `# noqa: F841`; the comment
  claims "kept for the legacy signature" but callers still rely on it for
  switching channels
- the `loop.create_task(cache_playlist(...))` results are never stored, so
  precache tasks are never awaited or cancelled — switching channels leaks a
  task that keeps polling SXM for the old channel
- the inner `while new_playlist is None:` loop in `cache_playlist` has no
  bound: if `get_playlist` keeps returning `None` (channel gone, auth
  expired, upstream hiccup), the coroutine spins forever

The fork fixes all three: `set_active` becomes a plain closure with proper
`nonlocal`, tasks are tracked in a collection keyed by channel and cancelled
on switch/shutdown, and the refresh loop degrades gracefully (bounds its
retries and stops caching when the playlist stops resolving).

Adaptation notes: re-fit onto the current `sxm_handler` (which now handles
more response shapes) and don't disturb the metronome-task lifecycle that
`SXMClientAsync` now manages (`_ensure_metronome_task`, cancelled in
`close_session`). Tests in `tests/test_http.py` (external perspective,
`FakeSXM` fixtures): a switched-channel precache task stops being polled
within a bounded number of ticks; `set_active` actually changes the active
channel observable through handler behavior.

### 2. Plumb `precache` Through `run_http_server`

Source: `d2fe1914edb68259ecf2fc5e3c6a2f686047f3c7` (plumbing) and
`b3d295608e49f635072bc58adf7e3b305b71eafb` (CLI wiring).

`run_http_server` accepts `precache: bool = True` but drops it
(`# noqa: ARG001`, http.py:192), so it never reaches
`make_http_handler` and the CLI's behavior is locked to `True`. The fork passes
`handler = make_http_handler(sxm.async_client, precache=precache)` and wires
the CLI's flag through `run_http_server(sxm, port, ip=host, precache=precache)`.

Small, self-contained; do alongside item 1 since both touch the same call
path. Removes an existing `noqa` and the misleading "legacy" comment.

### 3. Harden Playlist And Segment URL Resolution In `client.py`

Source: `1ed20fd90c12ac443c72e8d3a2854ce49223e112` (the client.py portion).

Upstream resolves playlist/segment URLs with brittle string surgery:

- `get_playlist` indexes `variant["AAC_Data"][0]`-style structures and raises
  `IndexError`/`KeyError` when SXM omits the key (seen against live
  responses)
- variant and segment paths are joined naively, breaking when the playlist
  entries are already absolute URLs or carry query strings
- a `re.sub(r"[^\/]\w+\.m3u8", ...)` style rewrite only handles one
  filename shape

The fork rewrites the resolution with `urllib.parse.urljoin`-based joining
plus defensive lookups, and was exercised against live SXM streams for
months. Replace upstream's parsing wholesale where the two overlap, but keep
upstream's newer 403→renew-session branch in `get_playlist` — the fork's final
version **dropped** it, which is a regression we must not port.

Tests: fixture-driven — feed `FakeSXM` playlists with absolute URLs, query
strings, missing `AAC_Data`, and multi-variant entries, assert resolved
segment URLs. Keep fixtures in `tests/conftest.py`.

_Item 3 is **implemented** (pending the live smoke test). Tests live in
`tests/test_client.py` (where the playlist fixtures already lived) and cover
multi-variant master playlists, absolute variant URLs carrying query
strings, relative and absolute segment lines when the playlist URL lacks
`AAC_Data`, and `get_segment` keeping the HLS root's own path. Adaptations:
upstream's 403→renew branch and retry decorators stayed authoritative, the
fork's `.warn` calls stayed `.warning`, its in-function `urllib.parse`
imports use the module-level one, and absolute segment lines are reduced to
their path even when the playlist URL carries `AAC_Data`._

### 4. Harden `XMHLSInfo.url` Placeholder Handling

Source: `1ed20fd90c12ac443c72e8d3a2854ce49223e112` (the models.py portion).

`XMHLSInfo.url` embeds placeholders like `%live_primary_hls%` that get
substituted at request time. Upstream's substitution misses case variants
SXM actually emits (`%Live_Primary_HLS%` and friends) and mishandles
leading/trailing slashes around the substituted root, producing
double-slash or empty-path URLs. The fork normalizes both. Pure-`models.py`
change; adapt against upstream's pydantic v1 models (the fork's pydantic v2
rewrite is _not_ adopted — do not import its validators or `Config` changes).

_Items 1 and 2 are **implemented** (pending the live smoke test)._

Tests: parametrized substitution cases covering case variants and slash
shapes, asserting a single clean URL out.

_Item 4 is **implemented** (pending the live smoke test)._ Tests cover five
token casings, token-over-name root selection, the root/path slash seam,
custom-root cache invalidation, prefix preservation, and absolute-URL
passthrough. The same fork commit also fixed a latent `secondary_hls`
selection bug (compared against the enum instead of its `.value`), adopted
as its own commit.

### 5. HLS Failover And Stale-Playlist Fallback

Source: `d2fe1914edb68259ecf2fc5e3c6a2f686047f3c7` (the client.py portion).

The largest item. Upstream uses one HLS root; when it fails, playback dies
until the caller intervenes. The fork adds:

- retry against the other HLS root on failure (`set_primary` cycling), so a
  bad CDN edge or a poisoned variant does not kill the stream
- `set_primary(..., reset_playlists=False)` so a failover does not discard
  already-buffered playlists, enabling seamless cutover
- graceful degradation when a refreshed playlist fails: keep serving the
  cached one instead of raising out of the handler

Adaptation notes: this lands on top of items 1–4 (it depends on the repaired
cache lifecycle and the hardened URL resolution), and must interleave with
upstream's re-auth logic the fork never had — the 403→renew-session branch and
message-code 201/208/204 handling stay authoritative; failover triggers only
_after_ those recovery paths decline the problem. Expect the most conflict
resolution here.

Tests: simulate primary-root failure in `FakeSXM` (first root returns 5xx,
second succeeds) and assert playback continues; assert re-auth still runs on
403 before any failover; assert stale cached playlists are served during a
refresh outage instead of surfacing an error.

_Item 5 is **implemented** (pending the live smoke test). Adaptations beyond
the fork: a 403 on a segment raises immediately — auth is authoritative on
both roots, so no failover on 403 (per the plan above, failover only fires
after upstream's recovery paths decline); a `RequestError` on a segment
degrades to `None` instead of propagating; the sync `SXMClient` wrapper got
the `reset_playlists` parameter for parity; stale playlists are kept in the
cache rather than deleted so outages can degrade to them, and variant
resolution catches `RequestError` so a dead edge counts as a failed fetch._

### 6. Event-Loop Helper, Context Managers, Session Guards

Source: `4ebc145d251e53fae4b970edb8c1bb8a27880c59`,
`4381a37246c0b52f7e967cbc6772058de808787b`, and
`43ecd5978726e894145d3402563b124e21814f45` (context-manager and
`Optional[_session]` pieces of `c8d443e2` fold in here too).

The fork adds:

- `_ensure_event_loop()` helper used by sync-wrapped async calls so they work
  when called from a thread with no running loop (a real crash class on
  Windows and in fresh interpreter contexts)
- context managers on the clients: `__enter__`/`__exit__` for `SXMClient`,
  `__aenter__`/`__aexit__` for `SXMClientAsync`
- `_get_session()` plus `Optional[_session]` guards so a client whose session
  was closed (or never opened) raises a clean error instead of
  `AttributeError` on `None`

Adapting the session-guard pieces lets us delete upstream's existing
`# type: ignore[ty:invalid-assignment]` suppression, which is a nice bonus:
`ty check --error-on-warning` stays clean with one less suppression.
Everything here is mechanical; do it last so it sits on the final shape of
`client.py`. From `c8d443e2` adopt **only** the context managers — its
`SXMClient.__getattr__` auto-delegation is excluded (below).

Tests: enter/exit the sync client inside a plain `with`, the async client with
anyio's `asyncio` mode, assert clean errors from a closed session, and assert
sync methods work from a worker thread.

_Item 6 is **implemented** (pending the live smoke test). Adaptations beyond
the fork: `_get_session()` lazily recreates the session via `reset_session()`
(which now returns the new session — a bare `assert` trips bandit S101 in
`src`), so a closed client degrades instead of raising; both upstream
`# type: ignore[ty:invalid-assignment]` suppressions are deleted; upstream's
hardened `__del__` is kept alongside the new context managers (the fork
deleted its weaker one); the fork's `uvicorn.run(loop=loop)` piece is not
adopted — uvicorn's `loop` config option is a string selector, not a loop
instance; and `PYI034` is suppressed on `__enter__`/`__aenter__` because
`typing.Self` needs py3.11+ or a `typing_extensions` dependency. Tests run the
async context manager through the suite's own `asyncio.run` helper rather
than anyio._

## Sequencing

1. Item 1 + 2 together (same call path, smallest total diff)
2. Item 4 (isolated, `models.py` only)
3. Item 3 (client.py URL resolution)
4. Item 5 (failover; builds on 1–4)
5. Item 6 (mechanical polish; touches what 3 and 5 just settled)

One commit per item, full validation each: `ruff check .`,
`ruff format --check .`, `ty check`, `just docker-lint`, `just test`.

## Optional Items (Decide Before Starting)

_All three optional items are **implemented** (pending the live smoke test).
The fork implemented the now-playing lookup against a subcommand CLI, so
adopting it converted the flat `sxm` command into three subcommands:
`server`, `list-channels`, and `now-playing` (a breaking CLI change —
`--list-channels` became `list-channels`, and bare `sxm` no longer starts
the server). The `--quiet` flag keeps upstream's INFO default rather than
the fork's WARNING, and the now-playing lookup parses through upstream's
pydantic v1 models instead of the fork's raw-dict walk._

- `/now-playing` HTTP endpoint, `now-playing` CLI command, and
  `get_latest_song` — source `b9c305e4a64383d5750875876a3a6d9a1030fb3a`
  (`get_latest_song` itself rides in `c8d443e2`). Handy for sxm-player
  integrations. Implemented against **upstream's** pydantic models; the
  fork's endpoint re-parses raw dicts to dodge its own v2 strictness, which
  we do not need.
- `--quiet/-Q` CLI flag and `SXM_QUIET` envvar — same source commit.
- `--precache/--no-precache` CLI flag pair — source
  `b3d295608e49f635072bc58adf7e3b305b71eafb`; pairs naturally with item 2.

## Explicitly Not Adopting

- the pydantic v2 model rewrite and its `Config`/validator restructuring
  (owned by the modernization pass)
- marker stripping from `XMLiveChannel` payloads: the fork strips markers
  "to avoid validation errors", almost certainly v2 strictness fallout;
  upstream **and sxm-player** need those markers. Flag for a live-response
  check during smoke testing — if SXM actually stopped emitting markers, the
  models can drop the fields during modernization
- the subcommand CLI redesign (`sxm serve`, `sxm now-playing`, …): cosmetic
  and breaks the documented flat CLI surface
- `SXMClient.__getattr__` auto-delegation to the async client: hides errors
  and fights the type checker
- `.warn` logger calls: upstream correctly uses `.warning`
- the fork's removal of the 403→renew-session branch in `get_playlist` —
  already noted in item 3; upstream's version is strictly better

## Risks And Verification

- All fork changes were battle-tested against live SXM in late 2025, but on
  fork-era responses; upstream now also talks to the edge-gateway API. The
  URL-resolution hardening (items 3–4) touches paths the edge work also
  touched — re-run the full suite after item 3 lands, not just its own tests.
- `ty` fails on warnings and the codebase leans on coded suppressions with
  reasons; new adapted code must pass `ty check --error-on-warning` with no
  bare ignores.
- Frozen pins mean no new dependencies; `urljoin` is stdlib, so items 3–5
  are safe.
- Final gate before considering this done is a **live smoke test** with real
  credentials: `just serve` against a live channel, verify the proxy serves
  segments (exercising items 1–5 end to end), check `/now_playing` if
  adopted, then `just ffmpeg` to record a minute and confirm the audio file.
  This is a user checkpoint — the test suite deliberately never talks to SXM
  (`pytest-socket` enforces it).
