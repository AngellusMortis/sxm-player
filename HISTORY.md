# History

## Unreleased

- Drops Python 3.11: the floor is now Python 3.12 (`requires-python >=3.12`), so `override` comes from `typing` instead of `typing_extensions` and the `typing_extensions` dependency is gone
- Replaces every `ffmpeg`/`ffprobe` subprocess with PyAV (`av==19.1.0`): the proxy's `live.m4a`/`live.mp3` and episode `stream.m4a`/`stream.mp3` routes, `sxm episodes download`, the player's `probe_duration`/`splice_file(s)` helpers and the `AvRecorder` demux loops behind `HLSWorker` and `CLIPlayerWorker` all run in-process, so no `ffmpeg` binary is needed at runtime (only for the `just ffmpeg` record check and the test fixtures)
- Fixes XTRA channel streams resolving shared `xtra/` segment paths against the wrong channel's timeline: the requesting channel's id is threaded from the segment route through segment fetching and air-time resolution, so `get_segment` and `segment_air_time` accept an optional `channel` and the served-segment callback receives it too
- Merges the [sxm-player](https://github.com/AngellusMortis/sxm-player) application into this package: `sxm player` runs the supervised player (the built-in `CLIPlayer` by default) and `sxm server` runs the supervised HLS proxy without a player. Both need the `player` extra: `pip install 'sxm[player]'`
- Fixes `AvRecorder` dying on HLS streams whose first segment starts at a high media sequence: the zero-duration leading packet is now fixed before muxing (shifted backward by its successor's duration) instead of shifting the successor forward onto the next packet's PTS, which the mpegts muxer rejected with EINVAL. The same fix now also rebases any later packet whose PTS would go backward or duplicate the previous packet's (the HLS demuxer re-bases each segment's first packet to a fixed PTS), so `AvRecorder` survives segments that start at an earlier PTS than their predecessor
- Retires the separate `sxm-player` distribution and its `sxm-player` CLI; the archiver-related options (`--output-folder`, `--export-mp3`, `--stream-reset-time`, …) only exist on `sxm player`
- Adds `sxm db`, a CLI-only interface for the SQLite song database: `sxm db search` looks a song or show up, `sxm db reset` drops and recreates the database, `sxm db rebase` rewrites paths after the output tree moves, and `sxm db merge` folds another `songs.db`'s rows and files into the current tree. The `--reset-songs` and `--rebase-paths` options on `sxm player` are removed in favor of the `sxm db` subcommands
- Brings over the unreleased sxm-player work: recording several channels at once, stream archiving with a SQLite song database (paths stored relative to the database, with a `--rebase-paths` adoption migration), source-quality M4A recordings with an optional `--export-mp3` transcode, splicing songs/shows out of archive chunks with padding, supervised-worker restarts with exponential backoff, coexistence support for concurrent instances (`--port 0` auto-selection, unix-socket playback), per-client stream logging, and rich/JSON/plain logging handlers with optional dual console-plus-file logging
- Reworks the proxy's HTTP handler into a unified `/api/channels/` API: every stream, metadata, and segment route lives at `/api/channels/{channel}/…` — the lineup at `/api/channels/`, one channel at `/api/channels/{id}/`, live data at `/api/channels/{id}/now-playing/`, the HLS playlist at `/api/channels/{id}/live.m3u8`, continuous decrypted audio at `/api/channels/{id}/live.aac`, and raw segment paths under `/api/channels/{id}/{segment}`. The key route stays unprefixed at `/key/{key-id}/`, because generated playlists embed absolute `/key/<id>` URIs. Each route has exactly one canonical URL: directories and documents carry a trailing slash and a missing one answers a `308 Permanent Redirect` (enforced by an aiohttp middleware, `trailing_slash_middleware`), while audio files never take a trailing slash and a slashed file URL is a plain `404`. This is breaking: the old top-level routes (`/{channel}.m3u8`, `/{channel}.aac`, `/now-playing?channel=…`, `/{segment}.aac`, `/channels/…`) are gone
- Adds an `/api/channels/{channel}/live.aac` route that streams a channel as one continuous decrypted AAC stream for players without HLS support, adapted from Caleb Richelson's [#13](https://github.com/AngellusMortis/sxm-client/pull/13)
- Adds an `/api/channels/{channel}/live.mp3` route that transcodes the AAC stream to MP3 — one `ffmpeg` process per listener, bitrate following the configured stream quality. It is the only proxy feature that needs `ffmpeg`: without it the route answers `404` and a console warning explains how to enable it
- `live.aac` and `live.mp3` gain opt-in icecast ICY metadata: a listener sending `Icy-MetaData: 1` receives an `icy-metaint` header and `StreamTitle` blocks every 16000 bytes carrying the current song's artist and title
- The API describes itself: a hand-maintained OpenAPI 3.0 schema at `/api/docs/openapi.json` — the payload schemas generated from the same pydantic models the CLI and HTTP API share, the endpoint list pinned to the route table by a test, the `/key/` route and the docs' own routes left out — browsable through Swagger UI at `/api/docs/` (assets from the unpkg CDN, so the UI needs internet access). HTTP server startup logs a link to the docs
- Adds the `cryptography` dependency
- The CLI mirrors the HTTP API: `sxm list-channels` and `sxm now-playing` become a `sxm channels` command group — bare `sxm channels` prints the lineup, `sxm channels {id}` prints one channel's data, and `sxm channels now-playing {id}` prints the live channel data. Both the CLI and HTTP payloads come from shared builders in `sxm.api.payloads` (lineup as the raw catalog JSON, one channel as `XMChannel.dict()`, now Playing as the `NowPlayingPayload` model), so their JSON is identical. Group options parse after the channel id too (`sxm channels octane --output json`)
- Adds an opt-in on-disk lineup cache: `SXMClient` and `SXMClientAsync` take `channel_cache=True`, which stores the raw catalog at `$XDG_CACHE_HOME/sxm/channels.json` and serves it back on unfiltered `get_channels` calls (and everything built on them: `.channels`, `get_channel`) until it is a day old, then refetches and rewrites it. The `sxm channels` commands enable it, so they no longer walk the whole paged catalog each run. Favorite channels are not cached — they still come from the account's library — and a corrupt, empty, or foreign-format cache file is treated as a miss. It replaces the interim `find_channel` fast path, which never shipped
- The CLI prints rich output on a terminal and JSON when piped; `--output`/`-o` (or `SXM_OUTPUT`) pins a format, and errors print as JSON objects with an `error` key
- Adds the `rich` dependency
- `sxm channels now-playing` on an XTRA channel fails with a specific error — XTRA content is streamed on demand and has no live timeline — instead of the generic "could not get live channel data" one, and the proxy's `/api/channels/{id}/now-playing/` route answers `422` with a JSON error body
- httpx request logs only appear with `--verbose`
- Adds an architecture section to the docs: `docs/http-server.md` documents the proxy's routes and audio-streaming paths (inputs/outputs with a flow diagram), and `docs/player/architecture/` gives every worker class and player class its own page — overview plus a mermaid flow diagram of its inputs and outputs, cross-linked across the pipeline
- Moves every SXM request onto the edge-gateway API the SXM web player uses; the legacy `player.siriusxm.com` API is no longer contacted
- Live channels tune the way the web player does, which brings back channels the legacy API could no longer tune (SiriusXM Turbo, for example)
- Live playlists are a sliding window over the newest 30 segments, with segments listed under `live/<channel guid>/<stream>/` and keys named `/key/<key-id>`
- `get_now_playing` and `update_handler` hand out SXM's live timeline as the web player gets it (`episodes` and `items`), which `XMLiveChannel.from_dict` takes as is; `update_handler` gets fresh data on every playlist reload, about every 10 seconds
- `get_channels` and the other lineup methods return the new API's catalog entries (`entity` and `decorations`), which `XMChannel.from_dict` takes as is
- The models follow the new payloads: `XMImage` (`name`, `url`, `width`, `height`) replaces `XMArt`, shows and episodes carry a single `title`, `XMChannel` gains `genre`, and `XMLiveChannel` carries the channel's `guid` instead of its `id`
- `favorite_channels` and `XMChannel.is_favorite` are the channels saved to the account's library
- `authenticate()` no longer raises: it returns `False` when SXM rejects the login or cannot be reached, and session tokens renew on their own afterwards
- Removes `region`, `RegionChoice`, `--region` and `SXM_REGION`: the new API takes no region
- `SXMClientAsync.username` and `password` are read-only, as they are on `SXMClient`
- Back-to-back sync client calls no longer reuse a connection from the previous call's event loop, which made their first attempt fail
- Sync client calls now share one event loop and HTTP connection pool instead of starting a new thread, event loop and connection per call, which made episode downloads pay a fresh TLS handshake per segment
- `sxm episodes download` prefetches several segments in parallel and shows the average download speed in its progress bar
- Closing a client whose event loop has already closed (right after the sync `iter_channels()`, for example) no longer raises `Event loop is closed`
- Worker shutdown and failure logs classify expected stops as info instead of `died unexpectedly` errors, playlist fetch errors log the exception repr (httpx errors can have an empty message), and the noisy XTRA metadata-update debug line is gone
- The archiver tolerates a stalled stream buffer for three consecutive passes (about 30 minutes) before resetting the channel, instead of resetting it after a single upstream playlist jump
- XTRA channels keep playing when SXM's clip rotation repeats a clip id: a clip is only deduplicated while a copy is queued or has not played out, so a revisited clip queues again instead of freezing the playlist, and a peek that only returns already-queued clips keeps its rotated sequence token instead of retuning
- A segment SXM refuses with `401`/`403` no longer wastes five retries or surfaces as a proxy `500`: `get_segment` raises `SegmentRetrievalException` right away, the proxy answers `503` (or skips the segment on a continuous stream), the warning names the segment path, and XTRA channels drop their lapsed clip urls so the next playlist tunes fresh ones
- `probe_duration` probes again: ffprobe was handed ffmpeg's `-nostdin`, which it rejects, so every archive chunk reported unmeasurable and splice windows fell back to the filename's promise; the probe now detaches stdin instead
- The main loop no longer restarts the SXM client over an ffmpeg HLS segment index that happens to be `503`: only real HTTP-status phrasing (`HTTP error 503 Service Unavailable`, `Server returned 503`) triggers the reset, so a failed segment no longer tears down every stream worker
- Removes `HLS_AES_KEY`, `AuthenticationError`, `ConfigurationError`, `get_configuration()`, `configuration`, `urls`, `sxmak_token`, `gup_id`, `get_hls_root()`, `get_primary_hls_root()`, `get_secondary_hls_root()`, `is_session_authenticated` and the proxy's `/key/1` route
- Removes the models and fields only the legacy API filled in: `XMArt`, `XMCategory`, `XMHLSInfo`, `XMPosition`, `XMChannel.streaming_name`, `sort_order`, `url` and `categories`, `XMCut.cut_type`, `XMSong.itunes_id`, the `medium_title`, `long_title` and description fields of shows and episodes, and `XMLiveChannel.id`, `hls_infos`, `custom_hls_infos`, `tune_time`, `primary_hls`, `secondary_hls`, `set_stream_quality()` and `set_hls_roots()`
- Drops the `ua-parser` dependency
- Drops the `make-it-sync` dependency

## 0.2.8 (2021-07-24)

- Precache m3u8 playlists

## 0.2.7 (2021-07-23)

- Adds caching of HLS chunks to HLS proxy to make it more resilient to network issues
- HLS chunk caching can be disabled with `-n` or `--no-precache`
- Speeds up `XMLiveChannel.get_latest_cut`

## 0.2.6 (2021-07-17)

- Fixes secondary HLS URL generation

## 0.2.5 (2021-07-16)

- Pulls `tune_time` from `wallClockRenderTime`
- Adds `primary_hls` and `seconary_hls`
- Adds quality selection
- Overhauls time/datetime management
- Adds automatic failover to secondary HLS

## 0.2.4 (2021-07-15)

- Fixes pydantic issue in `XMLiveChannel`
- Adjusts selected HLS stream to (hopefully) fix `radio_time`
- Switches HTTP server to using `aiohttp`
- Adds `SXMClientAsync`

## 0.2.3 (2021-07-15)

- Splits typer params out into seperate variables

## 0.2.2 (2021-07-15)

- Adds type stubs

## 0.2.0 (2021-07-15)

- Fixes authentication (thanks @Lustyn)
- Replaces setuptools with filt
- Replaces click with typer
- Replaces requests with httpx
- Updates linting
- Replaces TravisCI with Github Actions
- Adds Pydantic for SXM models

## 0.1.0 (2018-12-25)

- First release on PyPI.

## sxm-player (pre-merge)

The player shipped as a separate `sxm-player` distribution before it merged
into this package. Its release history:

### 0.2.5 (2021-07-30)

- Fixes log_file option
- Updates requirements

### 0.2.4 (2021-07-23)

- Adds args from latest `sxm`
- Improves performance on `PlayerState.get_channel`

### 0.2.3 (2021-07-17)

- Adds env var for `CLIPlayer` `channel-id`: `SXM_CLI_CHANNEL_ID`
- Adds env var for `CLIPlayer` `filename`: `SXM_CLI_FILENAME`

### 0.2.2 (2021-07-17)

- Adds env var for `player_class`: `SXM_PLAYER_CLASS`

### 0.2.1 (2021-07-17)

- Adds missing py.typed to add stubs
- Renames `queue.Event` enum to `queue.EventTypes`

### 0.2.0 (2021-07-15)

- Replaces setuptools with flit
- Updates linting
- Replaces TravisCI with Github Actions
- Replaces requests with httpx
- Replaces click with typer
- Adds Pydantic `PlayerState`, `Song` and `Episode` models
- Updates for `sxm==0.2.5` client

### 0.1.0 (2018-12-25)

- First release on PyPI.
