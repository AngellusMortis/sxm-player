# Usage

`sxm player` runs the supervised [HTTP proxy](../usage.md#http-proxy-server) with a player on top of it. The built-in player, `CLIPlayer`, records channels to audio files, or archives them into a folder of songs and shows.

```bash
sxm player --help
```

The [credentials](../usage.md#credentials) and the proxy options (`--host`, `--quality`) are the same as for `sxm server`; `--port` differs — the player auto-selects a free port by default (`--port 0`), while the server keeps the hardcoded default. The [stream URLs](../usage.md#streams) work the same, with the port the player logged. The examples below leave the credentials out.

## Docker

If you prefer to use `sxm` via a Docker container, check out [sxm-docker](https://github.com/AngellusMortis/sxm-docker).

## Record to a File

```bash
sxm player --channel-id octane --filename octane.m4a
```

The recording keeps the source AAC audio and runs until `sxm player` is stopped.

| Option         | Environment variable | Default      | Sets                                                                                                     |
| -------------- | -------------------- | ------------ | -------------------------------------------------------------------------------------------------------- |
| `--channel-id` | `SXM_CLI_CHANNEL_ID` | required     | A channel to record, by name, number, ID or GUID. Repeat it to record several channels at once           |
| `--filename`   | `SXM_CLI_FILENAME`   | `player.m4a` | The file to record to. Only with one channel                                                             |
| `--format`     | `SXM_FORMAT`         | `m4a`        | The audio format: `m4a` (the source AAC in an M4A container), `aac` (the raw AAC) or `mp3` (at 320 kbps) |

Several channels record to one file each, named after the channel:

```bash
sxm player --channel-id octane --channel-id nitro
# records to player.octane.m4a and player.nitro.m4a
```

`--format` also changes the default names (`player.mp3`, `player.octane.mp3`). A `--filename` whose extension disagrees with `--format` prints a warning, and the extension decides what is written. `SXM_CLI_CHANNEL_ID` separates several channels with spaces.

## Archiving and Processing

With `--output-folder` (`-o`, or `SXM_OUTPUT_FOLDER`) the channels are archived instead: each one is recorded continuously, and its songs and shows are spliced into files of their own and cataloged in a SQLite database.

```bash
sxm player --channel-id octane --channel-id nitro --output-folder /path/to/output
```

No `player.*` file is written, unless a single channel also passes `--filename`. The output folder fills in like this:

```text
archive
    <channel_id>
        <channel_id>.<start_time>.<end_time>.m4a
processed
    <channel_id>
        shows
            <Show>
                <Title>.<YYYY-MM-DD-HH.MM>.<guid>.m4a
        songs
            <Artist>
                <Album>
                    <Title>.<guid>.m4a
    songs.db
sockets
    <channel_id>.<port>.sock
streams
    <channel_id>.aac
```

- **Timing.** Songs and shows are spliced by a pass that first runs 90 seconds after the start and then every 10 minutes. Archive chunks are 10 minutes long, and the first one is written about 11 minutes in.
- **Padding.** A song or show is cut with padding on both sides so that nothing is clipped: 20 seconds before and 60 seconds after on a live channel, and 5 seconds on each side on an XTRA channel.
- **No tags.** The files carry no metadata tags, because the cuts are not an exact fit for where a song or show starts and ends. Do not use them in another music player as they are. Help with a tighter fit is welcome.
- **Duplicates.** At most five copies of a song, matched by title and artist, are kept.
- **Layout.** A song with no album has no `<Album>` folder. With `--format aac` or `--format mp3` every file is an `.aac` or `.mp3`.
- **Retention.** An archive chunk is deleted after 24 hours, unless a show that is not spliced yet still needs it.
- **Buffer reset.** The files in `streams` grow for as long as their recorder runs. At `--stream-reset-time` (`SXM_STREAM_RESET_TIME`, `03:00` local time by default) every buffer longer than 12 hours is deleted and started fresh. That disconnects the channel briefly, and the archive chunk being written loses its tail.
- **Hands off.** Do not touch these files while `sxm player` runs, least of all the growing files in `streams`. `sockets` only appears when a player uses unix-socket playback, and its files are safe to delete between runs.

### `--output-folder` Migration

On first run with `--output-folder`, its whole tree is copied to `SXM_DATA_DIR/files` (the `files` subtree of the storage root) and a `.migrated` marker is left in the original folder. Every later run that still passes `--output-folder` and finds the marker warns that the flag is deprecated, that the old folder can be removed, and that it should be inspected and cleaned up once the migration has been verified.

### Storage Root

`--cache-dir` (or `SXM_CACHE_DIR`) moves the cache root, which holds the channel lineup cache, from the platform cache directory under `sxm-player` (e.g. `~/.cache/sxm-player`). The HTTP server caches the lineup under its own `http` scope (`channels/http.json`, 1-hour TTL) so `GET /api/channels/` and startup refreshes do not re-walk the paged catalog on every request; the CLI keeps its `cli` scope (24-hour TTL). Secrets and files live under the data root (`SXM_DATA_DIR`, platform data directory by default). The player and server export both to spawned workers so they all resolve the same roots.

### Archiving Options

The archiving pipeline splices both songs and shows by default. The options below turn each off, or narrow shows to a set of show titles; the archiver still records every channel's continuous stream regardless, and filtering only affects future splices, not files already written.

| Option                     | Environment variable         | Default | Sets                                                                                                    |
| -------------------------- | ---------------------------- | ------- | ------------------------------------------------------------------------------------------------------- |
| `--archive-songs`          | `SXM_ARCHIVE_SONGS`          | `true`  | Splice songs out of the archive; `--no-archive-songs` splices shows only                                |
| `--archive-shows`          | `SXM_ARCHIVE_SHOWS`          | `true`  | Splice shows out of the archive; `--no-archive-shows` splices songs only                                |
| `--archive-show-allowlist` | `SXM_ARCHIVE_SHOW_ALLOWLIST` | none    | Only splice shows whose title matches an entry (repeatable; env values are comma-separated)             |
| `--archive-show-denylist`  | `SXM_ARCHIVE_SHOW_DENYLIST`  | none    | Splice all shows except those whose title matches an entry (repeatable; env values are comma-separated) |

Matching is an exact, case-insensitive match on the show's title (not the episode name). The two lists are mutually exclusive. A show excluded by a list is skipped silently on every pass, and no database row is ever written for it, so its archive chunks stay alive only until the 24-hour retention window passes.

```bash
sxm player --no-archive-shows --output-folder /path/to/output
sxm player --archive-show-allowlist "Big Uns Countdown with Caity Babs" --output-folder /path/to/output
```

### Song Database

`processed/songs.db` has a row for every spliced song and show, read with the [metadata models](api.md#metadata-models). `archive` and `streams` always use `FileSystemStorageBackend`, ignoring `SXM_STORAGE_BACKEND`; `processed` uses whatever `SXM_STORAGE_BACKEND` selects. Its `file_path` is a `FileSystemStorageBackend` key — the path relative to `processed` — so the output folder can move. Opening the database migrates any pre-storage-backend absolute `file_path` values to keys automatically.

- Startup removes the rows whose keys no longer exist in the backend.
- `sxm db` manages the database before any player starts, without a player class or credentials: `sxm db search QUERY` looks a song or show up (its format follows the global `--output`, like every other command), `sxm db reset` deletes the database and recreates an empty schema, and `sxm db merge SOURCE` moves another `songs.db`'s rows and files into the current tree.

```bash
sxm db search "Song One" --output-folder /path/to/output
sxm db merge /path/to/other/songs.db --output-folder /path/to/output
sxm db reset --output-folder /path/to/output
```

## Config File

`sxm player -c` reads its options from a TOML file. A key is the long name of its option with `-` replaced by `_`: `--output-folder` is `output_folder`, and `--no-precache` is `no_precache = true`.

```toml
port = 8000
host = "0.0.0.0"
output_folder = "/path/to/output"
format = "mp3"
channel_id = ["octane", "nitro"]
```

```bash
sxm player -c /path/to/config.toml
```

`channel_id` is always a list. An option on the command line or in the environment wins over the file. A key that names no option is ignored, and `sxm player` reports it at startup: `Ignoring unrecognized config file keys: <key>`.

## A Second Instance

`sxm player` picks a free proxy port by default, so a second instance just works:

```bash
sxm player --channel-id nitro --filename nitro.m4a
```

Pass `--port <n>` to pin one; a port already in use is fatal, and `sxm player` exits right away instead of starting workers it cannot bind.

## Player Classes

A player class decides what `sxm player` does with the proxy. To use one, add its dotted path to the end of the command, or set `SXM_PLAYER_CLASS`. The default is the built-in `CLIPlayer`.

```bash
sxm player package.module.PlayerClass
```

Known pluggable player classes you can use to extend `sxm player`:

- [sxm-discord](https://github.com/AngellusMortis/sxm-discord): A Discord bot that lets you play SXM content

If you have developed your own player class, make a PR to add it here! Or make an issue to have it added.

## Writing a Player Class

A player class subclasses `BasePlayer` and contributes two things: extra command-line options, from `get_params()`, and the workers to run, from `get_worker_args()`. Everything it needs is exported by `sxm.player`.

```python
--8<-- "docs/_examples/my_player.py"
```

Save it as `my_player.py` and run it by its dotted path:

```bash
sxm player my_player.MyPlayer --my-option value
```

- The module has to be importable: install it, or put its folder on `PYTHONPATH`. A bare class name only resolves inside `sxm.player.players`, which is how `CLIPlayer` is found.
- `get_params()` returns `PlayerParam` objects (from `sxm.player.players.base`, re-exported by `sxm.player`). Their parsed values reach `get_worker_args()` as keyword arguments, under the parameter's name.
- `get_worker_args()` returns a list of `(worker class, name, kwargs)` specs, one per worker to run. Its keyword arguments are the settings of the run: `host`, `port`, `quality`, `output_folder`, the logging choices and the rest, the run's other settings among them.
- A worker subclasses one of the [worker base classes](architecture/index.md#worker-base-classes), which decide when its `loop()` runs and which events it receives.

[Base Player](architecture/base-player.md) has the full contract, [CLI Player](architecture/cli-player.md) is a complete player to read, and the [API Reference](api.md) lists every class.
