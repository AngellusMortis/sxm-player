# Edge-Gateway Modernization Plan

Findings and implementation notes for moving `sxm` onto the newer
edge-gateway API that backs the SXM web player (`api.edge-gateway.siriusxm.com`),
reverse-engineered from the web player bundle and verified with live probes
and a HAR capture on 2026-12-15/16. Both phases are **implemented**: Phase 1
brought the unified channel catalog and XTRA channels (listing + playback),
and Phase 2 moved login, linear playback, and live metadata over, so `sxm` no
longer contacts the legacy Everest API at all; see
"Phase 2: full Everest removal". A cleanup pass after Phase 2 then removed
the Everest data shapes that were still handed out and split `client.py` up;
see "Cleanup" in the implementation map.

Closes [issues.md](issues.md) #2 and supersedes #1.

## Background

The legacy Everest REST API (`player.siriusxm.com/rest/v2/...`) is what `sxm`
was built on: login, session resume, configuration, live-channel metadata,
and linear HLS streams. Its `ChannelListing` module only returns the linear
lineup, and the web player stopped using it altogether in favor of the
edge-gateway API, which exposes the unified catalog (linear **plus** XTRA
channels) and both playback flows. Phase 1 moved the catalog and XTRA
playback onto the edge gateway while live linear playback kept flowing
through Everest; Phase 2 moved the rest.

## Auth chain

All edge-gateway calls need a Bearer access token. The chain the web player
runs (and `sxm` now mirrors in `SXMClientAsync._authenticate_edge`):

1. `POST /device/v2/devices` — register a browser device, body
   `{"devicePlatform": "web-desktop", "deviceAttributes": {"browser": {}}`,
   `"grantVersion": "v2", "tenant": "sxm"}`; response carries a device grant.
2. `POST /session/v1/sessions/anonymous` — exchange the device grant
   (Bearer) for an anonymous `accessToken`. Enough for the catalog.
3. `POST /identity/v1/identities/authenticate/password` — upgrade with
   credentials. **The username key is `handle`**, not `username`:
   `{"handle": ..., "password": ...}` against the anonymous token; returns an
   identity grant.
4. `POST /session/v1/sessions/authenticated` — exchange the identity grant
   for the authenticated `accessToken` (used for playback).

Notes:

- Failure at step 3/4 falls back to the anonymous token, so the catalog keeps
  working; playback entitlement is what actually needs the upgrade.
- Tokens expire (the response carries `accessTokenExpiresAt`, ISO 8601);
  `sxm` caches the token until 2 minutes before expiry and logs in again on a
  401. A missing or garbage Bearer gets a 401 with an empty body.
- A 403 means two different things on the playback endpoints. With an
  anonymous token it has an empty body and says the call wants the
  authenticated session; `sxm` then tries the login again, at most once a
  minute so a rejected password is not hammered. With an authenticated token
  it carries `{"code": "playbackServicesTeam.playbackService.not-entitled"}`
  and says the account may not play that channel; logging in again does not
  help, so `sxm` passes it through.
- Probing the browse endpoints without a session returns 403 — the free
  holiday-listening event did **not** open them anonymously.

## Unified channel catalog (browse)

