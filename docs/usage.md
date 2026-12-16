# Usage

!!! warning "Designed for personal use only"

    `sxm` is a 100% unofficial project and you use it at your own risk. See
    the [home page](index.md) for details.

## Command Line Interface

Everything is outlined via the command line with the `--help` option:

```bash
sxm --help
```

The CLI has two modes: it runs the HTTP proxy server by default, or prints
the channel lineup with `--list-channels` / `-l`.

### HTTP Proxy Server

Create an HTTP proxy server to serve HLS streams for SXM channels:

```bash
sxm --username myuser --password mypassword
```

Credentials are optional arguments — if one is left off, `sxm` prompts for it:

```bash
sxm --username myuser
```

Credentials can also be passed via the `SXM_USERNAME` and `SXM_PASSWORD`
environment variables:

```bash
export SXM_USERNAME=myuser
export SXM_PASSWORD=mypassword
sxm
```

The commonly-used options also read from environment variables:

| Option                 | Flag       | Environment variable | Default             |
| ---------------------- | ---------- | -------------------- | ------------------- |
| `--port` / `-p`        | port       | `SXM_PORT`           | `{{ cli.port }}`    |
| `--host` / `-h`        | bind IP    | `SXM_HOST`           | `{{ cli.host }}`    |
| `--region` / `-r`      | US or CA   | — [1](#region-note)  | `{{ cli.region }}`  |
| `--quality` / `-q`     | see below  | — [1](#region-note)  | `{{ cli.quality }}` |
| `--no-precache` / `-n` | toggle     | `SXM_PRECACHE`       | on                  |
| `--verbose` / `-v`     | debug logs | `SXM_DEBUG`          | off                 |

<a id="region-note"></a>¹ The `--region` and `--quality` flags work on the
command line, but their environment variables are not currently functional
(`SXM_REGION` aborts startup and `SXM_QUALITY` is not wired up). Pass them as
flags for now.

Canadian subscribers need to change the region to `CA`:

```bash
sxm -r CA
```

By default the HTTP server serves on `http://127.0.0.1:9999`; change it with:

```bash
sxm -p 8000 -h 0.0.0.0
```

Stream quality is selectable with `--quality` / `-q`:

| Flag value    | Nominal bitrate |
| ------------- | --------------- |
| `SMALL_64k`   | 64 kbps         |
| `MEDIUM_128k` | 128 kbps        |
| `LARGE_256k`  | 256 kbps        |

```bash
sxm -q MEDIUM_128k
```

AAC chunk precaching downloads upcoming segments ahead of playback; disable it
with `--no-precache` if the extra upstream requests are a concern.

### Streams

Any player that supports HLS streams (VLC, ffmpeg, QuickTime, etc.) can play a
channel at `http://127.0.0.1:9999/<channel>.m3u8`, where `<channel>` is the
channel's name, channel number, channel ID, or GUID — Octane, for example, is
reachable at {{ stream_url('octane') }}, or equivalently
`{{ stream_url('37') }}`, `{{ stream_url('Octane') }}`, or
`{{ stream_url('0fed9647-cc82-24d7-526d-98762e8a52cd') }}`.

The proxy serves four kinds of requests:

| Route             | Serves                                      | Content type            |
| ----------------- | ------------------------------------------- | ----------------------- |
| `/<channel>.m3u8` | HLS playlist for the channel                | `application/x-mpegURL` |
| `/<segment>.aac`  | Raw AAC audio segment                       | `audio/x-aac`           |
| `.../key/1`       | The shared HLS decryption key (AES-128)     | `text/plain`            |
| `/channels/`      | Raw channel lineup JSON, as returned by SXM | `application/json`      |

Failed playlist or segment lookups return `503`, and a failed channel-list
lookup returns `403`. While a channel is active, the proxy refreshes its
playlist in the background and precaches the upcoming AAC segments so players
see no gaps between playlist rotations.

### Testing

Verify the proxy is working with `ffmpeg`:

```bash
sxm
ffmpeg -y -i http://127.0.0.1:9999/octane.m3u8 -f mp2 output.mp3
```

`output.mp3` should be a valid audio file with output from the stream.

### SXM Channels

List the channels available to your account with the `--list-channels` /
`-l` option:

```bash
sxm -l
```

The channel lineup rotates throughout the year (sports channels in
particular); `sxm -l` always prints the current list. The table below is a
snapshot of the {{ channel_count }} channels available to a live account on
2026-12-15.

{{ read_csv('channels.csv') }}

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

Once authenticated, the channel lineup is available as `XMChannel` objects:

```python
channels = sxm.channels          # List[XMChannel], sorted by channel number
favorites = sxm.favorite_channels

octane = sxm.get_channel('octane')
```

`get_channel()` accepts a channel's name, channel number, channel ID, or GUID.

Live metadata for a channel — the cut currently airing and what played
recently — comes back through `get_now_playing()`:

```python
from sxm.models import XMLiveChannel

now_playing = XMLiveChannel(sxm.get_now_playing(octane))
current_song = now_playing.get_latest_cut().cut
```

`XMLiveChannel` parses the raw response into episode and cut markers; its
`get_latest_cut()` and `get_latest_episode()` return the marker airing at a
given time (defaulting to now), and `song_cuts` filters the cut history down
to songs.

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
re-downloaded when missing or after `set_primary()` toggles the HLS root.
`is_logged_in` and `is_session_authenticated` report the underlying session
state.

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
longer produces noisy teardown warnings.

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
