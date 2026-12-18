# Handoff: shows/episodes API + HTTP package split

State at write time: **nothing implemented yet.**
- Working tree: `M AGENTS.md`, `M src/sxm/api/routing.py` (added `PREFIX` classattr on
  `BaseRequestHandler`; `_route_specs()` prepends it and recompiles patterns).
- Untracked fixtures added in `tests/sample_data/`: `shows_search.json`, `show_page.json`,
  `episode_page.json`, `episode_tune.json`, `episode_master.m3u8`, `episode_variant.m3u8`,
  `playback_key.json`.
- Untracked plans: `plans/passwordless-auth.md`, `plans/storage-backend.md` (ours: this file).
- **Do NOT read/print fixture `.json`/`.m3u8` content into context.** Everything needed
  from them is recorded below. Only touch them through tests.

## Rules
- Never commit/push (user commits). Conventional commits.
- All tests go through `./.bin/test.sh` (e.g. `./.bin/test.sh -- tests/test_http.py`).
- Finish: `./.bin/test.sh`, `just lint` (ruff fix + format + ty), `just docs-build`.
- py>=3.7 typing (`Optional`, `List`, no `X | Y`), ruff ALL + ignores, 88 cols,
  ty `--error-on-warning` (`# type: ignore[ty:...]` w/ reason if needed).
- Do NOT touch `plans/*.md` others, `archiver.md`, `player.log*`, running player procs.

## How to work without burning context
Read each of these **once** with `read_file` (or targeted `start_line/end_line`), then write
the new files. Do NOT re-read after editing and do NOT dump fixtures:
1. `src/sxm/api/http.py` (961L) — source of the split (read in 2 halves).
2. `src/sxm/api/client.py` — outline + sections around L290-730 and the `SXMClient` sync
   wrapper L757-985 (methods mirror async via `make_sync`).
3. `src/sxm/api/openapi.py` (410L), `src/sxm/api/routing.py` (251L), `src/sxm/api/payloads.py` (85L).
4. `src/sxm/cli.py` (412L).
5. `src/sxm/api/__init__.py`, `src/sxm/__init__.py`.
6. `src/sxm/player/workers/server.py` (only lines ~1-30 and ~540-565 for imports/app build).
7. Tests only when editing them: `tests/test_http.py`, `tests/player/test_server_worker.py`
   (~L1090-1120), `tests/test_cli.py`, `tests/test_client.py`.
8. Docs: `docs/usage.md` (~L520-545 `make_http_handler` example + route table),
   `docs/api.md` (L~39 `::: sxm.make_http_handler`), `docs/http-server.md`,
   `docs/player/architecture/server-worker.md`.

## Fixture facts (already extracted — never re-read the files)
- `shows_search.json`: `{"container": {"sets": [ ... ]}}`. Set: `{id, type:"SET",
  texts.title.default, items:[item...], ...}`. Item: `{entity, decorations, actions}`.
  `entity`: `{type, id, texts:{title:{default,short,long?}, description:{default,short},
  related:{show:{title:{default,short}}, channel:{title:{default,short},
  description:{...}}}}, images:{...}}`.
  Entity types seen: `show`, `episode-audio`, `channel-linear`, `episode-linear`
  (episode-linear = NOT tunable; filter to `episode-audio`).
  Episode `decorations`: `airDate` (ISO Z), `duration` (ms), `originalAirDate` (ISO Z),
  `channelNumber`, `contentTypeLabel`, `showId`, `unentitled`, ...
  Set titles: "Top result" (show), "Episodes" (episode-audio), "Channels"
  (channel-linear), "Upcoming" (episode-linear).
- `show_page.json`: `{"page": {"id":"show", "entity": <show entity>,
  "containers":[{"sets":[{"id","texts":{"title":{"default":"Latest episodes"}},
  "items":[<item as above>], "pagination":{"offset":{"offset":0,"limit":30,"size":11}}}]}],
  "pagination":{...}}}`. Sets: "Latest episodes" (episode-audio items), "Hosted by"
  (talent entities).
- `episode_page.json`: `page.id == "episode-audio"`, `page.entity == <episode entity>`;
  sets: "More episodes" (episode-audio), "Airs on" (channel-linear), "More like this" (show).
