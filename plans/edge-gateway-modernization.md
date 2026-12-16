# Edge-Gateway Modernization Plan

Findings and implementation notes for moving `sxm` onto the newer
edge-gateway API that backs the SXM web player (`api.edge-gateway.siriusxm.com`),
reverse-engineered from the web player bundle and verified with live probes
and a HAR capture on 2026-12-15/16. The XTRA-channel work (listing + playback)
and the unified channel catalog are **implemented** (Phase 1). Phase 2 — full
Everest removal — is planned below; see
"Phase 2: full Everest removal".

Closes [issues.md](issues.md) #2.

## Background

The legacy Everest REST API (`player.siriusxm.com/rest/v2/...`) still works
for login, session resume, configuration, live-channel metadata, and linear
HLS streams, but its `ChannelListing` module only returns the linear lineup.
The web player instead talks to the edge-gateway API, which exposes the
unified catalog (linear **plus** XTRA channels) and the XTRA playback flow.
Live linear playback (now-playing metadata + Akamai HLS) is unchanged and
still flows through Everest/CDN.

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
  `sxm` caches the token until 2 minutes before expiry, and re-authenticates
  on any 401/403 response.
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

## Web player API surface (full session, 2026-12-16 HAR + live probe)

A complete web-player session (login, catalog browsing, filters, linear
tune, XTRA tune, ~12 min of playback) makes **zero requests to Everest**
(`player.siriusxm.com` is absent from the HAR). Everything the player does
runs on `api.edge-gateway.siriusxm.com` plus three streaming hosts:

- `live-*-prod-device.streaming.siriusxm.com` — live HLS manifests/segments
  (host rotates: `live-ftc`/`live-akc`; `feed-akc` served the secondary
  unencrypted stream)
- `lookaround-cache-prod.streaming.siriusxm.com` — per-channel
  now-playing "cuts" and episode lists
- `settings.client-config.siriusxm.com` — static client boot config

A live probe (`.cache/probe/linear_probe.py`, run 2026-12-16) reproduced the
entire linear chain with sxm's own device-registration auth and no Everest:
device grant → anonymous session → identity password (`handle` key) →
authenticated session → `tuneSource` (channel-linear, WEB) → master →
`256k_slide_long.m3u8` → key fetch → segment download → AES-CBC decrypt
(decrypted payload starts with an ID3 header followed by ADTS audio).

## Phase 2: full Everest removal (planned, not implemented)

Policy call (2026-12-16): since the web player no longer uses Everest at
all, `sxm` should drop it too — an unused-by-the-official-client API is a
breakage/blocking risk. Everything below is verified against the HAR and
the live probe; endpoint shapes go here before any code changes.

### Endpoint map (Everest → edge)

| Everest piece                                                           | Edge replacement                                                                                                                                                                                                                                                                                                                                                                                                    |
| ----------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `login` (`modify/authentication`)                                       | edge auth chain — already implemented for browse/XTRA (device v2 → anon → identity password → authenticated session)                                                                                                                                                                                                                                                                                                |
| `authenticate` (`resume`)                                               | re-run the auth chain; tokens cached until 2 min before `accessTokenExpiresAt`, re-auth on 401/403 — already implemented                                                                                                                                                                                                                                                                                            |
| `is_logged_in` (SXMAUTHNEW cookie)                                      | token-validity check against the cached edge token. **Supersedes issues.md #1** — no cookies exist in the edge flow, so the SXMDATA cookie fix is moot once this lands                                                                                                                                                                                                                                              |
| `gup_id` / `sxmak_token` (cookies)                                      | gone; a single Bearer token covers everything                                                                                                                                                                                                                                                                                                                                                                       |
| `get_configuration` (HLS roots `Live_Primary_HLS`/`Live_Secondary_HLS`) | drop entirely — `tuneSource` returns stream URLs directly. (`configservice/v2/applications/sxm_web_prod/configs/<ver>` exists and carries an endpoint-href map, but hardcoding paths is fine; we already hardcode browse paths)                                                                                                                                                                                     |
| linear tune module (`_get_playlist_url`)                                | `POST /playback/play/v1/tuneSource` with `{"id": <guid>, "type": "channel-linear", "manifestVariant": "WEB", "trackResumeSupported": false, "hlsVersion": "V3", "mtcVersion": "V2"}` — same endpoint XTRA already uses, just `channel-linear` + `WEB` (WEB 404s for XTRA; FULL works for both, the player sends WEB for linear). **Now urgent**: the Everest module rejects browse-slug ids with 309 (see findings) |
| linear HLS (na.siriusxm.com/Akamai + `/key/1` shared key)               | primary URL from `tuneSource` → master `mv_long.m3u8` → `<q>/<q>_slide_long.m3u8` variants; segments are relative to the **variant** directory and presigned (no auth headers needed)                                                                                                                                                                                                                               |
| AES key (`/key/1` + hardcoded `HLS_AES_KEY`)                            | `GET /playback/key/v1/<keyId>` (Bearer required) — the generic `/key/<id>` proxy route added for XTRA already serves this shape                                                                                                                                                                                                                                                                                     |
| `get_now_playing` (liveChannelData module)                              | initial: `streams[0].metadata.live.episodes` rides in the tuneSource response; ongoing: `POST /playback/play/v1/liveUpdate` `{"channelId", "startTimestamp", "endTimestamp"}` (player polls ~60–90 s windows). Song-level cuts: `lookaround-cache-prod…/playbackservices/v1/live/lookAround?delta=` returns per-channel `{cuts: [{name, artistName, validFrom, isAd}], shows}` — same shape the old `Playlist` used |
| `updateFrequency` from tune module                                      | derive from `#EXT-X-TARGETDURATION` (10 s) / the liveUpdate cadence                                                                                                                                                                                                                                                                                                                                                 |
| server time (implicit)                                                  | `GET /time/v1/metronome` → `{"time": <epoch ms>}` for building liveUpdate windows                                                                                                                                                                                                                                                                                                                                   |
| (new, optional) concurrency guard                                       | `GET /playback/stream-enforcement/v1/status` → `{"state": "ACTIVE"}`; consult on 409/403 playback failures                                                                                                                                                                                                                                                                                                          |

