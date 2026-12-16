# Usage

!!! warning "Designed for personal use only"

    `sxm` is a 100% unofficial project and you use it at your own risk. See
    the [home page](index.md) for details.

## Command Line Interface

Everything is outlined via the command line with the `--help` option:

```bash
sxm --help
```

The CLI has three commands: `server` runs the HTTP proxy server,
`list-channels` prints the channel lineup, and `now-playing` reports the song
currently airing on a channel.

### HTTP Proxy Server

Create an HTTP proxy server to serve HLS streams for SXM channels:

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
| `--region` / `-r`              | US or CA   | `SXM_REGION`         | `{{ cli.region }}`  |
| `--quality` / `-q`             | see below  | `SXM_QUALITY`        | `{{ cli.quality }}` |
| `--precache` / `--no-precache` | toggle     | `SXM_PRECACHE`       | on                  |
| `--verbose` / `-v`             | debug logs | `SXM_DEBUG`          | off                 |
| `--quiet` / `-Q`               | error logs | `SXM_QUIET`          | off                 |

Canadian subscribers need to change the region to `CA`:

```bash
sxm server -r CA
```

By default the HTTP server serves on `http://127.0.0.1:9999`; change it with:

```bash
sxm server -p 8000 -h 0.0.0.0
```

Stream quality is selectable with `--quality` / `-q`:

| Flag value | Python enum member        | Nominal bitrate |
| ---------- | ------------------------- | --------------- |
| `SMALL`    | `QualitySize.SMALL_64k`   | 64 kbps         |
| `MEDIUM`   | `QualitySize.MEDIUM_128k` | 128 kbps        |
| `LARGE`    | `QualitySize.LARGE_256k`  | 256 kbps        |

```bash
sxm server -q MEDIUM
```

AAC chunk precaching downloads upcoming segments ahead of playback; disable it
with `--no-precache` if the extra upstream requests are a concern.