- `episode_tune.json`: POST `/playback/play/v1/tuneSource` body
  `{"id": guid, "type":"episode-audio", "manifestVariant":"FULL",
  "trackResumeSupported": false, "hlsVersion":"V3", "mtcVersion":"V2"}`.
  Response: `{"id","type":"episode-audio","streams":[{"id","urls":[{"name":"primary",
  "url": <ABSOLUTE master m3u8>, "validUntil": <ISO Z>, "encryptionKeyId": <uuid>,
  "isPrimary": true}], "metadata": {"aod": {"episode": {"id","name","description",
  "startTimestamp" (ISO Z),"originalAirTimestamp" (ISO Z),"duration" (ms),
  "dmcaDuration","expiration" (ISO Z),"showId","showName","episodeFlags",
  "isLatestEpisode"}, "channelId","channelName","startOffset","sourceTimestamp"}}}]}`.
- `episode_master.m3u8`: `#EXTM3U`, `#EXT-X-ALLOW-CACHE:NO`, `#EXT-X-VERSION:3`,
  `#EXT-X-STREAM-INF:...` + next-line relative variant paths:
  `EPISODE_1553455_256k_v3/EPISODE_1553455_256k_full_v3.m3u8`, `_96k_`, `_64k_`, `_32k_`.
  Map quality: `LARGE_256k->256k`, `MEDIUM_128k->96k`, `SMALL_64k->64k` (match `_{token}_`).
- `episode_variant.m3u8`: `#EXTM3U`, `#EXT-X-VERSION:3`, `#EXT-X-TARGETDURATION:10`,
  `#EXT-X-MEDIA-SEQUENCE:0`, `#EXT-X-ALLOW-CACHE:NO`, `#EXT-X-PLAYLIST-TYPE:VOD`,
  `#EXT-X-KEY:METHOD=AES-128,URI="https://api.edge-gateway.siriusxm.com/playback/key/v1/2c56f2c8-7e7e-46ec-ae31-b17e14c1b1d0"`
  (**no IV**), then per segment `#EXT-X-PROGRAM-DATE-TIME:...`, `#EXTINF:9.752381,`,
  bare relative segment filename `EPISODE_..._v3.aac`.
  ⚠ `playback_key.json` has `{"keyId":"SCRUBBED_KEY","key":"..."}` — key id in m3u8 is a
  real uuid, so rewrite key URI with broad regex `URI="[^"]*/playback/key/v1/([^"]+)"`.
- Segment uris stay relative; the served episode playlist lives at
  `/api/episodes/{id}/stream.m3u8`, so relative uris resolve under `/api/episodes/{id}/`
  and hit the catch-all `/{id}/{tail}` route.

## Design (approved)
### `src/sxm/api/http/` package (delete `http.py`)
- `__init__.py`: public `make_apis`, `make_http_application`, `make_http_dispatcher`,
  `run_http_server`, `proxy_match`; `from aiohttp import web` (tests patch
  `sxm.api.http.web.StreamResponse` / `sxm.api.http.web.run_app`); re-export handlers,
  `DOCS_URL`/`OPENAPI_URL` etc. `__all__`.
- `streaming.py`: consts `STREAM_JOIN_SEGMENTS=3`, `STREAM_REMEMBERED_SEGMENTS=60`,
  `ADTS_SYNC_SCAN_LIMIT=1024`, `ICY_METAINT=16000`, `ICY_TITLE_TTL=30.0`,
  `TRANSCODER_STOP_TIMEOUT=5.0`, `TRANSCODER_CHUNK=4096`,
  `MP3_BITRATES={SMALL_64k:"64k",MEDIUM_128k:"128k",LARGE_256k:"256k"}`,
  `KEY_ID_RE=re.compile(r'URI="/key/([^"]+)"')`, `KEY_IV_RE=re.compile(r"IV=0x([0-9A-Fa-f]+)")`.
  Helpers `_wants_icy`, `_spawn_transcoder` (patch target `sxm.api.http.streaming._spawn_transcoder`),
  `_StreamSegment(NamedTuple seq,uri,key_id,iv)`, `_hls_decrypt`, `_find_adts`,
  `_parse_stream_playlist`. `StreamingMixin` (hosts expose `self._sxm`, `self._icy_titles:
  Dict[str, Tuple[float,str]]`): generic `_stream_headers(request, name, genre,
  content_type)`, `_icy_stream_title(title_key, fetch_title, fallback_title)` (TTL cache),
  `_icy_block(title_key, fetch_title, fallback_title)`, `_iter_icy(title_key, fetch_title,
  fallback_title, audio)`, `_serve_aac(request, *, name, genre, title_key, fetch_title,
  fallback_title, audio_factory)` and `_serve_mp3(...)` incl. transcoder feed/drain/stop
  helpers (`_iter_transcoded`, `_feed_transcoder(process, audio_iter)`,
  `_drain_transcoder_stderr`, `_stop_transcoder`). `fetch_title` is async callable -> str.
