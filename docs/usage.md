# Usage

!!! warning "Designed for personal use only"

    `sxm` is a 100% unofficial project and you use it at your own risk. See
    the [home page](index.md) for details.

## Command Line Interface

Everything is outlined via the command line with the `--help` option:

```bash
sxm --help
```

The CLI has three commands: `player` runs the supervised player app, `server`
runs a supervised HTTP proxy server, and `channels` inspects the channel
lineup — `sxm channels` prints it, `sxm channels <id>` shows one channel, and
`sxm channels now-playing <id>` reports the song currently airing on a
channel. `player` and `server` are installed with the `player` extra
(`pip install 'sxm[player]'`); without it they print an install hint. The
printing paths render rich-formatted output on a terminal and JSON when
piped; pass `--output rich` or `--output json` (or set `SXM_OUTPUT`) to pin a
format. Errors follow the same format, with an `error` key in JSON mode and a
non-zero exit code.

The player half of the CLI has its own documentation:
[Player](player/index.md) covers `sxm player` (recording, archiving,
pluggable player classes) and its [usage page](player/usage.md) documents the
shared proxy options in depth.

### HTTP Proxy Server

Serve HLS streams for SXM channels under supervision — when the SXM session
or network hiccups, the client worker is torn down and respawned
automatically:

```bash
sxm server --username myuser --password mypassword
```

Credentials are optional arguments — if one is left off, `sxm` prompts for it:

```bash
sxm server --username myuser
```

Credentials can also be passed via the `SXM_USERNAME` and `SXM_PASSWORD`
environment variables:

```bash
export SXM_USERNAME=myuser
export SXM_PASSWORD=mypassword
sxm server
```

The commonly-used options also read from environment variables:

| Option                         | Flag       | Environment variable | Default             |
| ------------------------------ | ---------- | -------------------- | ------------------- |
| `--port` / `-p`                | port       | `SXM_PORT`           | `{{ cli.port }}`    |
| `--host` / `-h`                | bind IP    | `SXM_HOST`           | `{{ cli.host }}`    |
| `--quality`                    | see below  | `SXM_QUALITY`        | `{{ cli.quality }}` |
| `--precache` / `--no-precache` | toggle     | `SXM_PRECACHE`       | on                  |
| `--verbose` / `-v`             | debug logs | `SXM_DEBUG`          | off                 |
| `--quiet` / `-q`               | error logs | `SXM_QUIET`          | off                 |

There is no region option: the API `sxm` talks to serves US and Canadian
accounts alike. Only a US account has been tested against it.

By default the HTTP server serves on `http://127.0.0.1:9999`; change it with:

```bash
sxm server -p 8000 -h 0.0.0.0
```

Stream quality is selectable with `--quality`:

| Flag value | Python enum member        | Nominal bitrate |
| ---------- | ------------------------- | --------------- |
| `SMALL`    | `QualitySize.SMALL_64k`   | 64 kbps         |
| `MEDIUM`   | `QualitySize.MEDIUM_128k` | 128 kbps        |
| `LARGE`    | `QualitySize.LARGE_256k`  | 256 kbps        |

```bash
sxm server --quality MEDIUM
```

AAC chunk precaching downloads upcoming segments ahead of playback; disable it
with `--no-precache` if the extra upstream requests are a concern.