!!! note "Need something more hands-off?"

    The bare proxy stops when the SXM session or network hiccups. For a
    supervised proxy that recovers automatically — plus stream archiving and
    pluggable players — see [sxm-player](https://angellusmortis.github.io/sxm-player/),
    which is built on top of `sxm`.

### Streams

Any player that supports HLS streams (VLC, ffmpeg, QuickTime, etc.) can play a
channel at `http://127.0.0.1:9999/<channel>.m3u8`, where `<channel>` is the
channel's name, channel number, channel ID, or GUID — Octane, for example, is
reachable at {{ stream_url('octane') }}, or equivalently
`{{ stream_url('37') }}`, `{{ stream_url('Octane') }}`, or
`{{ stream_url('0fed9647-cc82-24d7-526d-98762e8a52cd') }}`.

The proxy serves six kinds of requests:

| Route             | Serves                                                      | Content type            |
| ----------------- | ----------------------------------------------------------- | ----------------------- |
| `/<channel>.m3u8` | HLS playlist for the channel                                | `application/x-mpegURL` |
| `/<segment>.aac`  | Raw AAC audio segment (incl. `xtra/` clip segments)         | `audio/x-aac`           |
| `.../key/1`       | Shared HLS decryption key for live channels (AES-128)       | `text/plain`            |
| `/key/<key-id>`   | Decryption key for XTRA clip segments                       | `text/plain`            |
| `/channels/`      | Raw channel lineup JSON, as returned by SXM (includes XTRA) | `application/json`      |
| `/now-playing`    | JSON metadata for the cut currently airing                  | `application/json`      |

An unknown channel id returns `404`; failed playlist, segment, and channel-list
lookups return `503`. While a channel is active, the proxy refreshes its
playlist in the background and precaches the upcoming AAC segments so players
see no gaps between playlist rotations. XTRA channels work exactly the same
way from a player's perspective — tune to `nitro.m3u8` and the proxy stitches
and re-encrypts the clips behind the scenes (see
[XTRA Channels](#xtra-channels)).

### Testing

Verify the proxy is working with `ffmpeg`:

```bash
sxm server
ffmpeg -y -i http://127.0.0.1:9999/octane.m3u8 -f mp2 output.mp3
```

`output.mp3` should be a valid audio file with output from the stream. The same
check with any channel id, name, number, or GUID is available as a just recipe:
`just ffmpeg nitro` (extra arguments pass through to ffmpeg).

### SXM Channels

List the channels available to your account with the `list-channels`
command:

```bash
sxm list-channels
```

The channel lineup rotates throughout the year (sports channels in
particular); `sxm list-channels` always prints the current list. The table
below is a snapshot of the {{ channel_count }} channels available to a live
account on 2026-12-15.

{{ read_csv('channels.csv') }}

### Now Playing

Ask what is currently playing on a channel:

```bash
sxm now-playing octane
```

The channel argument accepts a channel's name, channel number, channel ID,
or GUID:

```bash
sxm now-playing 37
Currently playing on 37:
  Title: Ten Thousand Fists
  Artist: Disturbed
  Album: Ten Thousand Fists
```

The proxy server exposes the same data as JSON at `/now-playing?channel=<id>`:

```bash
curl "http://127.0.0.1:9999/now-playing?channel=octane"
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

`played_at_ms` is the epoch time in milliseconds at which the cut started
airing. A missing `channel` query parameter returns `400`; an unknown channel
returns `404`; a declined or empty response from SXM returns `503`.

### XTRA Channels

Beyond the numbered channels, the lineup includes SXM's XTRA channels —
spotify-style shuffle channels (Nitro, Octane Top Hits, …) with channel
numbers of 1000 and up that stream curated clips instead of a live
broadcast. They need no extra configuration: the proxy serves them like any
other channel at `http://127.0.0.1:9999/<channel>.m3u8`, and they appear in
`/channels/` output alongside the linear lineup.

Under the hood XTRA playback works differently from a live channel: on tune
the client receives a queue of short VOD clips, and it keeps requesting the
next clip ("peeking") to stay ahead of the player. The clips are stitched
into a live-style sliding-window playlist, so a plain HLS player sees a
continuous stream. Clip segments are AES-128 encrypted with per-clip keys
(the proxy fetches and caches each key at its `/key/<key-id>` route);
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
`SXMClientAsync` and runs each coroutine to completion synchronously, so the
two expose identical methods. Use `SXMClient` for scripts and small apps;
reach for `SXMClientAsync` when the proxy is embedded in an existing
`asyncio` application.

### SXM Client

Construct the client, then authenticate before making requests. Both clients
accept the region, the stream `quality`, an optional `user_agent` (a random
real-browser user agent is generated when omitted), and an optional
`update_handler` callback that receives the raw live-channel data each time
a playlist refreshes:

```python
from sxm import QualitySize, RegionChoice, SXMClient

sxm = SXMClient(
    'username',
    'password',
    region=RegionChoice.US,
    quality=QualitySize.LARGE_256k,
)
assert sxm.authenticate()
```

`authenticate()` logs in, establishes a streaming session with SXM, and
returns `False` if the session could not be established — it retries
transient failures automatically. An expired or rejected session raises
`AuthenticationError`; call `reset_session()` and authenticate again to
recover.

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
`XMChannel.is_xtra`; see [XTRA Channels](#xtra-channels).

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

now_playing = XMLiveChannel(sxm.get_now_playing(octane))
current_song = now_playing.get_latest_cut().cut
```

`XMLiveChannel` parses the raw response into episode and cut markers; its
`get_latest_cut()`, `get_latest_episode()`, and `get_latest_song()` return
the marker airing at a given time (defaulting to now), and `song_cuts`
filters the cut history down to songs.

The stream pieces the proxy is built on are also public. `get_playlist()`
returns the HLS playlist text for a channel ID, and `get_segment()` fetches a
single AAC segment by path:

```python
playlist = sxm.get_playlist('octane')
segment = sxm.get_segment('AAC_Data/4s/primary/octane/123456.aac')
```

Segments are AES-128 encrypted; players decrypt them with the shared
`HLS_AES_KEY` from `sxm`, which the proxy also serves at its `/key/1` route.

Sessions are cached: the channel list, configuration, and playlists are only
re-downloaded when missing or after `set_primary()` toggles the HLS root
(pass `reset_playlists=False` to keep buffered playlists across the switch).
`is_logged_in` and `is_session_authenticated` report the underlying session
state. A closed session is tolerated: the session properties degrade to
logged-out/empty values, and a request made afterwards lazily opens a fresh
session.

Segment and playlist fetches fail over to the other HLS root automatically
when one root misbehaves, and a playlist refresh that fails mid-stream
degrades to the buffered playlist instead of erroring out. A 403 is treated
as an authentication problem on both roots and still raises.

### Async Client

`SXMClientAsync` is the same client for `asyncio` code. Every method that
makes a network request is a coroutine, and the session properties
(`channels`, `favorite_channels`, `configuration`) are awaited:

```python
import asyncio

from sxm import SXMClientAsync
from sxm.models import XMLiveChannel


async def main() -> None:
    sxm = SXMClientAsync('username', 'password')

    if await sxm.authenticate():
        octane = await sxm.get_channel('octane')
        now_playing = XMLiveChannel(await sxm.get_now_playing(octane))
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

### HTTP Proxy Server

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

For more control, `make_http_handler` returns a bare aiohttp request handler
that can be mounted into your own application:

```python
import asyncio

from aiohttp import web

from sxm import SXMClientAsync, make_http_handler

sxm = SXMClientAsync('username', 'password')

if asyncio.run(sxm.authenticate()):
    app = web.Application()
    app.router.add_get('/{_:.*}', make_http_handler(sxm))
    web.run_app(app, host='127.0.0.1', port=9000)
```

The handler exposes the same routes as the CLI server (see
[Streams](#streams)). A second argument, `precache=False`, disables
background segment prefetching.

See the [API Reference](api.md) for the full client, model, and server
interfaces.