- `channels.py`: `ChannelsRequestHandler(BaseRequestHandler, StreamingMixin)`,
  `PREFIX = "/api/channels"`; routes relative: `/` kind `channels`, `/{channel_id}/`
  kind `channel`, `/{channel_id}/now-playing/` kind `now-playing`,
  `/{channel_id}/live.m3u8` kind `playlist`, `/{channel_id}/live.aac` kind `aac`,
  `/{channel_id}/live.mp3` kind `mp3`, LAST catch-all `/{channel_id}/{tail:.+[^/]}`
  kind `segment`. Moves `_aac_cache`, `_playlist_cache`, `_active_channel_id`,
  `_cache_task`, precache machinery, `_iter_audio(channel_id)`, `_get_playlist`,
  `_get_playlist_chunk`, `_set_active`, `cleanup()`. `fetch_title` closure over
  channel `now_playing_payload`; XTRA handling stays in now-playing/icy fallback.
  `__init__(sxm, precache=True, on_segment=None)`.
- `key.py`: `KeyRequestHandler`, `PREFIX="/key"`, route `/{key_id}/` kind `key`.
  `__init__(sxm)`.
- `shows.py`: `ShowsRequestHandler`, `PREFIX="/api/shows"`; `/` (GET, `?q=` required
  else 400; returns list of show payloads from search) kind `shows`; `/{show_id}/`
  (detail: show fields + `episodes: List[EpisodePayload]` from show page) kind `show`.
  404 when SXM has no page/entity; 503 on SXM failure.
- `episodes.py`: `EpisodesRequestHandler`, `PREFIX="/api/episodes"`; `/` (GET, `?q=`
  search episodes or `?show_id=` list show episodes; else 400) kind `episodes`;
  `/{episode_id}/` detail kind `episode`; `/{episode_id}/stream.m3u8` kind
  `episode-playlist`; `/{episode_id}/stream.aac` kind `episode-aac`;
  `/{episode_id}/stream.mp3` kind `episode-mp3`; LAST catch-all
  `/{episode_id}/{tail:.+[^/]}` kind `episode-segment` (fetches relative segment via
  client `get_episode_segment`). AAC stream serves decrypted episode segments in order
  (or raw AAC? — simplest: feed segment bytes decrypted sequentially; use the same
  `_hls_decrypt` and ADTS strip); title = episode name, genre = show name. MP3 via
  `StreamingMixin._serve_mp3`. 404 if episode unknown; 503 if segments unavailable.
- `docs.py`: `DocsRequestHandler`, `PREFIX="/api/docs"`; `/` kind `docs` (Swagger UI),
  `/openapi.json` kind `openapi` (spec). NOT in `make_apis` dict; mounted by app only.
- Paths in decorators are relative to PREFIX; `_route_specs()` prepends.

### Application assembly (`http/__init__.py`)
- `make_apis(sxm, precache=True, on_segment=None) -> Dict[str, BaseRequestHandler]`
  with keys `"key"`, `"channels"`, `"shows"`, `"episodes"`.
- `make_http_dispatcher(apis)` -> async callable `(request) -> StreamResponse`:
  iterate apis' handlers in dict order (`key`, `channels`, `shows`, `episodes`) and use
  each handler's `match(request.path)`; dispatch matching handler by route params
  (adapt: handler has `match` -> need the actual route handler; either call handler
  `__call__(request)` per first matching instance via `handler.match(path)` then
  `await handler(request)`, since `__call__` re-matches). Return 404 when none match.