!!! note "Need something lighter?"

    The supervised server is one command, but the proxy is also a small
    library: `run_http_server` serves the same routes with no supervision,
    for embedding in your own application — see
    [Bare HTTP Proxy Server](#bare-http-proxy-server) under the Python API.
    How the proxy works internally — its routes, decryption path, and how
    each route serves its clients — is documented in
    [HTTP Server](http-server.md).

### Streams

Any player that supports HLS streams (VLC, ffmpeg, QuickTime, etc.) can play a
channel at `http://127.0.0.1:9999/api/channels/<channel>/live.m3u8`, where
`<channel>` is the channel's name, channel number, channel ID, or GUID —
Octane, for example, is reachable at {{ stream_url('octane') }}, or equivalently
`{{ stream_url('37') }}`, `{{ stream_url('Octane') }}`, or
`{{ stream_url('0fed9647-cc82-24d7-526d-98762e8a52cd') }}`.

Every stream, metadata, and segment route lives under one unified
`/api/channels/` API:

| Route                                       | Serves                                                                              | Content type            |
| ------------------------------------------- | ----------------------------------------------------------------------------------- | ----------------------- |
| `/api/channels/`                            | Raw channel lineup JSON (includes XTRA; optional `channel_type` and `sort` filters) | `application/json`      |
| `/api/channels/{channel}/`                  | JSON data for that channel                                                          | `application/json`      |
| `/api/channels/{channel}/now-playing/`      | JSON metadata for the cut currently airing                                          | `application/json`      |
| `/api/channels/{channel}/live.m3u8`         | HLS playlist for the channel                                                        | `application/x-mpegURL` |
| `/api/channels/{channel}/live.aac`          | Continuous decrypted AAC stream for the channel                                     | `audio/aac`             |
| `/api/channels/{channel}/live.m4a`          | Continuous decrypted AAC stream remuxed to M4A (needs ffmpeg)                       | `audio/mp4`             |
| `/api/channels/{channel}/live.mp3`          | Live-transcoded MP3 stream for the channel (needs ffmpeg)                           | `audio/mpeg`            |
| `/api/channels/{channel}/{segment-path}`    | Raw AAC audio segment (`live/` and `xtra/` paths)                                   | `audio/x-aac`           |
| `/api/shows/?q=`                            | Search on-demand shows, or list one channel's shows (`q` or `channel_id` required)  | `application/json`      |
| `/api/shows/{show_id}/`                     | One show and its latest episodes                                                    | `application/json`      |
| `/api/episodes/?q=`                         | Search on-demand episodes, or list one show's or channel's episodes                 | `application/json`      |
| `/api/episodes/?show_id=`                   | List one show's episodes (optional `channel_id` filter)                             | `application/json`      |
| `/api/episodes/{episode_id}/`               | One episode's details                                                               | `application/json`      |
| `/api/episodes/{episode_id}/stream.m3u8`    | HLS playlist for the episode                                                        | `application/x-mpegURL` |
| `/api/episodes/{episode_id}/stream.m4a`     | Episode remuxed losslessly to M4A audio (needs ffmpeg)                              | `audio/mp4`             |
| `/api/episodes/{episode_id}/stream.mp3`     | Episode transcoded on the fly to MP3 (needs ffmpeg)                                 | `audio/mpeg`            |
| `/api/episodes/{episode_id}/{segment-path}` | Raw AAC segment for the episode                                                     | `audio/x-aac`           |

The channel lineup accepts the same filters as the client:
`/api/channels/?channel_type=music--rock` narrows the catalog by the web
player's filter-bar id (for example `music`, `talk`, `sports`, `in-library`,
or a genre id such as `music--rock`), and `?sort=ALPHABETICAL_ASC` orders
the response (`ALPHABETICAL_ASC`, `CHANNEL_NUMBER_ASC`, or
`RECENTLY_PLAYED`).

This table catalogs exactly what the API's OpenAPI 3.0 schema documents,
and both are pinned to each other by a test: the schema is served at
`/api/docs/openapi.json` and browsable through Swagger UI at `/api/docs/`
(the UI's assets load from the unpkg CDN, so the page needs internet
access — so do the streams it documents).

One route stays outside both the `/api/` prefix and the schema:
`/key/{key-id}/` serves the raw AES-128 decryption key a playlist's
`#EXT-X-KEY` line names, because generated playlists embed its absolute
`URI="/key/<id>"` in those lines.

One canonical URL exists per route. Directories and documents carry a
trailing slash and audio files do not: a directory or document path missing
its slash (`/api/channels`, `/api/channels/{channel}`,
`/api/channels/{channel}/now-playing`)
answers with a `308 Permanent Redirect` to the canonical URL, while the file
routes (`live.m3u8`, `live.aac`, `live.m4a`, `live.mp3`, `openapi.json`, and
segments)
never take a trailing slash — a slashed file URL is a plain `404`. The
redirect is handled by `trailing_slash_middleware`, which every app
serving the proxy installs.

