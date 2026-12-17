# Usage

!!! warning "Designed for personal use only"

    `sxm-player` is a 100% unofficial project and you use it at your own risk. See
    the [home page](index.md) for details.

## Docker

If you prefer to use `sxm-player` via a Docker container, check out
[sxm-docker](https://github.com/AngellusMortis/sxm-docker).

## Command Line Interface

Everything is outlined via the command line with the `--help` option:

```bash
sxm-player --help
```

### Basic Options

Without declaring a player class argument, `sxm-player` runs as an HLS proxy,
similar to the underlying [`sxm`](https://angellusmortis.github.io/sxm-client/usage/)
proxy server — but supervised. It is a lot
more resilient to network interruptions or SXM playback errors: when the
stream misbehaves, the SXM client worker is torn down and respawned
automatically.

Minimally, you must provide your SXM username and password. Credentials are
optional arguments — if one is left off, `sxm-player` prompts for it:

```bash
sxm-player --username myuser --password mypassword
```

Credentials can also be passed via the `SXM_USERNAME` and `SXM_PASSWORD`
environment variables:

```bash
export SXM_USERNAME=myuser
export SXM_PASSWORD=mypassword
sxm-player
```

The commonly-used options also read from environment variables:

| Option                 | Flag       | Environment variable | Default      |
| ---------------------- | ---------- | -------------------- | ------------ |
| `--port` / `-p`        | port       | `SXM_PORT`           | 9999         |
| `--host` / `-h`        | bind IP    | `SXM_HOST`           | `127.0.0.1`  |
| `--region` / `-r`      | US or CA   | `SXM_REGION`         | `US`         |
| `--quality` / `-q`     | see below  | `SXM_QUALITY`        | `LARGE_256k` |
| `--no-precache` / `-n` | toggle     | `SXM_PRECACHE`       | on           |
| `--log-handler`        | log format | `SXM_LOG_HANDLER`    | auto         |
| `--verbose` / `-v`     | debug logs | `SXM_DEBUG`          | off          |

Console logs render rich-formatted when attached to a terminal and JSON
when piped; `--log-handler rich` / `json` / `plain` forces a format (plain
keeps the classic log line, minus the color). The `--log-file` file always
uses the plain format.

Stream quality is selectable with `--quality` / `-q`:

| Flag value    | Nominal bitrate |
| ------------- | --------------- |
| `SMALL_64k`   | 64 kbps         |
| `MEDIUM_128k` | 128 kbps        |
| `LARGE_256k`  | 256 kbps        |

### Streams

The proxy serves on `http://127.0.0.1:9999` by default. Any player that
supports HLS streams (VLC, ffmpeg, QuickTime, etc.) can play a channel at
`http://127.0.0.1:9999/<channel>.m3u8`, where `<channel>` is the channel's
name, channel number, channel ID, or GUID — Octane, for example, is reachable
at {{ stream_url('octane') }}, or equivalently `{{ stream_url('37') }}` or
`{{ stream_url('Octane') }}`.

XTRA shuffle channels — channel numbers of 1000 and up, like Nitro or
Octane Top Hits — are part of the lineup and tune like any other channel
at `<channel>.m3u8`. They play curated clips instead of a live broadcast,
so they carry no now-playing metadata: archiving still works, but there
are no cut markers for the processor to splice songs from.

Besides the segmented HLS playlist, each channel also serves a continuous
ADTS AAC stream at `<channel>.aac` — an endless, icecast-style byte stream
of the decrypted audio, suitable for players that handle aac natively
instead of HLS.

Verify the proxy is working with `ffmpeg`:

```bash
sxm-player
ffmpeg -y -i http://127.0.0.1:9999/octane.m3u8 -f mp2 output.mp3
```

`output.mp3` should be a valid audio file with output from the stream. The same
check with any channel id, name, number, or GUID is available as a just recipe:
`just ffmpeg nitro` records the HLS playlist and `just ffmpeg nitro aac`
records the continuous AAC stream (extra arguments pass through to ffmpeg).

Canadian subscribers need to change the region to `CA`:

```bash
sxm-player -r CA
```

### Archiving and Processing

`sxm-player` can automatically archive MP3 files of the HLS streams it plays
and splice them into separate song and show files. It also keeps them
cataloged in a SQLite database so you can query what songs it has stored for
playback:

```bash
sxm-player --output-folder /path/to/output
```

This creates the following directory structure in the output folder:

```
archive
    <channel_id>
        <channel_id>.<start_time>.<end_time>.mp3
processed
    <channel_id>
        shows
            ... organized mp3 files for shows here
        songs
            ... organized mp3 files for songs here
    songs.db
streams
    <channel_id>.mp3
```

You should never touch any of these files while `sxm-player` is running,
especially the MP3 files in the `streams` folder.

MP3 files for songs/shows are not currently tagged with any metadata because
the splices are not a perfect fit for when the song/show starts. As a result,
do not use the generated MP3 files in any other type of music player; help
improving the fit would be appreciated!

### Config File

`sxm-player` can load any setting from a TOML config file. The key for
any setting is the same as the long version of the option with `-` replaced
with `_`:

```toml
username = "user@example.com"
password = "not_a_real_password"
port = 8000
host = "0.0.0.0"
region = "CA"
output_folder = "/path/to/output"
```

```bash
sxm-player -c /path/to/config.toml
```

### Player Classes

`sxm-player` offers a pluggable way to create players that run on top of it.
To use a player class, add it to the end of the `sxm-player` command as an
argument (or via the `SXM_PLAYER_CLASS` environment variable):

```bash
sxm-player PlayerClass
```

Known pluggable player classes you can use to extend `sxm-player`:

- [sxm-discord](https://github.com/AngellusMortis/sxm-discord): A Discord bot
  that lets you play SXM content

If you have developed your own player class, make a PR to add it here! Or make
an issue to have it added.

#### CLIPlayer

Out of the box, `sxm-player` provides one player class: `CLIPlayer`. This
player records SXM channels to MP3 files on disk locally, pulling each
channel straight from the SXM proxy:

```bash
sxm-player CLIPlayer --channel-id octane --filename octane.mp3
```

Pass `--channel-id` more than once to record several channels at once. With
a single channel `--filename` picks the output file; with several channels
it is not allowed and each channel records into its own file derived from
the default `player.mp3`:

```bash
sxm-player CLIPlayer --channel-id octane --channel-id nitro
# records to player.octane.mp3 and player.nitro.mp3
```

Both of `CLIPlayer`'s options also read from environment variables:
`SXM_CLI_CHANNEL_ID` (whitespace-separated for multiple channels) and
`SXM_CLI_FILENAME`. In a [config file](#config-file), `channel_id` is a
list: `channel_id = ["octane", "nitro"]`.

## Python API

`sxm-player` is primarily a command line application, but its building blocks
are importable for player-class authors and anyone embedding the supervised
proxy in a larger application. They are re-exported from the root package,
so `from sxm_player import BasePlayer, BaseWorker, Episode, PlayerState, Runner, Song`
works without reaching into submodules (`sxm_player.players`,
`sxm_player.workers`, and the event queue remain importable as well).

### Writing a player class

A player class subclasses `BasePlayer` and registers itself on the CLI by
being named as the trailing argument to `sxm-player`. It contributes two
things: extra command-line options (click `Parameter` objects from
`get_params()`), and the worker it wants spawned (from `get_worker_args()`),
which receives the parsed player options through the click context's `meta`:

```python
from typing import ClassVar, List, Optional, Tuple, Type

import click

from sxm_player.players import BasePlayer, Option
from sxm_player.workers import BaseWorker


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

Run it with `sxm-player MyParamsPlayer --my-option value`; typer resolves the
class name against `sxm_player.players` (or a full dotted path) and validates
that it inherits from `BasePlayer`.

### Supervised runtime

The runtime a player plugs into lives in `Runner`: it spawns multiprocessing
workers, routes events between them over an event queue, and supervises
restarts. `PlayerState` is the shared state object the main loop maintains —
the parsed channel lineup, live metadata, stream data, and the reconnect
cooldown bookkeeping. Handlers in `sxm_player.handlers` react to the event
types defined in `sxm_player.queue`.

See the [API Reference](api.md) for the player, state, queue, and runner
interfaces.

The SXM session, channel models, and HLS proxy underneath are provided by
[sxm-client](https://angellusmortis.github.io/sxm-client/); see its
[API Reference](https://angellusmortis.github.io/sxm-client/api/) for those
interfaces.
