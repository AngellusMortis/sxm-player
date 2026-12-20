# HTTP Server

The HTTP server is the proxy at the heart of both `sxm server` and `sxm player`: one aiohttp application that exposes the SXM API to local clients as a unified [`/api/channels/`](usage.md#http-proxy-server) API, so that any player — VLC, ffmpeg, mpd, a browser — can listen to SXM without talking to SXM itself. The routes live on the handler classes in `sxm.api.http` (`channels`, `key`, `shows`, `episodes` and `docs`), built on the routing machinery in `sxm.api.routing` and assembled by `make_apis`, `make_http_dispatcher` and `make_http_application`; the same handlers power:

- **`sxm server`** — the bare proxy, supervised but with no player or archiver attached (see [Server Worker](player/architecture/server-worker.md))
- **`sxm player`** — the same proxy embedded in the player's server worker, feeding its recorder pipeline
- **`run_http_server`** — a library entry point with no supervision at all, for embedding in your own application

## Routes

| Route                                         | Purpose                                                                                                                              |
| --------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| `GET /api/channels/`                          | The full channel lineup, including XTRA channels; supports `channel_type` and `sort` filters                                         |
| `GET /api/channels/{channel_id}/`             | Catalog data for one channel                                                                                                         |
| `GET /api/channels/{channel_id}/now-playing/` | Live now-playing data for one channel                                                                                                |
| `GET /api/channels/{channel_id}/live.m3u8`    | The HLS playlist for one channel                                                                                                     |
| `GET /api/channels/{channel_id}/live.aac`     | Continuous decrypted AAC audio for one channel                                                                                       |
| `GET /api/channels/{channel_id}/live.m4a`     | The AAC stream losslessly remuxed to M4A — needs `ffmpeg`                                                                            |
| `GET /api/channels/{channel_id}/live.mp3`     | The AAC stream transcoded to MP3 — needs `ffmpeg`                                                                                    |
| `GET /api/channels/{channel_id}/{segment}`    | Catch-all proxy for the HLS segments behind the playlists                                                                            |
| `GET /api/shows/`                             | Search on-demand shows with `q`, or list one channel's shows with `channel_id` (one is required)                                     |
| `GET /api/shows/{show_id}/`                   | One show and its latest episodes                                                                                                     |
| `GET /api/episodes/`                          | Search on-demand episodes with `q`, or list a show's or channel's episodes with `show_id` or `channel_id` (one is required)          |
| `GET /api/episodes/{episode_id}/`             | One episode's details                                                                                                                |
| `GET /api/episodes/{episode_id}/stream.m3u8`  | The HLS playlist for the episode                                                                                                     |
| `GET /api/episodes/{episode_id}/stream.aac`   | The episode's decrypted AAC audio with an exact `Content-Length` and single byte ranges — no `ffmpeg` needed                         |
| `GET /api/episodes/{episode_id}/stream.m4a`   | The episode losslessly remuxed to a fragmented M4A (MP4) stream with an estimated `Content-Length` — needs `ffmpeg` (no byte ranges) |
| `GET /api/episodes/{episode_id}/stream.mp3`   | The episode transcoded on the fly to MP3 with an estimated `Content-Length` — needs `ffmpeg` (no byte ranges)                        |
| `GET /api/episodes/{episode_id}/{segment}`    | Catch-all proxy for the episode's HLS segments                                                                                       |
| `GET /key/{key_id}/`                          | The AES key for segment decryption — deliberately unprefixed, because served playlists embed absolute `/key/<id>` URIs               |
| `GET /api/docs/`                              | Swagger UI browsing the schema                                                                                                       |
| `GET /api/docs/openapi.json`                  | The OpenAPI 3.0 schema of every route above except the docs' own                                                                     |
| `GET /` and `GET /api/`                       | A `308` redirect to `/api/docs/`                                                                                                     |

Each route has exactly one canonical URL: directories and documents carry a trailing slash and a missing one answers a `308 Permanent Redirect`, while audio files (`live.m3u8`, `live.aac`, `live.m4a`, `live.mp3`) never take a trailing slash and a slashed file URL is a plain `404`.

The schema at `/api/docs/openapi.json` documents every `/api/` endpoint, generated from the same pydantic models the CLI and HTTP API share, and a test pins the schema to the handlers' route tables so the two cannot drift apart.

`GET /api/channels/` accepts the client's lineup filters as query parameters: `channel_type` (a catalog filter id such as `music`, `talk`, `sports`, `in-library`, or `music--rock`) and `sort` (`ALPHABETICAL_ASC`, `CHANNEL_NUMBER_ASC`, or `RECENTLY_PLAYED`).

## How It Works

Every request travels through the same pipeline: match the path to a route, resolve the channel, then either render catalog data as JSON or stream audio. Audio streaming differs per route:

- **`live.m3u8`** — tunes the channel upstream, fetches the live playlist, rewrites its segment and key URIs to point at the proxy, and serves a sliding window over the newest 30 segments (about five minutes of the five-hour rewind buffer SXM publishes), so players start near the live edge. With `precache` enabled a background loop keeps the newest segments warm.
- **`live.aac`** — reads the upstream HLS segments, decrypts each AES-128 segment, and writes one continuous ADTS stream. The stream joins a few segments behind the live edge so each one is complete before it is decrypted.
- **`live.m4a`** — pipes the same decrypted AAC into a spawned `ffmpeg` process per listener that wraps it in a fragmented M4A (MP4) container with `-c:a copy` (no re-encode). Like `live.mp3` it answers `404` with a console warning when `ffmpeg` is missing, and it never interleaves ICY blocks because they would corrupt the MP4 boxes.
- **`live.mp3`** — pipes the same decrypted AAC into a spawned `ffmpeg` process (one per listener) that transcodes to MP3 at the configured stream quality's bitrate. Without `ffmpeg` on the `PATH` the route answers `404` and a console warning explains how to enable it.

`live.aac` and `live.mp3` can embed icecast **ICY metadata**: a listener sending `Icy-MetaData: 1` receives an `icy-metaint` header and a `StreamTitle` block every 16000 bytes carrying the current song's artist and title. `live.m4a` never does.

```mermaid
flowchart TD
    subgraph clients["Local clients (VLC, ffmpeg, mpd, browser…)"]
        A["HLS player<br />m3u8 + segments + key"]
        B["Raw audio player<br />live.aac / live.m4a / live.mp3"]
        C["Metadata reader<br />channels + now-playing JSON"]
    end

    subgraph proxy["HTTP API handlers (aiohttp)"]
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

    F["ffmpeg subprocess<br />AAC → M4A (remux) / MP3, one per listener<br />404 when missing"]
    I["ICY metadata<br />StreamTitle blocks"]

    A -->|"GET /api/channels/{id}/live.m3u8"| R --> P
    A -->|"GET /api/channels/{id}/{segment}"| R --> S
    A -->|"GET /key/{key-id}/"| R --> K
    B -->|"GET /api/channels/{id}/live.aac"| R --> D
    B -->|"GET /api/channels/{id}/live.mp3"| R --> F
    B -->|"GET /api/channels/{id}/live.m4a"| R --> F
    C -->|"GET /api/channels/{id}/…"| R --> J
    B <-.-> I

    P -->|"tune + fetch playlist"| U3
    S -->|"fetch segments"| U4
    D -->|"fetch + decrypt segments"| U4
    K -->|"fetch AES keys"| U3
    J -->|"login + catalog"| U1
    J -->|"live data"| U2
```

### Audio Paths

The decryption path deserves a note: SXM serves HLS segments as AES-128-encrypted AAC. A compliant HLS player fetches `/key/{key-id}/` and decrypts on its own — that is why the key endpoint exists and stays unprefixed. The `live.aac`, `live.m4a` and `live.mp3` routes instead decrypt in the proxy, so players without HLS or AES support can still listen.

### XTRA Channels

An XTRA channel has no live stream. On tune the client receives a queue of short on-demand clips, and it keeps asking SXM for the next clip ("peeking") to stay ahead of the player. The clips are stitched into a live-style sliding-window playlist, so the stream routes serve an XTRA channel the way they serve a live one. A clip's playlist can declare more time per segment than the segment holds, so the client downloads each clip's first and last segment, counts their audio frames and builds the timeline from that. The playlist then advances at the pace of the audio. A clip that cannot be measured keeps its declared lengths, with a warning. Clip segments are AES-128 encrypted with a key per clip, which the proxy fetches and caches behind `/key/{key-id}/`.

### On-Demand Shows and Episodes

The `shows` and `episodes` handlers are separate `BaseRequestHandler` subclasses sharing the same `SXMClientAsync`. `/api/shows/?q=` and `/api/episodes/?q=` forward to SXM's search endpoint and return the tunable shows or episodes from the response. `/api/shows/{show_id}/` returns the show plus its latest episodes (`episodes` list), and `/api/episodes/?show_id={show_id}` lists a show's episodes on their own. `/api/episodes/{episode_id}/` describes one episode. Both `/api/shows/` and `/api/episodes/` accept an optional `channel_id` filter that takes any standard channel lookup (name, url id, channel number, or GUID), resolves it to the channel, and keeps only the results upstream tagged with that channel. Passed on its own — with no `q` or `show_id` — `channel_id` instead lists the channel's shows or episodes from SXM's channel browse page, which carries paginated `show` and `episode-audio` containers.

The episode streams reuse the audio pipeline from the channels handler: `stream.m3u8` rewrites the episode's playlist key and segment URIs, and each audio route decrypts the VOD playlist's segments one at a time without staging the episode on disk. `stream.aac` serves that audio as it is: it probes the first and last bytes of every segment to size the episode exactly, so it announces `Content-Length`, accepts a single byte range (`206`, or `416` for a range outside the file) and fetches only the segments the range covers. A request with `Icy-MetaData: 1` gets a chunked stream with interleaved metadata instead. `stream.m4a` losslessly remuxes the decrypted ADTS AAC into a fragmented MP4 (M4A) container with one `ffmpeg` process per listener (`-c:a copy -bsf:a aac_adtstoasc`, short `-frag_duration` fragments flushed as they complete), and `stream.mp3` transcodes the same audio to MP3. Both advertise an estimated `Content-Length` so downloads show progress: the transcoders' output cannot be sized exactly ahead of time, so the estimate is a deliberate upper bound (the AAC size for M4A, the episode duration at the MP3 bitrate for MP3) and the tail is padded to match — a `free` box after the MP4 stream, zero bytes after the MP3 (chunked encoding is used instead when no estimate is available, or when `stream.mp3` interleaves ICY metadata). Neither supports byte ranges, and both answer `404` with a log warning when `ffmpeg` is not installed. Only `stream.mp3` interleaves ICY metadata blocks for `Icy-MetaData: 1` requests (falling back to chunked encoding, without a `Content-Length`); `stream.m4a` cannot, because metadata blocks would corrupt the MP4 box structure. The `live.m4a` route follows the same rule. The playlist's key URI is rewritten with a broad regex so an episode playlist key id that differs from the playback key id still resolves through the proxy.

## Where to Go Next

- [Usage: HTTP Proxy Server](usage.md#http-proxy-server) — how to run the proxy and point players at it
- [Server Worker](player/architecture/server-worker.md) — how the player supervises this handler and what events it publishes
- [Player Architecture](player/architecture/index.md) — the full player the proxy is embedded in