A `live.aac` request is a plain AAC stream, not segments: the proxy decrypts
the channel's segments and writes them out as one continuous ADTS stream, so
any player that speaks ordinary audio URLs — MPD, moOde, `ffplay`, an
icecast-style client — can listen without HLS or AES-128 support. A new
listener joins a few segments behind the live edge and follows it from
there. `live.aac` and `live.mp3` also support icecast-style ICY
metadata: send an `Icy-MetaData: 1` request header and the stream gains an
`icy-metaint` response header plus `StreamTitle` blocks every 16000 bytes,
carrying the current song's artist and title. The server does not rewrite
anything, so serving the playlist is byte-identical to what SXM produces.

`live.m4a` wraps the same decrypted AAC stream in a fragmented M4A (MP4)
container with one `ffmpeg` process per listener (`-c:a copy`, so the source
audio is untouched). Because the M4A container is not byte-stream-safe for
inserted metadata, `live.m4a` never interleaves ICY blocks; a request with
`Icy-MetaData: 1` receives a plain M4A stream. Like `live.mp3`, it needs
`ffmpeg` and answers `404` with a console warning when it is missing.

A `live.mp3` request spawns one `ffmpeg` process per listener to transcode
the channel's decrypted AAC stream to MP3 — handy for players that speak
neither HLS nor AAC. The bitrate follows the configured stream quality
(`128k` for `MEDIUM_128k`, and so on). Like the episode audio routes below,
this needs ffmpeg: when it is not installed the route answers `404` and the
proxy's log explains how to enable it (the AAC stream at `live.aac`
works without ffmpeg).