- `make_http_application(sxm, precache=True, on_segment=None) -> web.Application`:
  `web.Application(middlewares=[trailing_slash_middleware])`; instantiate docs handler
  and api handlers; register routes for all (docs too); `app.on_cleanup` calls
  `cleanup()` on every handler (suppress errors) — do NOT close sxm session here.
- `run_http_server(sxm, port, ip="0.0.0.0", logger=None, precache=True)`:
  same as before but uses `make_http_application`; `app.on_cleanup` also
  `await sxm.async_client.close_session()`; auth failure logs fatal + `sys.exit(1)`;
  logs `running SXM proxy server on http://%s:%s` and `API docs: http://%s:%s%s`
  with `DOCS_URL`; `web.run_app(app, host=ip, port=port, access_log=logger, print=None)`;
  catch KeyboardInterrupt.
- `proxy_match(path)` scans `_route_specs()` of all handler classes
  (`ChannelsRequestHandler`, `KeyRequestHandler`, `ShowsRequestHandler`,
  `EpisodesRequestHandler`, `DocsRequestHandler`) in that order, returns ProxyMatch.
  Kinds list: channels, channel, now-playing, playlist, aac, mp3, segment, key,
  shows, show, episodes, episode, episode-playlist, episode-aac, episode-mp3,
  episode-segment, docs, openapi.

### New API modules
- `src/sxm/api/shows.py`:
  - `search(session, query, episodes_only=False) -> Optional[dict]` (raw response):
    POST `/search/v1/search`, body
    `{"searchString": query, "preferredImageVariant":"default",
    "includeSupportedTypes": BROWSE_SUPPORTED_ENTITY_TYPES, "locale":"en-US"}`
    plus `"filter":{"one":{"filterId":"episodes"}}` when `episodes_only`.
    Returns response.json() (None on failure).
  - `get_show_page(session, guid)`, `get_episode_page(session, guid)`:
    GET `/browse/v1/pages/show/{guid}?q=...` (episode: `/browse/v1/pages/episode-audio/{guid}`)
    with `q = _encode_query({...})` where ViewInput =
    `{"pagination":{"offset":{}},"deviceCapabilities":{"supportsDownloads":False},
      "containerConfiguration":{},"constraints":{"supportedEntityTypes":
      BROWSE_SUPPORTED_ENTITY_TYPES,"locale":"en-US"}}`.
  - `tune_episode(session, guid) -> Optional[dict]`: POST `/playback/play/v1/tuneSource`
    with body from fixture facts above.
  - extraction helpers: `search_entities(response, entity_type) -> List[dict]`
    (items' `entity` dicts from `container.sets[].items[]`, dedupe by id, preserve set
    order), `page_entities(response, entity_type) -> List[dict]` (from
    `page.containers[].sets[].items[]`), `page_entity(response) -> Optional[dict]`
    (returns `response["page"]["entity"]`).
- `src/sxm/api/episode.py`:
  - `EpisodePlaybackState` dataclass-ish: `master_url`, `variant_url`, `directory`,
    `valid_until: float`, `last_tune: Optional[float]`, `playlist: Optional[str]`,
    `metadata: Optional[dict]`; `can_retune` like linear (`RETUNE_MARGIN=120`,
    `RETUNE_COOLDOWN=30`, `time.monotonic()`).
  - `async ensure_tuned(session, state, episode_id) -> Optional[dict]`: tune if no
    master_url or lapsing & can_retune; store primary url -> `master_url`,
    `directory = master_url.rsplit("/",1)[0]`, `valid_until = parse_expiry(validUntil)`,
    `metadata = streams[0].metadata.aod.episode`; return metadata (or state.metadata).
  - `async get_playlist(session, state, episode_id, quality) -> Optional[str]`:
    ensure_tuned; fetch master (absolute URL via `session.get`), pick variant using
    `_{QUALITY_VARIANTS[quality]}_` substring (defaults first variant) and
    `urljoin(master, variant)`; fetch variant; rewrite key URI line
    `URI="[^"]*/playback/key/v1/([^"]+)"` -> `URI="/key/\1"`; keep everything else
    byte-for-byte (reset media sequence to 0 is already 0). Cache in `state.playlist`.
  - `async get_segment(session, state, name) -> Optional[bytes]`: GET
    `f"{state.directory}/{name}"` (from `variant_url` directory, i.e. directory of the
    variant playlist) via `session.get`.
  - `QUALITY_VARIANTS = {LARGE_256k:"256k", MEDIUM_128k:"96k", SMALL_64k:"64k"}`.
  - `KEY_URI_RE = re.compile(r'URI="[^"]*/playback/key/v1/([^"]+)"')` (broad).
