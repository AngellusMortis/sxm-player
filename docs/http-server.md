# HTTP Server

The HTTP server is the proxy at the heart of both `sxm server` and
`sxm player`: one aiohttp application that exposes the SXM API to local
clients as a unified [`/api/channels/`](usage.md#http-proxy-server) API,
so that any player — VLC, ffmpeg, mpd, a browser — can listen to SXM
without talking to SXM itself. The routes live on the
`SXMRequestHandler` class in `sxm.api.http`, built on the routing
machinery in `sxm.api.routing`; the same handler powers:

- **`sxm server`** — the bare proxy, supervised but with no player or
  archiver attached (see [Server Worker](player/architecture/server-worker.md))
- **`sxm player`** — the same proxy embedded in the player's server
  worker, feeding its recorder pipeline
- **`run_http_server`** — a library entry point with no supervision at
  all, for embedding in your own application

## Routes

| Route | Purpose |
| ----- | ------ |
| `GET /api/channels/` | The full channel lineup, including XTRA channels |
| `GET /api/channels/{channel_id}/` | Catalog data for one channel |
| `GET /api/channels/{channel_id}/now-playing/` | Live now-playing data for one channel |
| `GET /api/channels/{channel_id}/live.m3u8` | The HLS playlist for one channel |
| `GET /api/channels/{channel_id}/live.aac` | Continuous decrypted AAC audio for one channel |
| `GET /api/channels/{channel_id}/live.mp3` | The AAC stream transcoded to MP3 — needs `ffmpeg` |
| `GET /api/channels/{channel_id}/{segment}` | Catch-all proxy for the HLS segments behind the playlists |
| `GET /key/{key_id}/` | The AES key for segment decryption — deliberately unprefixed, because served playlists embed absolute `/key/<id>` URIs |
| `GET /api/docs/` | Swagger UI browsing the schema |
| `GET /api/docs/openapi.json` | The OpenAPI 3.0 schema of every route above except the docs' own |

Each route has exactly one canonical URL: directories and documents carry
a trailing slash and a missing one answers a `308 Permanent Redirect`,
while audio files (`live.m3u8`, `live.aac`, `live.mp3`) never take a
trailing slash and a slashed file URL is a plain `404`.

The schema at `/api/docs/openapi.json` documents every `/api/` endpoint,
generated from the same pydantic models the CLI and HTTP API share, and
a test pins the schema to the handler's route table so the two cannot
drift apart.

## How it works

Every request travels through the same pipeline: match the path to a
route, resolve the channel, then either render catalog data as JSON or
stream audio. Audio streaming differs per route:

- **`live.m3u8`** — tunes the channel upstream, fetches the live
  playlist, rewrites its segment and key URIs to point at the proxy, and
  serves a sliding window over the newest 30 segments. With `precache`
  enabled a background loop keeps the newest segments warm.
- **`live.aac`** — reads the upstream HLS segments, decrypts each
  AES-128 segment, and writes one continuous ADTS stream. The stream
  joins a few segments behind the live edge so each one is complete
  before it is decrypted.
- **`live.mp3`** — pipes the same decrypted AAC into a spawned
  `ffmpeg` process (one per listener) that transcodes to MP3 at the
  configured stream quality's bitrate. Without `ffmpeg` on the `PATH`
  the route answers `404` and a console warning explains how to enable
  it.

Both continuous streams can embed icecast **ICY metadata**: a listener
sending `Icy-MetaData: 1` receives an `icy-metaint` header and a
`StreamTitle` block every 16000 bytes carrying the current song's artist
and title.

```mermaid
flowchart TD
    subgraph clients["Local clients (VLC, ffmpeg, mpd, browser…)"]
        A["HLS player<br />m3u8 + segments + key"]
        B["Raw audio player<br />live.aac / live.mp3"]
        C["Metadata reader<br />channels + now-playing JSON"]
    end

    subgraph proxy["SXMRequestHandler (aiohttp)"]
        R["Route dispatch<br />trailing-slash middleware"]
        J["Catalog + now-playing<br />JSON payloads"]
        P["Playlist rewriter<br />key + segment URI mapping"]
        S["Segment proxy<br />precache loop"]
        D["AES-128 decrypt + ADTS join<br />continuous AAC writer"]
        K["AES key endpoint<br />/key/{key-id}/"]
    end

    subgraph upstream["SXM edge gateway"]
        U1["Login + session tokens"]
        U2["Channel catalog + live data"]
        U3["HLS playlists"]
        U4["Encrypted AAC segments"]
    end

    F["ffmpeg subprocess<br />AAC → MP3, one per listener<br />404 when missing"]
    I["ICY metadata<br />StreamTitle blocks"]

    A -->|"GET /api/channels/{id}/live.m3u8"| R --> P
    A -->|"GET /api/channels/{id}/{segment}"| R --> S
    A -->|"GET /key/{key-id}/"| R --> K
    B -->|"GET /api/channels/{id}/live.aac"| R --> D
    B -->|"GET /api/channels/{id}/live.mp3"| R --> F
    C -->|"GET /api/channels/{id}/…"| R --> J
    B <-.-> I

    P -->|"tune + fetch playlist"| U3
    S -->|"fetch segments"| U4
    D -->|"fetch + decrypt segments"| U4
    K -->|"fetch AES keys"| U3
    J -->|"login + catalog"| U1
    J -->|"live data"| U2
```

### Audio paths

The decryption path deserves a note: SXM serves HLS segments as
AES-128-encrypted AAC. A compliant HLS player fetches `/key/{key-id}/`
and decrypts on its own — that is why the key endpoint exists and stays
unprefixed. The `live.aac` and `live.mp3` routes instead decrypt in the
proxy, so players without HLS or AES support can still listen.

## Where to go next

- [Usage: HTTP Proxy Server](usage.md#http-proxy-server) — how to run
  the proxy and point players at it
- [Server Worker](player/architecture/server-worker.md) — how the
  player supervises this handler and what events it publishes
- [Player Architecture](player/architecture/index.md) — the full player
  the proxy is embedded in
