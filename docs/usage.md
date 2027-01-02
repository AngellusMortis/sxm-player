# Usage

## Command Line Interface

`sxm` has six commands, and each one lists its options with `--help`:

- `sxm auth` logs in, logs out, checks status, and exports or imports stored credentials (see [Credentials](#credentials)). `--profile` (`-P`, or `SXM_PROFILE`) isolates the stored credentials per profile (see [Profiles](#profiles)).
- `sxm server` runs the [HTTP proxy](#http-proxy-server) that serves channels and episodes as streams.
- `sxm player` runs the same proxy plus a player that records and archives channels. It has its own pages, starting at [Player](player/index.md).
- `sxm channels` prints the [channel lineup](#channels) or one channel, and reports [what is playing](#now-playing).
- `sxm shows` finds and prints [on-demand shows](#on-demand-shows-and-episodes).
- `sxm episodes` finds, prints and downloads [on-demand episodes](#on-demand-shows-and-episodes).

`channels`, `shows` and `episodes` print formatted text on a terminal and JSON when piped. The global options `--output`, `--quality`, `--verbose`, `--quiet` and `--cache-dir` (or their `SXM_*` environment variables) are set once on `sxm` itself, before any subcommand, e.g. `sxm --output json --quality MEDIUM channels`. `--output rich` or `--output json` (or `SXM_OUTPUT`) picks one. An error comes in the same format, with an `error` key in JSON, and the command exits non-zero.

### Credentials

`sxm` never handles your SXM password. `sxm auth login` prints a URL and a device code; enter the code on the URL (on any device, no browser opening is attempted) and sign in there. `sxm` polls until the link completes, then stores the tokens in the [secrets backend](storage/secrets/keyring.md) and stays logged in, refreshing automatically.

```bash
sxm auth login
```

`sxm auth logout` deletes the stored credentials.

`sxm auth status` reports whether stored credentials exist with a live refresh token, without touching the secrets backend otherwise. `sxm auth login` and `sxm auth import` error if you are already logged in; `sxm auth export` and `sxm auth logout` error if you are not.

Move credentials between installs with `sxm auth export` and `sxm auth import`. `export` asks for confirmation first (pass `-y` to skip it), then writes the credentials as JSON (mode `0600`) and **deletes them from the local store**:

```bash
sxm auth export -y credentials.json   # local store now empty
sxm auth import credentials.json   # restore into the local secrets store
```

The local copy is deleted because the refresh token rotates on use: once the exported file is used, the refresh token in the local store is stale, so only one instance can use the credentials at a time. The exported JSON is a plain `Credentials` model; to use it as a Kubernetes Secret, create a `Secret` named `sxm-player` in the namespace, with a single `data` entry whose key is `credentials.json` and whose value is the exported JSON, base64-encoded (the API transport handles base64, and the [Kubernetes secrets backend](storage/secrets/kubernetes.md) reads it back as bytes). Set `SXM_SECRETS_BACKEND=kubernetes` and `SXM_SECRETS_NAMESPACE` to that namespace.

### Profiles

Profiles isolate the stored credentials so separate uses of `sxm` — an E2E test run, a second account — never share or clobber each other's auth. Set the profile with `--profile` (`-P`, or the `SXM_PROFILE` environment variable) before any subcommand; a profile name is 1-64 characters of letters, digits, dots, underscores, or hyphens:

```bash
sxm --profile work channels   # uses the `work` profile's credentials
sxm auth login --profile work
```

The profile resolves from `--profile`, then the `SXM_PROFILE` environment variable, then `default`. Each profile gets its own store: with the filesystem secrets backend, credentials live under `<secrets_root>/<profile>/` (the `default` profile keeps the historical layout, `<secrets_root>/`); with the keyring backend, they are stored under the `sxm-player:<profile>` service (service `sxm-player` for `default`). `sxm auth status` prints which profile it checked.

Tests must never use the `default` profile: run them with `SXM_PROFILE` (or `--profile`) set so the test suite never touches the credentials a real login wrote.

### HTTP Proxy Server

`sxm server` logs in to SXM and serves every channel and on-demand episode at `http://127.0.0.1:9999`:

```bash
sxm server
```

It reconnects on its own when the SXM session or the network fails. The proxy asks for no credentials of its own, so anyone who can reach the port can listen.

| Option          | Environment variable | Default                 | Sets                                                                      |
| --------------- | -------------------- | ----------------------- | ------------------------------------------------------------------------- |
| `--port` / `-p` | `SXM_PORT`           | `{{ cli.server_port }}` | The port to serve on. `0` picks a free one                                |
| `--host` / `-h` | `SXM_HOST`           | `{{ cli.host }}`        | The address to bind                                                       |
| `--quality`     | `SXM_QUALITY`        | `{{ cli.quality }}`     | The bitrate: `SMALL` (64 kbps), `MEDIUM` (128 kbps) or `LARGE` (256 kbps) |

```bash
sxm server --port 8000 --host 0.0.0.0 --quality MEDIUM
```

By default each command writes JSON logs to `$SXM_DATA_DIR/files/logs/<command>.log` — `server.log` for `sxm server` and `player.log` for `sxm player` (`--log-handler auto`, `--log-file-handler json`). Pass `--log-file <path>` to write elsewhere, or `--log-file none` to turn the log file off. A log file left by an earlier run is renamed first (`player.log` to `player.previous.log`), and the file is rotated every 24 hours to `player.1.log`, keeping the newest five. `--quiet` turns the console log off, and `--no-precache` stops the proxy from downloading upcoming segments ahead of the player. `sxm server --help` lists every option. There is no region option: US and Canadian accounts use the same API, and only a US account has been tested.

When the stored refresh token is rejected, `sxm server` and `sxm player` keep running on an anonymous session. The channel lineup still works, and nothing plays: `live.m3u8` answers `503`. Run `sxm auth login` again to fix it.

The proxy is also a library: [Bare HTTP Proxy Server](#bare-http-proxy-server) runs it from Python, and [HTTP Server](http-server.md) covers how it works.

### Streams

With the proxy running, open a stream URL in a player. `{channel}` is a channel's name, number, ID or GUID, so these all play Octane (`127.0.0.1:9999` is `sxm server`'s default port):

```text
{{ stream_url('octane') }}
{{ stream_url('37') }}
{{ stream_url('Octane') }}
{{ stream_url('0fed9647-cc82-24d7-526d-98762e8a52cd') }}
```

The data and stream routes all live under `/api/`:

| Route                                       | Serves                                                                                                | Content type            |
| ------------------------------------------- | ----------------------------------------------------------------------------------------------------- | ----------------------- |
| `/api/channels/`                            | The channel lineup, XTRA channels included                                                            | `application/json`      |
| `/api/channels/{channel}/`                  | One channel                                                                                           | `application/json`      |
| `/api/channels/{channel}/now-playing/`      | The cut airing on the channel                                                                         | `application/json`      |
| `/api/channels/{channel}/live.m3u8`         | The channel as an HLS playlist, for HLS players: VLC, mpv, ffmpeg, QuickTime                          | `application/x-mpegURL` |
| `/api/channels/{channel}/live.aac`          | The channel as one continuous AAC stream, for players that take a plain audio URL: MPD, moOde, ffplay | `audio/aac`             |
| `/api/channels/{channel}/live.m4a`          | The same audio in an M4A container, for players that need MP4                                         | `audio/mp4`             |
| `/api/channels/{channel}/live.mp3`          | The channel transcoded to MP3, for players that take neither HLS nor AAC                              | `audio/mpeg`            |
| `/api/channels/{channel}/{segment-path}`    | An AAC segment a channel playlist lists                                                               | `audio/x-aac`           |
| `/api/shows/`                               | Shows matching `q`, or one channel's shows with `channel_id`                                          | `application/json`      |
| `/api/shows/{show_id}/`                     | One show and its latest episodes                                                                      | `application/json`      |
| `/api/episodes/`                            | Episodes matching `q`, or one show's or channel's episodes with `show_id` or `channel_id`             | `application/json`      |
| `/api/episodes/{episode_id}/`               | One episode                                                                                           | `application/json`      |
| `/api/episodes/{episode_id}/stream.m3u8`    | The episode as an HLS playlist, for HLS players                                                       | `application/x-mpegURL` |
| `/api/episodes/{episode_id}/stream.aac`     | The episode as AAC with an exact length and byte ranges, for players that seek and for downloads      | `audio/aac`             |
| `/api/episodes/{episode_id}/stream.m4a`     | The episode in an M4A container, without seeking                                                      | `audio/mp4`             |
| `/api/episodes/{episode_id}/stream.mp3`     | The episode transcoded to MP3, without seeking                                                        | `audio/mpeg`            |
| `/api/episodes/{episode_id}/{segment-path}` | An AAC segment an episode playlist lists                                                              | `audio/x-aac`           |

This table lists what the API's OpenAPI 3.0 schema documents. The schema is at `/api/docs/openapi.json`, and `/api/docs/` browses it with Swagger UI, which loads its assets from the unpkg CDN. `/` and `/api/` redirect there.

- **Lineup filters.** `/api/channels/?channel_type=music--rock` narrows the lineup by a catalog filter id (`music`, `talk`, `sports`, `in-library`, or a genre id such as `music--rock`), and `?sort=` orders it (`ALPHABETICAL_ASC`, `CHANNEL_NUMBER_ASC` or `RECENTLY_PLAYED`).
- **On-demand filters.** `/api/shows/` needs `q` or `channel_id`, and `/api/episodes/` needs `q`, `show_id` or `channel_id`. `channel_id` takes a channel's name, number, ID or GUID. Next to `q` or `show_id` it keeps only that channel's results.
- **Song titles in the stream.** `live.aac`, `live.mp3`, `stream.aac` and `stream.mp3` carry icecast ICY metadata for a request that sends an `Icy-MetaData: 1` header.
- **Keys.** `/key/{key-id}/` serves the AES-128 key a playlist's `#EXT-X-KEY` line names. It sits outside `/api/` and the schema, because playlists embed its absolute path.
- **Trailing slashes.** A JSON or docs route ends in a slash, and a request without it answers `308` to the canonical URL. A file route (`live.m3u8`, `stream.mp3`, `openapi.json`, a segment) never does, and answers `404` with one.
- **Errors.** An unknown channel, show or episode answers `404`, a missing query parameter `400`, and a failed lookup at SXM `503`.

Record a channel with `ffmpeg` to check the proxy (at `sxm server`'s default port). Both commands run until `ffmpeg` is stopped, and both keep the source AAC audio:

```bash
ffmpeg -nostdin -y -i http://127.0.0.1:9999/api/channels/octane/live.m3u8 \
    -c:a copy -bsf:a aac_adtstoasc output.m4a
ffmpeg -nostdin -y -i http://127.0.0.1:9999/api/channels/octane/live.aac \
    -c:a copy output.aac
```

### Channels

`sxm channels` prints the lineup: the ID, number and name of every channel, XTRA channels included.

```bash
sxm channels
sxm channels --channel-type music--rock --sort ALPHABETICAL_ASC
sxm channels octane
sxm channels --output csv
```

- `--channel-type` and `--sort` take the same values as the [lineup filters](#streams) of `/api/channels/`.
- A channel's name, number, ID or GUID prints that channel alone: the JSON the proxy serves at `/api/channels/{channel}/`.
- `--output csv` prints the lineup as CSV: a header, then one `channel_number,name,channel_id,type` row per channel, where `type` is `satellite`, `streaming` (no satellite feed) or `xtra`. Only the lineup has a CSV form.

The lineup is cached under the cache root: the CLI uses the `cli` scope for a day (`$XDG_CACHE_HOME/sxm-player/channels/cli.json`, `~/.cache/sxm-player/channels/cli.json` by default), and the HTTP server uses its own `http` scope for an hour (`channels/http.json`). `--cache-dir` (or `SXM_CACHE_DIR`) moves the cache root. Delete the file to refresh it. Favorites always come live from your account.

The lineup rotates through the year, and `sxm channels` always prints the current one. The [Channels](channels.md) page keeps a snapshot of it.

### Now Playing

```bash
sxm channels now-playing octane
```

```text
Currently playing on octane
  Title: Ten Thousand Fists
  Artist: Disturbed
  Album: Ten Thousand Fists
```

Piped, or with `--output json`, the command prints the JSON the proxy serves at `/api/channels/{channel}/now-playing/`:

```json
{
    "channel_id": "octane",
    "title": "Ten Thousand Fists",
    "artist": "Disturbed",
    "album": "Ten Thousand Fists",
    "show_title": "Octane",
    "images": [
        {
            "name": "tile_aspect_1x1",
            "url": "https://imgsrv-sxm-prod-device.streaming.siriusxm.com/...",
            "width": 450,
            "height": 450
        }
    ],
    "played_at_ms": 1626294400000
}
```

`images` carries the album art, or the show art when the cut has none. `played_at_ms` is when the cut started airing, in epoch milliseconds.

- An [XTRA channel](#xtra-channels) has no live data: the command fails with an error that says so, and the route answers `422`.
- A channel SXM has no live data for answers `503`.
- A few live channels (play-by-play sports, some talk) publish no cut timeline. For those `sxm` reports the title and artist from SXM's public "look around" feed.

### On-Demand Shows and Episodes

| Command                               | Prints                              |
| ------------------------------------- | ----------------------------------- |
| `sxm shows search <query>`            | The shows matching a query          |
| `sxm shows <show_id>`                 | One show and its latest episodes    |
| `sxm shows --channel-id <channel>`    | A channel's shows                   |
| `sxm episodes search <query>`         | The episodes matching a query       |
| `sxm episodes <episode_id>`           | One episode                         |
| `sxm episodes --show <show_id>`       | A show's episodes                   |
| `sxm episodes --channel-id <channel>` | A channel's episodes                |
| `sxm episodes download <episode_id>`  | The path of the audio file it saves |

The ID column of a listing (`guid` in JSON) is the ID the other commands take. `--channel-id` also narrows `sxm shows search`, `sxm episodes search` and `sxm episodes --show` to one channel.

```bash
sxm episodes download <episode_id> --format mp3 --output-file episode.mp3
```

- `--format` is `m4a` (the source AAC in an M4A container), `mp3` (transcoded) or `aac` (the raw stream). The default is `m4a`.
- `--output-file` sets the path, and warns when its extension does not match the format. The default is `<Show> - <Title>.<format>` in the working directory.
- `--output json` prints the path, the format and the size in bytes, and hides the progress bar.

The audio is written to a hidden `.part` file next to the target and renamed when the download completes.

### XTRA Channels

XTRA channels, such as Nitro and Octane Top Hits, play a shuffled queue of curated clips instead of a live broadcast. They are in the lineup and stream from the same URLs as every other channel. Two things differ:

- They have no [now-playing](#now-playing) data.
- `sxm channels --output csv` gives them the type `xtra`, and the Python API flags them with `XMChannel.is_xtra`.

## Python API

The CLI is built on two Python clients. `SXMClient` is the synchronous one, for scripts. `SXMClientAsync` has the same methods as coroutines, for `asyncio` applications. The [API Reference](api.md) lists every method and model.

### SXM Client

```python
from sxm import QualitySize, SXMClient

sxm = SXMClient(quality=QualitySize.LARGE_256k)
assert sxm.authenticate()
```

`authenticate()` refreshes the stored credentials and returns `False` when the refresh token is rejected or cannot be reached. It does not raise. Any request logs in on demand, so the call is optional, but it is how to find out early that the stored credentials are wrong: with a rejected refresh the client falls back to an anonymous session, which can browse the lineup and cannot play anything. The session renews itself, so one login is enough.

The client is a context manager: `with SXMClient(...) as sxm:` closes its HTTP session on exit.

#### Channel Lineup

```python
channels = sxm.channels              # Dict[str, XMChannel] keyed by GUID, in channel number order
favorites = sxm.favorite_channels    # the same mapping, favorites only
octane = sxm.get_channel('octane')   # None when there is no such channel
```

`get_channel()` takes a channel's name, number, ID or GUID. A name also matches in its dashed form (`siriusxm turbo` as `siriusxm-turbo`) and without `siriusxm` (`turbo`), and `XMChannel.normalized_names` lists every key a channel answers to. Three flags sort the lineup: `XMChannel.is_xtra` for XTRA channels, `ip_only` for channels with no satellite feed, and `is_favorite` for the ones saved to the account's library.

The lineup is also available as the raw dictionaries SXM sends, which `XMChannel.from_dict` parses:

```python
from sxm import ChannelSort, ChannelType, MusicChannelType

channels = sxm.get_channels()                    # live channels
channels = sxm.get_channels(xtra_channels=True)  # XTRA channels appended
xtra = sxm.get_xtra_channels()                   # XTRA channels only

music = sxm.get_channels(channel_type=ChannelType.MUSIC)
rock = sxm.get_channels(channel_type=MusicChannelType.ROCK)
alpha = sxm.get_channels(sort=ChannelSort.ALPHABETICAL)
```

`channel_type` takes a `ChannelType`, a genre member (`MusicChannelType`, `TalkChannelType`, `SportsChannelType`) or a raw filter id string. An unknown filter id filters nothing. `iter_channels()` and `iter_xtra_channels()` take the same arguments and yield the dictionaries one catalog page at a time.

#### Live Data

```python
from sxm import XMLiveChannel

data = sxm.get_now_playing(octane)
now_playing = XMLiveChannel.from_dict(data)
current_song = now_playing.get_latest_cut().cut
```

`get_now_playing()` returns the channel's live timeline as SXM sends it, or `None` when SXM has no live data for the channel, which is always the case for an XTRA channel. `XMLiveChannel` parses it into episode and cut markers: `get_latest_cut()`, `get_latest_episode()` and `get_latest_song()` return the marker airing at a given time (now by default), and `song_cuts` lists the songs in the cut history.

An `update_handler` callback passed to the client receives the same dictionary when a channel is tuned and each time its playlist is fetched, at most once every `update_interval` seconds (5 by default). For an XTRA channel it also receives SXM's raw tune and peek responses. Only the live channel data carries an `items` or `episodes` list: for an XTRA channel its `type` is `channel-xtra`, `episodes` is empty, and `items` holds a `SONG` cut for each clip that is a whole track.

#### Playlists and Segments

```python
playlist = sxm.get_playlist('octane')
paths = [line for line in playlist.splitlines() if line.endswith('.aac')]
segment = sxm.get_segment(paths[-1])
```

- `get_playlist()` returns the HLS playlist text for a channel ID. A channel is tuned once and its stream URLs are reused until shortly before they expire, about a day later. `use_cache=False` tunes it again.
- `get_segment()` returns the bytes of a segment the playlist lists, or `None` when SXM does not have it. It raises `SegmentRetrievalException` when the channel's stream URLs have lapsed: fetch the playlist again. A segment path only resolves on the client that built the playlist.
- Segments are AES-128 encrypted. Each `#EXT-X-KEY` line of a playlist names its key as `/key/<key-id>`, and `get_playback_key('<key-id>')` returns the 16 key bytes.
- Every live channel has a primary and a secondary stream. `set_primary(False)` selects the secondary one for every channel. When a channel's playlist fetch fails on its stream and the other one answers, that channel alone moves to the other stream and stays there until it fails in turn. The two streams number their segments independently, so the playlist keeps its media sequence continuous across the move and a player carries on where it was.

### Shows and Episodes

```python
shows = sxm.search_shows('howard stern')
show_id = shows[0]['entity']['id']

show = sxm.get_show(show_id)
episodes = sxm.get_show_episodes(show_id)
episode_id = episodes[0]['entity']['id']

episode = sxm.get_episode(episode_id)
playlist = sxm.get_episode_playlist(episode_id)
```

| Method                                  | Returns                                                  |
| --------------------------------------- | -------------------------------------------------------- |
| `search_shows(query)`                   | The shows matching a query                               |
| `get_show(show_id)`                     | One show                                                 |
| `get_show_episodes(show_id)`            | The episodes a show's page lists                         |
| `get_channel_shows(channel)`            | The shows an `XMChannel`'s page lists                    |
| `search_episodes(query)`                | The episodes matching a query                            |
| `get_episode(episode_id)`               | One episode, as its `entity` and its playback `metadata` |
| `get_channel_episodes(channel)`         | The episodes an `XMChannel`'s page lists                 |
| `get_episode_playlist(episode_id)`      | The episode's HLS playlist text                          |
| `get_episode_segment(episode_id, name)` | The bytes of a segment the episode's playlist lists      |

The results are SXM's own dictionaries. `get_show()` returns the show itself, and an entry of a list wraps its show or episode in `entity`, so its ID is `['entity']['id']`. Every method returns `None` when SXM cannot serve the request or does not know the ID, and a search without a match returns an empty list.

### Async Client

`SXMClientAsync` is the same client for `asyncio` code. Every method that makes a request is a coroutine, and the lineup properties (`channels`, `favorite_channels`) are awaited:

```python
import asyncio

from sxm import SXMClientAsync, XMLiveChannel


async def main() -> None:
    sxm = SXMClientAsync()

    if await sxm.authenticate():
        octane = await sxm.get_channel('octane')
        data = await sxm.get_now_playing(octane)
        now_playing = XMLiveChannel.from_dict(data)
        print(now_playing.get_latest_cut().cut.title)

    await sxm.close()


asyncio.run(main())
```

Call `close()` when done: it releases the HTTP session and is safe to call more than once. The async client is also a context manager: `async with SXMClientAsync(...) as sxm:` closes the session on exit.

### Bare HTTP Proxy Server

`run_http_server` logs in and serves the same routes as `sxm server`, with no supervision: nothing reconnects for it. It blocks until interrupted, and exits when the login fails.

```python
from sxm import SXMClient, run_http_server

sxm = SXMClient()

# serves on http://0.0.0.0:9000; pass ip='127.0.0.1' for loopback only
run_http_server(sxm, 9000)
```

`make_http_application` builds the same aiohttp application without running it, and `make_apis` with `make_http_dispatcher` gives the request handlers to mount in an application of your own:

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

sxm = SXMClientAsync()

if asyncio.run(sxm.authenticate()):
    # the ready-made app, with the routes of `sxm server`
    app = make_http_application(sxm)

    # or mount the handlers into your own application
    custom = web.Application(middlewares=[trailing_slash_middleware])
    custom.router.add_get('/{_:.*}', make_http_dispatcher(make_apis(sxm)))
```

`make_apis` returns the handlers in a dict keyed `key`, `channels`, `shows` and `episodes`. `precache=False`, on `make_apis` or `make_http_application`, turns off the background segment prefetching.
