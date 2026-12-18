# Usage

!!! warning "Designed for personal use only"

    `sxm` is a 100% unofficial project and you use it at your own risk. See
    the [home page](index.md) for details.

## Docker

If you prefer to use `sxm` via a Docker container, check out
[sxm-docker](https://github.com/AngellusMortis/sxm-docker).

## Command Line Interface

Everything is outlined via the command line with the `--help` option:

```bash
sxm player --help
sxm server --help
```

### Basic Options

`sxm player` runs the supervised HLS proxy plus a player app; the built-in
`CLIPlayer` runs by default and records the channels passed with
`--channel-id` (see [CLIPlayer](#cliplayer)). Naming another player class as
the trailing argument swaps it out. `sxm server` runs the proxy alone, with
no player or archiver.

Both are a lot more resilient to network interruptions or SXM playback
errors than the bare client: when the stream misbehaves, the SXM client
worker is torn down and respawned automatically.

Minimally, you must provide your SXM username and password. Credentials are
optional arguments — if one is left off, `sxm` prompts for it:

```bash
sxm player --username myuser --password mypassword
```

Credentials can also be passed via the `SXM_USERNAME` and `SXM_PASSWORD`
environment variables:

```bash
export SXM_USERNAME=myuser
export SXM_PASSWORD=mypassword
sxm player --channel-id octane
```

The commonly-used options also read from environment variables (the
archiving options `--format` and `--stream-reset-time` apply to
`sxm player` only):

| Option                 | Flag        | Environment variable    | Default             |
| ---------------------- | ----------- | ----------------------- | ------------------- |
| `--port` / `-p`        | port        | `SXM_PORT`              | 9999                |
| `--host` / `-h`        | bind IP     | `SXM_HOST`              | `127.0.0.1`         |
| `--quality`            | see below   | `SXM_QUALITY`           | `LARGE_256k`        |
| `--no-precache` / `-n` | toggle      | `SXM_PRECACHE`          | on                  |
| `--format`             | m4a/aac/mp3 | `SXM_FORMAT`            | m4a                 |
| `--stream-reset-time`  | HH:MM       | `SXM_STREAM_RESET_TIME` | 03:00               |
| `--log-handler`        | log format  | `SXM_LOG_HANDLER`       | auto                |
| `--log-file-handler`   | file fmt    | `SXM_LOG_FILE_HANDLER`  | json                |
| `--log-file-verbose`   | file level  | `SXM_LOG_FILE_VERBOSE`  | follows `--verbose` |
| `--quiet` / `-q`       | mute        | `SXM_QUIET`             | off                 |
| `--verbose` / `-v`     | debug logs  | `SXM_DEBUG`             | off                 |

Console logs render rich-formatted when attached to a terminal and JSON
when piped; `--log-handler rich` / `json` / `plain` forces a format (plain
keeps the classic log line, minus the color). `--quiet` silences the
console entirely. `--log-file` writes an additional log file alongside the
console output; `--log-file-handler` picks its format (`json`, the default,
or `plain`). `--log-file-verbose` / `--no-log-file-verbose` force the file's
level to debug / info instead of following `--verbose`; `--verbose
--no-log-file-verbose` gives a debug console with an info file, and
`--log-file-verbose` alone gives an info console with a debug file. Under
`--quiet` the console is gone, so a `plain` or `json` `--log-handler`
describes the file instead, and `rich` there is an error.

Stream quality is selectable with `--quality`:

| Flag value    | Nominal bitrate |
| ------------- | --------------- |
| `SMALL_64k`   | 64 kbps         |
| `MEDIUM_128k` | 128 kbps        |
| `LARGE_256k`  | 256 kbps        |

`--format` picks the audio container for every recording the run makes:
CLIPlayer output files, archive chunks, and processed songs/shows alike.
`m4a` (the default) keeps the source-quality AAC, stored as `.aac` for the
rolling stream buffer and wrapped losslessly into `.m4a` for archive chunks
and processed songs. `aac` keeps the raw source AAC everywhere (`.aac`
files). `mp3` transcodes to a lossy 320 kbps MP3 (`.mp3` files).

### Streams

The proxy serves on `http://127.0.0.1:9999` by default. Any player that
supports HLS streams (VLC, ffmpeg, QuickTime, etc.) can play a channel at
`http://127.0.0.1:9999/api/channels/<channel>/live.m3u8`, where `<channel>` is the
channel's name, channel number, channel ID, or GUID — Octane, for example, is
reachable at {{ stream_url('octane') }}, or equivalently `{{ stream_url('37') }}`
or `{{ stream_url('Octane') }}`. The full route catalog lives in the
[bare-proxy docs](../usage.md#streams).

Two instances cannot share one proxy port. Pass `--port 0` to the
second instance and it auto-selects a free TCP port for the proxy (logged as
`Auto-selected SXM server port: <port>` at startup) plus a free UDP playback
port per recorder, so it coexists with an instance already running on the
default port. The fixed-port playback derivation (`--port` + 1 per recorder)
is unchanged; only `--port 0` instances allocate dynamically. Unix-socket
playback keeps its sockets in the output folder's `sockets/` subfolder — or
one shared temp dir (`sxm-sockets` under the system temp folder)
when no output folder is set — with the instance's proxy port in the file
name so concurrent runs stay out of each other's way.

XTRA shuffle channels — channel numbers of 1000 and up, like Nitro or
Octane Top Hits — are part of the lineup and tune like any other channel
at `/api/channels/<channel>/live.m3u8`. They play curated clips instead of a live
broadcast, so they carry no now-playing metadata: archiving still works, but
there are no cut markers for the processor to splice songs from.

Besides the segmented HLS playlist, each channel also serves a continuous
ADTS AAC stream at `/api/channels/<channel>/live.aac` — an endless,
icecast-style byte stream of the decrypted audio, suitable for players that
handle AAC natively instead of HLS. `live.aac` and `live.mp3` can also carry
icecast ICY metadata (send an `Icy-MetaData: 1` request header). Two
remux/transcode variants exist for players that speak neither HLS nor AAC:
`live.m4a` wraps the same AAC stream in a container (needs `ffmpeg`), and
`live.mp3` transcodes to MP3 (needs `ffmpeg`). The route catalog and the
ffmpeg requirement live in the [bare-proxy docs](../usage.md#streams).

Verify the proxy is working with `ffmpeg`:

```bash
sxm server
ffmpeg -nostdin -y -i http://127.0.0.1:9999/api/channels/octane/live.m3u8 \
    -c:a copy -bsf:a aac_adtstoasc output.m4a
```

`output.m4a` should be a valid audio file with output from the stream, keeping
the source AAC audio bit-for-bit. The same check with any channel id, name,
number, or GUID is available as a just recipe: `just ffmpeg nitro` records the
HLS playlist into an `.m4a` and `just ffmpeg nitro aac` copies the continuous
AAC stream into an `.aac` (extra arguments pass through to ffmpeg).

### Archiving and Processing

`sxm player` can automatically archive the HLS streams it plays and splice
them into separate song and show files, keeping the source AAC audio. It also
keeps them cataloged in a SQLite database so you can query what songs it has
stored for playback. Pass `--output-folder` along with the channels
`CLIPlayer` should record; each channel gets its own HLS recorder, archiver,
and processor once the SXM client connects:

```bash
sxm player --channel-id octane --channel-id nitro --output-folder /path/to/output
```

This creates the following directory structure in the output folder:

```
archive
    <channel_id>
        <channel_id>.<start_time>.<end_time>.m4a
processed
    <channel_id>
        shows
            ... organized m4a files for shows here
        songs
            ... organized m4a files for songs here
    songs.db
sockets
    <channel_id>.<port>.sock
streams
    <channel_id>.aac
```

You should never touch any of these files while `sxm` is running,
especially the growing stream files in the `streams` folder. The
`sockets` folder only appears when a player uses unix-socket playback;
its transient socket files are recreated on demand and safe to delete
between runs.

The song database stores every file path relative to the `processed`
folder, so the output tree moves without orphaning cataloged files. A
database whose rows point at a different location is adopted with a
one-shot migration:

```bash
sxm player --output-folder /path/to/output \
    --rebase-paths /old/path/to/processed
```

Every row under the old processed folder is rewritten relative to the
database and any missing database columns are added automatically; the
player then exits without starting.

Song and show files are not currently tagged with any metadata because the
splices are not a perfect fit for when the song/show starts. As a result, do
not use the generated files in any other type of music player; help improving
the fit would be appreciated!

Songs and shows are spliced with a few seconds of padding on either side
to make sure nothing is cut off. A cut longer than a single archive
chunk — a show, or a song straddling a chunk boundary — is assembled
from every chunk it spans. Archive chunks are kept for 24 hours, but a
chunk a show still needs is never deleted by this cleanup, so a slow
processor cannot cause a show to be recorded over before it is spliced.

Stream buffers grow for as long as their recorder runs, so each one is
restarted once a day: at the local time set by `--stream-reset-time`
(default `03:00`, not UTC), any buffer longer than 12 hours is stopped,
deleted, and started fresh. The reset defaults to a low-contention hour
and disconnects that channel briefly; only the archive chunk live at the
reset loses its tail, and nothing already spliced from the archive is
affected.

### Config File

`sxm player` can load any setting from a TOML config file. The key for
any setting is the same as the long version of the option with `-` replaced
with `_`:

```toml
username = "user@example.com"
password = "not_a_real_password"
port = 8000
host = "0.0.0.0"
output_folder = "/path/to/output"
```

```bash
sxm player -c /path/to/config.toml
```

### Player Classes

`sxm player` offers a pluggable way to create players that run on top of it.
To use a player class, add it to the end of the `sxm player` command as an
argument (or via the `SXM_PLAYER_CLASS` environment variable) — the default
is the built-in `CLIPlayer`:

```bash
sxm player PlayerClass
```

Known pluggable player classes you can use to extend `sxm player`:

- [sxm-discord](https://github.com/AngellusMortis/sxm-discord): A Discord bot
  that lets you play SXM content

If you have developed your own player class, make a PR to add it here! Or make
an issue to have it added.

#### CLIPlayer

Out of the box, `sxm player` runs `CLIPlayer`, either named explicitly or as
the default. This player records SXM channels to audio files on disk locally,
pulling each channel straight from the SXM proxy and keeping the source AAC
audio in an M4A container:

```bash
sxm player --channel-id octane --filename octane.m4a
```

Pass `--channel-id` more than once to record several channels at once. With
a single channel `--filename` picks the output file; with several channels
it is not allowed and each channel records into its own file derived from
the default `player.m4a`:

```bash
sxm player --channel-id octane --channel-id nitro
# records to player.octane.m4a and player.nitro.m4a
```

Pass `--format mp3` to transcode to MP3 instead, swapping the
default filenames to `player.mp3` / `player.<channel>.mp3` and re-encoding the
recordings at a lossy 320 kbps:

```bash
sxm player --format mp3 --channel-id octane --channel-id nitro
# records to player.octane.mp3 and player.nitro.mp3
```

Pass `--format aac` to keep the raw AAC stream without the M4A container:

```bash
sxm player --format aac --channel-id octane
# records to player.aac
```

An explicit `--filename` whose extension disagrees with the requested codec
gets a loud warning before recording continues.

With `--output-folder`, the channels feed the
[archiving pipeline](#archiving-and-processing) instead: no
`player.<channel>.m4a` files are written, unless a single channel also
passes `--filename` to record one alongside the archive.

Both of `CLIPlayer`'s options also read from environment variables:
`SXM_CLI_CHANNEL_ID` (whitespace-separated for multiple channels) and
`SXM_CLI_FILENAME`. In a [config file](#config-file), `channel_id` is a
list: `channel_id = ["octane", "nitro"]`.

## Python API

`sxm player` is primarily a command line application, but its building blocks
are importable for player-class authors and anyone embedding the supervised
proxy in a larger application. They are re-exported from the root package,
so `from sxm.player import BasePlayer, BaseWorker, Episode, PlayerState, Runner, Song`
works without reaching into submodules (`sxm.player.players`,
`sxm.player.workers`, and the event queue remain importable as well).

### Writing a player class

A player class subclasses `BasePlayer` and registers itself on the CLI by
being named as the trailing argument to `sxm player` (the default,
`CLIPlayer`, is registered the same way). It contributes two
things: extra command-line options (click `Parameter` objects from
`get_params()`), and the worker it wants spawned (from `get_worker_args()`),
which receives the parsed player options through the click context's `meta`:

```python
from typing import ClassVar, List, Optional, Tuple, Type

import click

from sxm.player.players import BasePlayer, Option
from sxm.player.workers import BaseWorker


class MyParamsPlayer(BasePlayer):
    params: ClassVar[List[click.Parameter]] = [
        Option("--my-option", type=str, help="An extra option"),
    ]

    @staticmethod
    def get_params() -> List[click.Parameter]:
        return MyParamsPlayer.params

    @staticmethod
    def get_worker_args(
        runner, state, **kwargs
    ) -> Optional[Tuple[Type[BaseWorker], str, dict]]:
        context = click.get_current_context()
        return (MyWorker, MyWorker.NAME, {"my_option": context.meta["my_option"]})
```

Run it with `sxm player MyParamsPlayer --my-option value`; typer resolves the
class name against `sxm.player.players` (or a full dotted path) and validates
that it inherits from `BasePlayer`.

### Supervised runtime

The runtime a player plugs into lives in `Runner`: it spawns multiprocessing
workers, routes events between them over an event queue, and supervises
restarts. `PlayerState` is the shared state object the main loop maintains —
the parsed channel lineup, live metadata, stream data, and the reconnect
cooldown bookkeeping. Handlers in `sxm.player.handlers` react to the event
types defined in `sxm.player.queue`.

See the [API Reference](api.md) for the player, state, queue, and runner
interfaces.

The SXM session, channel models, and the bare HLS proxy underneath are
covered by the client pages: see the [API Reference](../api.md) and
[Usage](../usage.md) for those interfaces.