An unknown channel id returns `404`; failed playlist, segment, key, and
channel-list lookups return `503`. While a channel is active, the proxy
refreshes its playlist in the background and precaches the upcoming AAC
segments so players see no gaps between playlist rotations. XTRA channels work
exactly the same way from a player's perspective — tune to
`/api/channels/nitro/live.m3u8` and the proxy stitches the clips together behind
the scenes (see [XTRA Channels](#xtra-channels)).

On-demand shows and episodes live under `/api/shows/` and `/api/episodes/`.
`/api/shows/?q=<query>` searches shows and `/api/episodes/?q=<query>`
searches episodes; `/api/episodes/?show_id=<show_id>` lists one show's
episodes. Both listings also accept an optional `channel_id=<channel>`
filter, which takes any standard channel lookup (name, url id, channel
number, or GUID) and resolves it to the channel the results carry. Passed on
its own, `/api/shows/?channel_id=<channel>` and
`/api/episodes/?channel_id=<channel>` list the channel's shows or episodes
from its SXM channel page.
Episode `stream.m3u8`, `stream.m4a` and `stream.mp3` routes let episodes be
played by an HLS player or as plain M4A/MP3 audio. Unlike the endless live
streams, episodes are finite: `stream.m4a` losslessly remuxes the episode's
decrypted AAC segments into a fragmented MP4 container with `ffmpeg` and
streams it as audio arrives, so listeners hear audio before the whole
episode has been fetched. `stream.m4a` and `stream.mp3` advertise an
estimated `Content-Length` — a deliberate upper bound computed from the
audio (the AAC size for M4A, the episode duration for MP3) with the tail
padded to match (`free` box for M4A, zero bytes for MP3) — so browsers
show a download progress bar; neither supports byte ranges. `stream.mp3`
transcodes the audio on the fly with `ffmpeg`; a request with
`Icy-MetaData: 1` to that route receives interleaved ICY metadata blocks
and falls back to chunked encoding without a `Content-Length`
(`stream.m4a` does not interleave metadata, because the blocks would
corrupt the MP4 box structure). Both routes need `ffmpeg` on the server
and answer `404` with a console warning when it is not installed;
`stream.m3u8` and the raw segment route work without it.

A live channel's playlist is a sliding window over the newest 30 segments
(about five minutes) of the five-hour rewind buffer SXM publishes, so players
start near the live edge. The segment and key paths inside a playlist only
mean something to the proxy that served it.

### Testing

Verify the proxy is working with `ffmpeg`:

```bash
sxm server
ffmpeg -y -i http://127.0.0.1:9999/api/channels/octane/live.m3u8 -f mp2 output.mp3
```

The continuous stream works the same way: swap `live.m3u8` for `live.aac` and
the player follows the channel without touching a playlist.

```bash
ffmpeg -y -i http://127.0.0.1:9999/api/channels/octane/live.aac -f mp2 output.mp3
```

`output.mp3` should be a valid audio file with output from the stream. The same
check with any channel id, name, number, or GUID is available as a just recipe:
`just ffmpeg nitro` records the HLS playlist and `just ffmpeg nitro aac`
records the continuous AAC stream (extra arguments pass through to ffmpeg).

### SXM Channels

List the channels available to your account with the `channels` command:

```bash
sxm channels
```

Filter or sort the lineup with the same options the client exposes:

```bash
sxm channels --channel-type music--rock --sort ALPHABETICAL_ASC
```

`--channel-type` takes a catalog filter id (`music`, `talk`, `sports`,
`in-library`, or a genre filter id such as `music--rock`) and `--sort`
takes a sort order id (`ALPHABETICAL_ASC`, `CHANNEL_NUMBER_ASC`, or
`RECENTLY_PLAYED`).

Pass a channel's name, channel number, channel ID, or GUID to see the JSON
data for just that channel — the same payload the proxy serves at
`/api/channels/{channel}/`:

```bash
sxm channels octane
```

The `channels` commands keep a copy of the lineup on disk at
`$XDG_CACHE_HOME/sxm/channels.json` and reuse it for a day, so repeated
invocations do not re-walk the whole paged catalog each run. Delete the
file to force a refresh; favorites always come from your account's
library live.

The channel lineup rotates throughout the year (sports channels in
particular); `sxm channels` always prints the current list. The table
below is a snapshot of the {{ channel_count }} channels available to a live
account on 2026-12-15.

{{ read_csv('channels.csv') }}

### Now Playing

Ask what is currently playing on a channel:

```bash
sxm channels now-playing octane
```

The channel argument accepts a channel's name, channel number, channel ID,
or GUID:

```bash
sxm channels now-playing 37
Currently playing on 37
  Title: Ten Thousand Fists
  Artist: Disturbed
  Album: Ten Thousand Fists
```

Piped output — or `--output json` — prints a JSON object instead:

```bash
sxm channels now-playing octane --output json
```

```json
{
    "channel_id": "octane",
    "title": "Ten Thousand Fists",
    "artist": "Disturbed",
    "album": "Ten Thousand Fists",
    "played_at_ms": 1626294400000
}
```

The proxy server serves the same JSON object at
`/api/channels/{channel}/now-playing/`:

```bash
curl "http://127.0.0.1:9999/api/channels/octane/now-playing/"
```

```json
{
    "channel_id": "octane",
    "title": "Ten Thousand Fists",
    "artist": "Disturbed",
    "album": "Ten Thousand Fists",
    "played_at_ms": 1626294400000
}
```

XTRA channels (curated clip queues like `octane-just-music`) stream their
content on demand, so live now-playing data never exists for them: the CLI
fails with a specific error instead of a generic "could not get data" one, and
the `/api/channels/{channel}/now-playing/` route answers with `422 Unprocessable
Entity` and a JSON error body. Use a playlist or the `live.aac` stream to hear
what an XTRA channel has queued.

`played_at_ms` is the epoch time in milliseconds at which the cut started
airing. An unknown channel returns `404`, and a channel SXM has no live data
for returns `503`.

A few live channels (play-by-play sports, some talk) publish no cut timeline
either; for those `sxm` falls back to SXM's public "look around" feed, which
only knows the title and artist of the current cut.

### On-Demand Shows and Episodes

On-demand shows and episodes can be browsed and downloaded from the CLI:

```bash
sxm shows search <query>
sxm episodes search <query>
sxm episodes --show <show_id>
sxm episodes download <episode_id> --format m4a --output-file episode.m4a
```

`sxm shows <show_id>` shows one show with its latest episodes, and
`sxm episodes <episode_id>` shows one episode. `sxm episodes download`
saves an episode's audio. `--format` picks the container: `m4a` (the
default when `ffmpeg` is installed) losslessly remuxes the source AAC into
an M4A container with `ffmpeg`, `mp3` transcodes it to MP3 (also `ffmpeg`),
and `aac` writes the raw AAC stream with no `ffmpeg` needed. When `ffmpeg` is
not installed the download defaults to `aac`; an explicit `m4a` or `mp3`
download fails with an error (and a non-zero exit code) before any request
is made. Without `--output-file` the file is saved under the working
directory named after the episode, and an explicit `--output-file` whose
extension does not match the format prints a loud warning before the
download starts. While downloading, the audio is written to a hidden
`.<name>.<ext>.part` file in the destination folder and renamed to the
final name only once the download completes, so a truncated file never
carries the final extension. `--output json` prints the saved path,
format and byte count. In the default human-readable output a progress bar
shows the download's elapsed and total audio time, the average download
speed, and the time used so far. The audio time is fed by the playlist's
segment durations for `aac` and by `ffmpeg -progress` for `m4a` and `mp3`
(the bar is omitted in `--output json` mode so piped output stays clean).
Segments are fetched a few at a time in parallel while still being written
in playlist order, so the download stays ahead of network latency.

### XTRA Channels

Beyond the numbered channels, the lineup includes SXM's XTRA channels —
spotify-style shuffle channels (Nitro, Octane Top Hits, …) with channel
numbers of 1000 and up that stream curated clips instead of a live
broadcast. They need no extra configuration: the proxy serves them like any
other channel at `http://127.0.0.1:9999/api/channels/<channel>/live.m3u8`, and they
appear in `/api/channels/` output alongside the linear lineup.

Under the hood XTRA playback works differently from a live channel: on tune
the client receives a queue of short VOD clips, and it keeps requesting the
next clip ("peeking") to stay ahead of the player. The clips are stitched
into a live-style sliding-window playlist, so a plain HLS player sees a
continuous stream. Clip segments are AES-128 encrypted with per-clip keys
(the proxy fetches and caches each key at its `/key/{key-id}/` route);
players decrypt them exactly like live segments.

Through the Python API, `XMChannel.is_xtra` (and `ip_only`) flags these
channels, `get_xtra_channels()` lists just them, and
`get_channels(xtra_channels=True)` appends them after the linear lineup —
which is also how `sxm.channels` loads them. For listeners that care about
the difference: an `update_handler` registered on the client receives the
raw tune/peek payloads for XTRA channels, which have a different shape from
the live-channel data delivered for linear channels.

## Python API

Everything `sxm` can do via the command line is also available as a Python
API. Both clients share one implementation: `SXMClient` wraps
`SXMClientAsync` and runs each coroutine to completion synchronously on a
single background event loop, so the two expose identical methods and the
sync client reuses HTTP connections between calls. Use `SXMClient` for
scripts and small apps; reach for `SXMClientAsync` when the proxy is
embedded in an existing `asyncio` application.

### SXM Client

Construct the client, then authenticate. Both clients accept the stream
`quality`, an optional `user_agent` (a random real-browser user agent is
generated when omitted), and an optional `update_handler` callback that
receives a live channel's data (the dictionary `get_now_playing()` returns)
when the channel is tuned and then again each time its playlist is fetched,
which a player does about every 10 seconds (`update_interval`, 5 by default,
is the shortest gap in seconds between two refreshes):

```python
from sxm import QualitySize, SXMClient

sxm = SXMClient(
    'username',
    'password',
    quality=QualitySize.LARGE_256k,
)
assert sxm.authenticate()
```

`authenticate()` logs in and returns `False` when SXM rejects the credentials
or cannot be reached; it does not raise. Calling it up front is optional —
any request logs in on demand — but it is how to find out early that the
credentials are wrong. One login is enough: the session token renews itself
shortly before it expires and whenever SXM stops accepting it. When the
password is rejected the client falls back to an anonymous session, which can
still browse the channel lineup but cannot play anything.

The client is a context manager: `with SXMClient(...) as sxm:` closes the
underlying HTTP session when the block exits.

Once authenticated, the channel lineup is available as `XMChannel` objects:

```python
channels = sxm.channels          # Dict[str, XMChannel] keyed by channel
                                  # GUID, ordered by channel number
favorites = sxm.favorite_channels  # same mapping, favorites only

octane = sxm.get_channel('octane')
```

`get_channel()` accepts a channel's name, channel number, channel ID, or
GUID. Name lookups also match the dashed form of the name (`siriusxm turbo`
-> `siriusxm-turbo`) and the name with `siriusxm` stripped out
(`siriusxm turbo` -> `turbo`); `XMChannel.normalized_names` lists every
lookup key a channel answers to. The lineup includes internet-only channels
that have no satellite feed; `XMChannel.ip_only` flags them. XTRA shuffle
channels (channel numbers of 1000+) are part of the lineup too, flagged by
`XMChannel.is_xtra`; see [XTRA Channels](#xtra-channels). Favorites are the
channels saved to the account's library, flagged by `XMChannel.is_favorite`.

Raw lineup data is also available: `get_channels()` returns the raw channel
dictionaries SXM sends, and `iter_channels()` yields them lazily page by
page. The lineup comes from the same unified catalog the SXM web player
browses, paginated roughly 100 channels per page; the iterator walks the
pages as it yields, so consumers processing the lineup never need the whole
list in memory.

```python
from sxm import ChannelSort, ChannelType, MusicChannelType

channels = sxm.get_channels()                    # linear channels only
channels = sxm.get_channels(xtra_channels=True)  # XTRA appended at the end
xtra = sxm.get_xtra_channels()                    # XTRA channels only

# the catalog supports the web player's filter bar and sort orders
music = sxm.get_channels(channel_type=ChannelType.MUSIC)
rock = sxm.get_channels(channel_type=MusicChannelType.ROCK)
alpha = sxm.get_channels(sort=ChannelSort.ALPHABETICAL)
```

`channel_type` accepts a top-level `ChannelType` (Music, Talk, Sports, In
Library), a genre enum member (`MusicChannelType`, `TalkChannelType`,
`SportsChannelType`), or a raw browse filter id string; passing an unknown
filter id is a silent no-op, exactly like the web player. `sort` accepts a
`ChannelSort` member. Like `iter_channels`, each catalog fetcher has an
`iter_*` counterpart that yields lazily.

Live metadata for a channel — the cut currently airing and what played
recently — comes back through `get_now_playing()`:

```python
from sxm.models import XMLiveChannel

data = sxm.get_now_playing(octane)
now_playing = XMLiveChannel.from_dict(data)
current_song = now_playing.get_latest_cut().cut
```

`XMLiveChannel` parses the raw response into episode and cut markers; its
`get_latest_cut()`, `get_latest_episode()`, and `get_latest_song()` return
the marker airing at a given time (defaulting to now), and `song_cuts`
filters the cut history down to songs. `get_now_playing()` returns `None`
when SXM has no live data for the channel, which is always the case for XTRA
channels. The dictionary is the channel's live timeline as SXM sends it to its
web player: `data['episodes']` lists the shows and `data['items']` the cuts.

The stream pieces the proxy is built on are also public. `get_playlist()`
returns the HLS playlist text for a channel ID, `get_segment()` fetches a
single AAC segment by the path the playlist lists it under, and
`get_playback_key()` fetches a decryption key:

```python
playlist = sxm.get_playlist('octane')
paths = [line for line in playlist.splitlines() if line.endswith('.aac')]
segment = sxm.get_segment(paths[-1])
```

Segment paths look like `live/<channel guid>/<stream>/...` for live channels
and `xtra/<clip id>/...` for XTRA channels, and only resolve on the client
that built the playlist. Segments are AES-128 encrypted: each `#EXT-X-KEY`
line in a playlist names its key as `/key/<key-id>`, and
`get_playback_key('<key-id>')` returns the 16 key bytes (the proxy serves
them at the canonical `/key/{key-id}/` URL).

The channel list is downloaded once and cached. A live channel is tuned once
and its stream URLs are reused until shortly before they expire, about a day
later; `get_playlist('octane', use_cache=False)` tunes the channel again
right away. `is_logged_in` reports whether the client holds an unexpired
authenticated session. A closed session is tolerated: `is_logged_in` reads
`False`, and a request made afterwards lazily opens a fresh session and logs
in again.

Every live channel has a primary and a secondary stream. Playlists come from
the primary one until `set_primary(False)` selects the secondary, or until a
playlist fetch fails on the selected stream and the other one answers, in
which case the client switches over and stays there. The two streams are
packaged differently (segment names, sequence numbers, and keys all differ),
so a player may need a moment to pick the stream back up after a switch.
`set_primary()` drops the buffered playlists unless `reset_playlists=False`
is passed. A refresh that fails on both streams degrades to the last playlist
served instead of erroring out.

`get_segment()` returns `None` for a segment SXM does not have, and retries a
dropped connection for a few seconds before giving up. A segment SXM refuses
with a `401` or `403` means the channel's stream URLs lapsed: the call raises
`SegmentRetrievalException` right away, and the next `get_playlist()` call
tunes the channel again (for XTRA channels its clip URLs are dropped and a
fresh tune repopulates them). The HTTP proxy answers `503` for such a segment
instead of leaking the error.

### Async Client

`SXMClientAsync` is the same client for `asyncio` code. Every method that
makes a network request is a coroutine, and the lineup properties
(`channels`, `favorite_channels`) are awaited:

```python
import asyncio

from sxm import SXMClientAsync
from sxm.models import XMLiveChannel


async def main() -> None:
    sxm = SXMClientAsync('username', 'password')

    if await sxm.authenticate():
        octane = await sxm.get_channel('octane')
        data = await sxm.get_now_playing(octane)
        now_playing = XMLiveChannel.from_dict(data)
        print(now_playing.get_latest_cut().cut.title)

    await sxm.close()


asyncio.run(main())
```

Call `close()` when done — it releases the HTTP session and is safe to call
more than once. It mirrors `close_session()`; either works, but `close()` is
the intended public teardown. Instances collected by garbage collection now
clean up defensively, so a stray reference after the event loop closes no
longer produces noisy teardown warnings. The async client is also a context
manager — `async with SXMClientAsync(...) as sxm:` closes the session when
the block exits.

### Bare HTTP Proxy Server

The built-in HTTP server is started with `run_http_server`, which builds an
[aiohttp](https://docs.aiohttp.org/) app around the client, authenticates,
and blocks serving it:

```python
from sxm import SXMClient, run_http_server

sxm = SXMClient('username', 'password')

# authenticates, then serves the proxy on http://0.0.0.0:9000
run_http_server(sxm, 9000)
# loopback only
run_http_server(sxm, 9000, ip='127.0.0.1')
```

For more control, `make_http_application` assembles the full aiohttp
application (routes, trailing-slash middleware and the `/api/docs/` UI), while
`make_apis` plus `make_http_dispatcher` expose the request handlers
individually so you can mount them in your own app:

```python
import asyncio

from aiohttp import web

from sxm import (
    SXMClientAsync,
    make_apis,
    make_http_application,
    make_http_dispatcher,
    trailing_slash_middleware,
)

sxm = SXMClientAsync('username', 'password')

if asyncio.run(sxm.authenticate()):
    # the ready-made app, identical to `sxm server`
    app = make_http_application(sxm)

    # or mount the bare handlers into your own application
    custom = web.Application(middlewares=[trailing_slash_middleware])
    custom.router.add_get('/{_:.*}', make_http_dispatcher(make_apis(sxm)))
```

`make_apis` returns a dict keyed `key`, `channels`, `shows` and `episodes`.
The handlers expose the same routes as the CLI server (see
[Streams](#streams)). Passing `precache=False` to `make_apis` or
`make_http_application` disables background segment prefetching for the
channels handler.

See the [API Reference](api.md) for the full client, model, and server
interfaces.