`GET /browse/v1/pages/curated-grouping/<PAGE_ID>/containers/<CONTAINER_ID>?q=<q>`
with the ids the web player uses baked in as constants
(`BROWSE_ALL_CHANNELS_PAGE_ID`, `BROWSE_ALL_CHANNELS_CONTAINER_ID`,
`BROWSE_ALL_CHANNELS_SET_ID`). Response root is `"container"` (the page
endpoint root is `"page"` — don't mix them up).

The `q` parameter is the base64 of a ViewInput JSON blob:

- `"1." + base64url(ViewInput JSON, no padding)`
- pagination lives **per set**: `sets.<SET_ID>.pagination.offset.setItemsOffset`
  / `setItemsLimit`; the top-level `offset` is silently ignored
- `setItemsLimit` above 100 errors — page 100 at a time
- filters: `filter.one.filterId`; unknown filter ids are a **silent no-op**
  (200 with the unfiltered lineup). Web player ids: top level
  `all`/`music`/`talk`/`sports`/`in-library`, genres like `music--rock`
  (see the enums in `src/sxm/models.py`; genre slugs do not derive from
  display names)
- sorts: `sets.<SET_ID>.sort.sortId`, one of `ALPHABETICAL_ASC`,
  `CHANNEL_NUMBER_ASC`, `RECENTLY_PLAYED`; unknown sort ids 400
- constraints: `supportedEntityTypes` (fixed list the player sends) and
  `locale: en-US`

Pagination size comes back per set as `pagination.offset.size` (the full
lineup count, not the page count). Live totals when probed: **763 items =
472 linear + 291 XTRA** (the Everest legacy listing had only 245).

## XTRA playback

XTRA channels are not live streams. Playback is a clip-queue flow:

- `POST /playback/play/v1/tuneSource` with
  `{"id": <guid>, "type": "channel-xtra", "manifestVariant": "FULL",
"trackResumeSupported": true, "hlsVersion": "V3", "mtcVersion": "V2"}` —
  seeds the queue with a few clips plus a `sequenceToken`.
  `manifestVariant: "WEB"` returns a phantom manifest that 404s; the web
  player sends `FULL`.
- `POST /playback/play/v1/peek` with the previous `sequenceToken` +
  `sourceContextId` — hands back the next clip and a new token. Repeat tunes
  do **not** advance the queue; peek is the advancement path.
- Each clip response lists stream urls (pick the `isPrimary` one); the master
  playlist carries `256k`/`96k`/`64k`/`32k` renditions named
  `<sid>_<quality>_v3/...` — there is no 128k rendition, so `QualitySize`
  maps 256k→256k, 128k→96k, 64k→64k.
- Clip manifests/segments are pre-signed and need **no** auth headers.
- `GET /playback/key/v1/<keyId>` — the per-clip AES-128 key (base64 in the
  response). **Requires the Bearer token** (401 without it).
- Original clip playlists declare one `#EXT-X-KEY` with no `IV` attribute:
  per the HLS spec the IV is then the segment's media sequence number. When
  `sxm` restitches clips into a sliding window it emits an explicit key line
  per segment with the **original per-clip index** as the IV.
- Requires the **authenticated** session; anonymous tokens can browse but
  cannot tune.

## Image CDN

Browse items reference images by relative keys. The image server rejects
bare keys; build `EDGE_IMAGE_BASE +
base64({"key": <key>, "edits": [resize, format]})`, like the web player does.

## Implementation map (done)

Phase 1:

- `src/sxm/client.py` — edge auth chain, token cache, browse fetch/iterate
  with retry, `get_channels`/`get_xtra_channels` (+ `iter_*`), filters and
  sort parameters, `XtraPlaybackState` (tune/peek queue + stitched timeline),
  sliding-window playlist builder, `get_playback_key`, XTRA-aware
  `get_playlist`/`get_segment`. Sync `SXMClient` mirrors everything.
- `src/sxm/models.py` — `ChannelSort`, `ChannelType`, `MusicChannelType`,
  `TalkChannelType`, `SportsChannelType`, `XMChannel.is_xtra`.
- `src/sxm/http.py` — `/key/<id>` route, XTRA segments in `/channels/` and
  precache.
- Tests: edge-shaped `FakeSXM` serving device/session/auth, paginated
  browse, tune/peek/key, and clip manifests/segments.

Phase 2:

- `src/sxm/client.py` — `login`/`authenticate`/`is_logged_in` run on the edge
  token; one `_tune_source()` for linear and XTRA; a `LinearPlaybackState`
  per channel (stream urls, their expiry, the last playlist served);
  `_trim_live_playlist()` for the live-edge window; `get_segment` resolves
  `live/<guid>/<stream>/...` paths; `get_now_playing` runs on `liveUpdate`
  with the lookAround fallback and maps the result back into the legacy
  response shape, so `models.py` is untouched. Everything Everest is gone:
  `get_configuration`, the cookie properties, the HLS root getters,
  `HLS_AES_KEY`, `REST_V2_FORMAT`, `AuthenticationError`, and
  `ConfigurationError`.
- `src/sxm/http.py` — the `/key/1` route is gone (the generic `/key/<id>`
  route serves linear keys too) and the precache loop follows `live/`
  segments.
- Tests: `FakeSXM` is edge-only and also serves linear tunes, both stream
  packagings, `liveUpdate`, and the lookAround feed.

Cleanup (after Phase 2):

- `src/sxm/models.py` — rebuilt on the edge payloads. `XMChannel.from_dict`
  reads a browse item and `XMLiveChannel.from_dict` a liveUpdate response;
  `XMImage` (`name`, `url`, `width`, `height`) replaces `XMArt`. The
  Everest-only models and fields are gone (`RegionChoice`, `XMArt`,
  `XMCategory`, `XMHLSInfo`, `XMPosition`, the HLS members of
  `XMLiveChannel`), and so is the adapter that mapped edge data back into
  Everest shapes.
- `src/sxm/client.py` — down to the two public clients (under 900 lines).
  The rest moved into modules the clients call: `session.py` (`SXMSession`:
  the HTTP session per event loop, the login chain and token cache,
  authorized requests, and the metronome), `catalog.py` (browse),
  `playback.py` (`tuneSource` and keys), `linear.py` and `xtra.py` (playback
  state, playlists, and segment urls), `now_playing.py` (`liveUpdate` and
  the lookAround fallback), and `utils.py`. `region`,
  `is_session_authenticated`, and the user agent parsing that only fed
  Everest's device info are gone, and with the last one the `ua-parser`
  dependency.
- `src/sxm/http.py` — the segment recovery wrapper that could never fire is
  gone.
- Tests: the fixtures are real edge payloads (`channels.json` with seven
  catalog entries, `live_update.json`), stripped of everything that is
  specific to an account.

## Web player API surface (full session, 2026-12-16 HAR + live probe)

A complete web-player session (login, catalog browsing, filters, linear
tune, XTRA tune, ~12 min of playback) makes **zero requests to Everest**
(`player.siriusxm.com` is absent from the HAR). Everything the player does
runs on `api.edge-gateway.siriusxm.com` plus three streaming hosts:

- `live-*-prod-device.streaming.siriusxm.com` — live HLS manifests/segments
  for both the primary and the secondary stream (host rotates:
  `live-ftc`/`live-akc`); `feed-*-prod-device` serves the XTRA clips
- `lookaround-cache-prod.streaming.siriusxm.com` — per-channel
  now-playing "cuts" and episode lists
- `settings.client-config.siriusxm.com` — static client boot config

A live probe (run 2026-12-16) reproduced the entire linear chain with sxm's
own device-registration auth and no Everest:
device grant → anonymous session → identity password (`handle` key) →
authenticated session → `tuneSource` (channel-linear, WEB) → master →
`256k_slide_long.m3u8` → key fetch → segment download → AES-CBC decrypt
(decrypted payload starts with an ID3 header followed by ADTS audio).

## Phase 2: full Everest removal (implemented)

Policy call (2026-12-16): since the web player no longer uses Everest at
all, `sxm` should drop it too — an unused-by-the-official-client API is a
breakage/blocking risk. Everything below is verified against the HAR and
live probes, and the finished client was checked end to end against live SXM
through the proxy: Octane, SiriusXM Turbo, and an XTRA channel all served
playlists, keys, and segments that decrypt to audio.

### Endpoint map (Everest → edge)

| Everest piece                                                           | Edge replacement                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| ----------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `login` (`modify/authentication`)                                       | edge auth chain, shared with browse/XTRA (device v2 → anon → identity password → authenticated session)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `authenticate` (`resume`)                                               | re-run the auth chain; tokens cached until 2 min before `accessTokenExpiresAt`, re-auth on 401 (see the 403 notes under the auth chain)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `is_logged_in` (SXMAUTHNEW cookie)                                      | token-validity check against the cached edge token. **Supersedes issues.md #1** — no cookies exist in the edge flow, so the SXMDATA cookie fix is moot                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `gup_id` / `sxmak_token` (cookies)                                      | gone; a single Bearer token covers everything                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `get_configuration` (HLS roots `Live_Primary_HLS`/`Live_Secondary_HLS`) | dropped entirely — `tuneSource` returns stream URLs directly. (`configservice/v2/applications/sxm_web_prod/configs/<ver>` exists and carries an endpoint-href map, but hardcoding paths is fine; we already hardcode browse paths)                                                                                                                                                                                                                                                                                                                                                                                                  |
| linear tune module (`_get_playlist_url`)                                | `POST /playback/play/v1/tuneSource` with `{"id": <guid>, "type": "channel-linear", "manifestVariant": "WEB", "trackResumeSupported": false, "hlsVersion": "V3", "mtcVersion": "V2"}` — same endpoint XTRA already uses, just `channel-linear` + `WEB` (WEB 404s for XTRA; FULL works for both, the player sends WEB for linear). This also fixes the channels the Everest module rejected with 309 (see findings)                                                                                                                                                                                                                   |
| linear HLS (na.siriusxm.com/Akamai + `/key/1` shared key)               | primary URL from `tuneSource` → master `mv_long.m3u8` → `<q>/<q>_slide_long.m3u8` variants; segments are relative to the **variant** directory and presigned (no auth headers needed)                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| AES key (`/key/1` + hardcoded `HLS_AES_KEY`)                            | `GET /playback/key/v1/<keyId>` (Bearer required) — the generic `/key/<id>` proxy route added for XTRA already serves this shape                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `get_now_playing` (liveChannelData module)                              | initial: `streams[0].metadata.live` (`episodes` + `items`) rides in the tuneSource response; ongoing: `POST /playback/play/v1/liveUpdate` `{"channelId", "startTimestamp", "endTimestamp"}` (both timestamps required; the player polls every 55 s with a window from the last response's `nextLiveUpdateStartTimestamp` to about a minute ahead, and the server ignores the window and returns the whole ~5 h timeline). Fallback for channels with an empty timeline: `lookaround-cache-prod…/playbackservices/v1/live/lookAround?delta=` returns per-channel `{cuts: [{name, artistName, validFrom, isAd}], shows}` with no auth |
| `updateFrequency` from tune module                                      | the shortest gap between `liveUpdate` refreshes, 5 s (`LIVE_UPDATE_INTERVAL`), so every playlist reload brings fresh data; the player's own cadence is 55 s                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| server time (implicit)                                                  | `GET /time/v1/metronome` → `{"time": <epoch ms>}`; not needed for liveUpdate after all (the window is ignored), so the local clock builds it                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| (new, optional) concurrency guard                                       | `GET /playback/stream-enforcement/v1/status` → `{"state": "ACTIVE"}`; consult on 409/403 playback failures. **Not implemented**                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |

Not needed by `sxm` (player-only): `interactive/v1/interactives` (fan
polls/free-form prompts), `ondemand/*` (podcast library), `account/v3`,
`profile/v3`, `subscription/v1`, `entitlement/v1` (returned 404 for our
account anyway), `user-event`, `telemetry`, `search/v1`, `configservice
.../configs/<ver>/me` (source of the `entitlementHash` query param the
player threads into on-demand/library/channel-guide calls — peek works
without it).

### Findings that shaped the implementation

- **Everest could not tune every channel**: SiriusXM Turbo (channel 41, guid
  `f936a498-…`) failed with message code **309 "Unavailable Now Playing
  Channel Id"** from the legacy live-channel module while channels like
  Octane worked. Since the lineup moved to the browse catalog,
  `XMChannel.id` holds the browse `texts.slug`, not the Everest tuning id
  (Turbo's is `9413`), and the legacy id appears nowhere in the browse
  response, so no lookup fix was possible. `tuneSource` takes the guid and
  Turbo plays through it, which rules out the entitlement explanation.
  Tests could not catch this class of bug: `FakeSXM` built the slug from the
  legacy `channelId`, so the fake equated the two ids by construction.
- **Linear keyIds are channel-static**: the probes and the user's browser
  HAR (different sessions, days apart) got the _same_ keyId (`963f1ef2-…`)
  and the same IV (`0x8AA8D6AF…`) for Octane; Turbo has its own
  (`a86bcff6-…`). The manifest carries an explicit IV, and one key line
  covers the whole playlist.
- **Linear has a real 128k rendition** (`128k/128k_slide_long.m3u8`),
  unlike XTRA (96k). `QualitySize` maps 1:1 for linear; the 96k fallback is
  for XTRA streams only. The primary master lists 128k first, so the
  variant is picked by name, not by position.
- **The slide playlist is a ~5 h rewind window** (1846 segments of 9.75 s
  when probed), not a tight live edge, with a single
  `#EXT-X-PROGRAM-DATE-TIME` at the top. Players start three segments from
  the end, but a playlist that size is ~80 KB per refresh, so `sxm` serves
  only the newest 30 segments.
- **The `secondary` stream is the Everest-era packaging, and it is
  encrypted** (`sec-1/AAC_Data/…`, no `enc/` path segment). Its key line
  names the all-zero keyId, which the key endpoint resolves to the shared
  key `sxm` used to hardcode as `HLS_AES_KEY`, and it has no `IV`
  attribute, so the IV is the segment's media sequence number. Segment
  names, sequence numbers, and the playlist layout (a date-time tag per
  segment, `#EXT-X-ALLOW-CACHE:NO`) all differ from the primary stream, so
  a player sees a discontinuity when `sxm` switches between the two.
- `validUntil` on stream URLs is ~24 h; retune (not just refetch the
  manifest) when the URLs lapse — the presigned path embeds session ids.
  Both streams' URLs are signed and carry their own `validUntil`.
- An unentitled channel still answers `liveUpdate` with a 200, and
  `liveUpdate` works without a prior tune; XTRA and unknown guids get a 404.
- **The web player learns of a new song late**: in a 20 min HAR capture of
  the player on Octane it polls `liveUpdate` every 55 s and the lookAround
  feed about every 30 s. The capture has no websocket and the playlists
  carry no cut tags, so those two polls are where cuts come from. A new
  song first showed up in a `liveUpdate` response 22–39 s after its start,
  and in lookAround 10–29 s after (once 69 s). SXM itself publishes a cut
  sooner: polling Octane every 3 s around two song changes first saw them
  3.4 s and 5.7 s after their start. Cuts run back to back, each starting
  within ~3 s of the previous one's `timestamp + duration`. A `liveUpdate`
  response is about 80 KB (about 14 KB gzipped).
- Streams now carry `mtc` (skip/restart/goLive) capabilities; `skipLimits`
  ride in the tune response. Out of scope, but they exist if skips are
  ever wanted.

### As built

- **Edge-native data**: `get_now_playing` and `update_handler` hand out
  the liveUpdate response as SXM sends it (`episodes` and `items`), and
  `get_channels` the browse items (`entity` and `decorations`). The models
  read both as they are. The timeline that rides along with a tune has no
  `id` or `type`, so the client fills them in, and a channel with an empty
  timeline gets its `items` from the lookAround feed (the cut's `name`,
  `artistName`, and `timestamp`, under an id made from the channel guid and
  the timestamp). Phase 2 first mapped all of this back into the Everest
  `now-playing-live` shape; the cleanup pass dropped that adapter.
- **Favorites**: the catalog only marks library channels when it is asked
  for the library. No item of the unfiltered catalog carries
  `addedTimeToLibrary`, while every item of the `in-library` filter does.
  Loading the lineup therefore makes a second, filtered catalog request and
  flags those guids (`XMChannel.is_favorite`, `favorite_channels`). Checked
  live against a library of three channels. The response for an empty
  library was not observed; an empty `sets` or `items` list ends the walk
  without a retry.
- **Proxy paths**: a linear playlist lists its segments as
  `live/<guid>/<primary|secondary>/<path relative to the variant playlist>`
  and its keys as `/key/<keyId>`. `get_segment` joins the relative path
  onto the directory of the variant url from the channel's latest tune, so
  paths out of an older playlist keep resolving after a retune.
- **Live edge**: playlists are cut down to the newest 30 segments
  (`WINDOW_SEGMENTS` in `linear.py`). The media sequence, the discontinuity
  sequence, the key lines, and a computed `#EXT-X-PROGRAM-DATE-TIME` carry
  across the cut.
- **Retunes**: a channel is tuned once, then again 120 s before
  `validUntil`, on `use_cache=False`, or when both streams stop answering
  (at most one tune per 30 s). A refused segment (401/403) marks the urls
  as lapsed.
- **Failover**: a playlist that fails on the selected stream is fetched
  from the other one, which then stays selected (`set_primary`). When both
  fail, the last playlist served goes out again. There is no per-segment
  failover because the two streams share no segment names.
- **Live metadata cadence**: the handler is fed from the tune response and
  then from `liveUpdate` on every playlist fetch that comes more than 5 s
  (`update_interval`) after the last refresh. A player reloads the playlist
  once per segment, so that is about every 10 s. Run live through the proxy
  with a playlist reload every 10 s, three new cuts on Octane reached the
  handler 4.7 s, 6.3 s and 10.8 s after they started. Nothing is fetched
  when no handler is registered.
- **Login semantics**: `authenticate()` and `login()` return a bool and
  never raise. A failure at any step of the chain (HTTP error, unreachable
  host, malformed body) reports False.
- **One HTTP session per event loop**: a pooled connection only works on
  the loop that opened it. The sync client runs every call on a loop of its
  own, and the proxy logs in before aiohttp starts the loop it serves from.
  A client that finds itself on another loop opens a new HTTP session there
  and keeps its session token, so there is still one login. Closing works
  the same way: `close_session()` closes a session on its own loop and lets
  go of one left behind on another. That used to raise
  `Event loop is closed` once the other loop was gone, as it is after a
  sync `iter_channels()`. The Everest client had the same flaw, hidden by
  its retry wrapper: the first attempt of a back-to-back sync call failed
  and the retry succeeded.

### Answered questions

- **Segment retention**: every segment in the ~5 h window downloads, and
  one that had aged ~1.5 h past the window still did, so the CDN keeps more
  than the playlist lists. The trim is about playlist size, not expired
  entries. A made-up segment or playlist name is a 404, while a tampered or
  truncated signed path is a 403, which is how `get_segment` tells a
  missing segment from lapsed urls.
- **Key/IV rotation**: none seen. Octane kept one keyId and IV across days
  and sessions. The trim carries any number of key lines, so a rotation
  inside the window would still play. `sxm` caches keys by id for the life
  of the client, which would only go stale if SXM changed a key without
  changing its id.
- **Region**: obsolete. The web player bundle talks to one gateway host
  with one tenant (`sxm`) for both countries; it derives the country from
  the page's hostname and uses it for localization, privacy, and legal
  text. `region`, `RegionChoice`, `--region`, and `SXM_REGION` were removed
  in the cleanup pass. Not verified against a Canadian account.

### Follow-ups (not done)

- **sxm-player** must drop `_ = self.sxm.configuration` in
  `workers/server.py` (the attribute is gone) and should check what
  `authenticate()` returns, since a failed login no longer raises. It has
  not been checked against the cleanup pass, and whatever it uses out of
  the following has to follow:
    - `region`, `RegionChoice`, and `is_session_authenticated` are gone
      (`is_logged_in` is the check that stays).
    - `get_now_playing` and `update_handler` payloads go straight into
      `XMLiveChannel.from_dict`, with no `moduleList` to unwrap.
    - `XMLiveChannel.id` is now `guid`, and `tune_time` and the HLS members
      are gone.
    - Art is an `XMImage` with `name`, `url`, `width`, and `height`. There
      is no `art_type`, `size`, or `platform` to match on, so
      `get_art_thumb_url` has to pick by name (`tile_aspect_1x1`, for
      example) or by dimensions.
    - Shows and episodes have one `title` in place of `medium_title` and
      `long_title`, and no descriptions.
    - `XMChannel.categories` became `genre`, and `streaming_name`,
      `sort_order`, and `url` are gone, as are `XMCut.cut_type` and
      `XMSong.itunes_id`.
    - Raw channel dictionaries are browse items (`entity` and
      `decorations`).
- The optional concurrency guard
  (`GET /playback/stream-enforcement/v1/status`) is not implemented.
- A refused segment reaches the player as a 500: the client's retry
  decorator turns `SegmentRetrievalException` into a `tenacity.RetryError`.
  Lapsed urls heal on the next playlist fetch.
- The precache loop walks a playlist from the top. For a linear channel
  that is the oldest of the 30 segments, ~5 min behind the live edge, so
  what it downloads is never requested; it also fetches the same segments
  again on every pass until 11 are cached, then parks. The loop predates
  Phase 2 and was further off target before it: at the default quality
  Everest served the whole 5 h window (1845 segments when measured).
- The lookAround fallback only knows a cut's title and artist (no album,
  art, or duration), and its `shows` are not mapped to episodes.
- XTRA `update_handler` payloads are still the raw tune/peek responses.
- Live data is asked for on every playlist reload: about six `liveUpdate`
  requests a minute against the web player's one, and a channel with an
  empty timeline fetches the whole lookAround feed (about 60 KB gzipped)
  each time as well. Asking only once the newest cut is due to end
  (`timestamp + duration`), with a slow poll behind it, should be as fresh
  on about two requests a minute.
- The sync client opens a new connection for every call. The previous
  call's connection and event loop (`make_it_sync` never closes its loops)
  are only released by garbage collection.