- `src/sxm/api/client.py` additions:
  - `_episode_states: Dict[str, EpisodePlaybackState]` in `__init__` (not cleared by
    reset_session).
  - async methods: `search_shows(query)` -> `List[dict]` (show entities; unwrap items),
    `search_episodes(query)` -> `List[dict]` (episode-audio entities),
    `get_show(show_id)` -> `Optional[dict]` (show page entity),
    `get_show_episodes(show_id)` -> `List[dict]` (episode entities from show page),
    `get_episode(episode_id)` -> `Optional[dict]` returning `{"entity":..., "metadata":...}`
    (page entity from `get_episode_page`, metadata from `ensure_tuned`; retune when state
    missing/expired), `get_episode_playlist(episode_id)` -> `Optional[str]`,
    `get_episode_segment(episode_id, name)` -> `Optional[bytes]`.
  - sync `SXMClient` wrappers using `make_sync(self.async_client.X)(...)` for each.
- `src/sxm/api/payloads.py` additions (pydantic v2):
  - `ShowPayload(guid, title, short_title: Optional[str], description: Optional[str],
    channel: Optional[str], images: List[XMImage])`,
  - `EpisodePayload(guid, title, short_title, description, show: Optional[str],
    channel: Optional[str], images: List[XMImage], duration_ms: Optional[int],
    aired_at_ms: Optional[int], expires_at_ms: Optional[int])`,
  - `ShowDetailPayload(guid, title, short_title, description, channel, images,
    episodes: List[EpisodePayload])`.
  - builders `show_payload(raw)`, `episode_payload(raw)` (unwrap `raw["entity"]` if
    present; read `texts.title.default/short`, `texts.description.default`,
    `texts.related.channel.title.default`, `texts.related.show.title.default`,
    `images` via `XMImage.from_images`; episode decorations `airDate`/`originalAirDate`
    ISO -> epoch ms via `sxm.utils.parse_timestamp*1000`, `duration` ms; merge
    `raw.get("metadata")` (aod episode dict: `name`,`description`,`duration`,
    `startTimestamp`,`originalAirTimestamp`,`expiration`,`showName`)), and
    `show_detail_payload(entity, episode_items)`.
  - Add to `__all__`; export from `sxm.api.__init__` as needed.

### CLI (`src/sxm/cli.py`)
Reuse `ChannelsGroup` class directly (`typer.Typer(cls=ChannelsGroup)`). Add:
- `shows_app`: callback `shows(show_id: Optional[str]=Argument(None))` -> detail when
  given, else list/search? (mirror channels shape: `sxm shows search <query>`,
  `sxm shows <show_id>`); subcommand `search <query>` prints show table/JSON.
- `episodes_app`: callback `episodes(episode_id: Optional[str]=Argument(None),
  query: Optional[str]=Option(None,"--query","-q"?)` — careful: `-q` is quiet; use
  `--search`/`--show`. Design: `sxm episodes search <query>`,
  `sxm episodes --show <show_id>`, `sxm episodes <episode_id>`.
  For callback with subcommand name detection, `ChannelsGroup` logic applies.
- Same credential option pattern (`OPTION_USERNAME_OPTIONAL` on group +
  `OPTION_USERNAME` on subcommands), `_setup_logging`, `SXMClient(..., channel_cache=True)`.
- Rich tables for lists (ID, Title, Show, Duration/Aired) and JSON via `_emit_json`.
- Register `app.add_typer(shows_app, name="shows")`, `episodes_app` similarly.

### OpenAPI (`src/sxm/api/openapi.py`)
- Add paths (exact `/api/` routes minus docs, no `/key/`):
  `/api/shows/`, `/api/shows/{show_id}/`, `/api/episodes/`, `/api/episodes/{episode_id}/`,
  `/api/episodes/{episode_id}/stream.m3u8`, `/stream.aac`, `/stream.mp3`,
  `/api/episodes/{episode_id}/{tail}`.