Not needed by `sxm` (player-only): `interactive/v1/interactives` (fan
polls/free-form prompts), `ondemand/*` (podcast library), `account/v3`,
`profile/v3`, `subscription/v1`, `entitlement/v1` (returned 404 for our
account anyway), `user-event`, `telemetry`, `search/v1`, `configservice
.../configs/<ver>/me` (source of the `entitlementHash` query param the
player threads into on-demand/library/channel-guide calls — peek works
without it).

### Findings that shape the implementation

- **Everest linear tune is already breaking live (observed 2026-12-16):**
  SiriusXM Turbo (channel 41, guid `f936a498-…`) fails to tune with
  message code **309 "Unavailable Now Playing Channel Id"** from the
  legacy live-channel module, while channels like Octane still work.
  Cause: since the lineup moved to the browse catalog, `XMChannel.id`
  holds the browse `texts.slug`, not the Everest tuning id (`_browse_item_to_channel_dict`
  maps `channelId <- slug`). Turbo's legacy Everest id is `9413` (a
  numeric string); channels whose slug happens to coincide with an
  Everest id (Octane → `octane`) tune fine and masked this during the
  live playback verification. The legacy id appears nowhere in the
  browse response, so **no lookup fix is possible** — linear
  playback via Everest is dead-ended for every channel whose slug
  differs from its Everest id. Caveat noted: if Turbo also fails in
  the official web player, an account-entitlement problem for that XL
  channel would be the alternative explanation (check
  `channel.is_available` / browse `unentitled` decoration). The
  `tuneSource` flow below is the durable fix. Tests cannot catch this
  class of bug: `FakeSXM._to_browse_item` builds the slug from the
  legacy `channelId`, so the fake equates the two ids by construction.

- **Linear keyIds look channel-static**: the probe and the user's browser
  HAR (different sessions, days apart) got the _same_ keyId (`963f1ef2-…`)
  and the same IV (`0x8AA8D6AF…`) for Octane. The manifest carries an
  explicit IV; still fetch the key via the API — it may rotate even if the
  id is stable.
- **Linear has a real 128k rendition** (`128k/128k_slide_long.m3u8`),
  unlike XTRA (96k). `QualitySize` maps 1:1 for linear; keep the XTRA
  96k fallback for XTRA streams only.
- **The slide playlist is a ~5 h rewind window** (~1850 segments of 9.75 s
  each), not a tight live edge. Old segments 404 once the CDN ages them
  out, so the proxy must trim to the last ~N segments (live edge) when
  restitching — otherwise players stall on expired entries. The XTRA
  sliding-window logic is the template; linear just trims instead of
  stitching clips.
- **The `secondary` stream URL is unencrypted** (`sec-1/AAC_Data/…`, no
  `enc/` path segment, zero keyId). Optional simplification path: proxy
  the secondary stream and skip AES handling for linear entirely. The
  player uses the encrypted primary; matching it is the safer default.
- `validUntil` on stream URLs is ~24 h; retune (not just refetch the
  manifest) when the URLs lapse — the presigned path embeds session ids.
- Streams now carry `mtc` (skip/restart/goLive) capabilities; `skipLimits`
  ride in the tune response. Out of scope, but they exist if skips are
  ever wanted.

### Implementation sketch

- `client.py`: retarget `login`/`authenticate`/`is_logged_in` at the edge
  chain (thin wrappers or removal); replace the Everest tune module with
  `tuneSource` (sharing one `_tune_source()` helper for linear + XTRA);
  `get_playlist`/`get_segment` switch to the slide-manifest flow; port
  `get_now_playing` to `metadata.live` + `liveUpdate` (fall back to
  lookaround cuts for song granularity); drop `get_configuration`, the
  cookie properties, `HLS_AES_KEY`, and `REST_V2_FORMAT`.
- `http.py`: linear playlist route serves the trimmed slide window;
  `/key/<id>` already serves both linear and XTRA keys unchanged; segment
  route is a plain presigned passthrough (no more token params).
- Tests: teach `FakeSXM` linear `tuneSource` + slide manifests +
  shared/expired-segment behavior; keep an eye on the py3.9-era stubs when
  deleting the Everest plumbing.
- Docs: usage.md auth/endpoint notes; HISTORY.md entry.

### Open questions

- How far back segments stay downloadable on the streaming host
  (trim heuristic; probe older entries when implementing).
- Whether the static IV/key pair ever rotates mid-stream — watch for
  decryption glitches during long listens.
- Whether region selection (the old `app-region` config param) has an
  edge equivalent — no region parameter appears anywhere in the player's
  requests, so it may simply be obsolete.