- Add components schemas for `ShowPayload`, `EpisodePayload`, `ShowDetailPayload` to
  `_components()` model tuple.
- Add tags `Shows`, `Episodes` as appropriate; list-returning routes: array of payload
  or object? Keep consistent with what handlers return.
- Pin test `test_openapi_spec_lists_every_documented_route` in `tests/test_http.py`
  compares all handlers' `/api/` routes (minus `DOCS_URL`/`OPENAPI_URL`) to spec paths
  (currently only `SXMRequestHandler`; update to scan all handlers).

### Exports / wiring
- `src/sxm/api/__init__.py` & `src/sxm/__init__.py`: replace `make_http_handler` with
  `make_apis`, `make_http_application`, `make_http_dispatcher` (update `__all__`).
  Add new payload classes/builders if appropriate.
- `src/sxm/player/workers/server.py`: import `make_apis`/`make_http_dispatcher` (and
  `proxy_match` from `sxm.api.http`); app build becomes
  `app.router.add_get("/{_:.*}", self._wrap_with_stream_tracking(make_http_dispatcher(make_apis(self.sxm.async_client, precache=self._precache, on_segment=self._on_segment_air))))`
  keeping `middlewares=[trailing_slash_middleware]` and cleanup_ctx; ensure handler
  cleanup is still called on app cleanup if it was before (check old code).

### Docs
- `docs/usage.md`: update example to `make_apis`/`make_http_application`; add shows &
  episodes routes to the route table documenting same endpoints as OpenAPI schema.
- `docs/api.md`: `::: sxm.make_http_handler` -> new functions.
- `docs/http-server.md`: route table + handler list; mention shows/episodes API.
- `docs/player/architecture/server-worker.md`: update references.
- `AGENTS.md`: if route/endpoint catalog note mentions files — check (already says
  openapi + docs/usage.md sync).

### Tests (update + new)
- `tests/test_http.py`: imports/patches change:
  - `sxm.api.http.sleep` -> `sxm.api.http.channels.sleep` (and streaming if needed)
  - patches of `now_playing_payload` / `shutil.which` -> `sxm.api.http.channels`
  - `_spawn_transcoder` -> `sxm.api.http.streaming._spawn_transcoder`
  - handler fixture: `make_http_handler(stub_sxm, precache=False)` ->
    `make_http_dispatcher(make_apis(stub_sxm, precache=False))` (note: error responses
    by direct handler calls through dispatcher)
  - tests patching `make_http_handler` (L~1321/1335) -> `make_http_application`
  - tests patching `sxm.api.http.web.run_app`/`StreamResponse` keep working (re-export
    `web` in package `__init__`)
  - direct `handler._feed_transcoder(proc, "octane")` -> `channels_handler._feed_transcoder(proc, channels_handler._iter_audio("octane"))` or keep signature `_feed_transcoder(proc, channel_id, audio_factory)`.
  - route-path assumptions stay same (`/api/channels/...`).
- `tests/player/test_server_worker.py` ~L1090-1120: fake `make_http_handler` ->
  `make_apis` returning dict-like handlers; patch target
  `sxm.player.workers.server.make_apis`; dispatcher wrapping.
- New tests: shows/episodes API module + HTTP routes using fixtures:
  - stub SXM client (extend `StubSXM` with search_shows/search_episodes/get_show/
    get_show_episodes/get_episode/get_episode_playlist/get_episode_segment).
  - search parse, dedupe, `episodes_only` filter; show page entity + episodes list;
    episode page entity + metadata; episode playlist key rewrite using broad regex
    (key uuid mismatch in fixtures!); segment proxy; AAC/MP3 stream wiring (fake
    transcoder); 400 on missing q/show_id; 404 unknown; 502/503 on SXM failures.
  - payload builder tests (ISO -> epoch ms).
- `tests/test_cli.py`: shows/episodes commands (mock SXMClient like existing channels
  tests). `tests/test_client.py`: new client methods with fixture-backed
  `httpx.MockTransport`? follow existing patterns.

## Verification checklist
1. `./.bin/test.sh -- tests/test_http.py tests/test_cli.py tests/test_client.py tests/player/test_server_worker.py`
2. `./.bin/test.sh` (whole suite)
3. `just lint` (ruff fix/format + ty)
4. `just docs-build`
5. Report summary; user commits.
