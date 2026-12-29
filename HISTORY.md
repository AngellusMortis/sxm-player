# History

## 0.3.0 (2026-12-29)

- Merges `sxm-client` into the project
- Updates Python support to 3.12 to 3.15 (drops 3.7 to 3.9)
- Replaces internal use of `ffmpeg` with `pyav`
- Adds full support for XTRA and streaming only channels
- Adds a `show` and `episode` API and CLI interface to query aired shows
- Adds `now-playing` API and CLI
- Adds a `db` CLI for managing the `songs.db`
- Fixes streaming so `.aac`, `.m4a` and `.mp3` are all consistent and correct
- Replaces typer CLI with cyclopts
- Adds JSON logs
- Switches old Everest API with the newer edge-gateway API
- Fixes numerous issues with the `CLIPlayer` and workers

## 0.2.8 (2021-07-24)

- Precache m3u8 playlists

## 0.2.7 (2021-07-23)

- Adds caching of HLS chunks to HLS proxy to make it more resilient to network issues
- HLS chunk caching can be disabled with `-n` or `--no-precache`
- Speeds up `XMLiveChannel.get_latest_cut`

## 0.2.6 (2021-07-17)

- Fixes secondary HLS URL generation

## 0.2.5 (2021-07-16)

- Pulls `tune_time` from `wallClockRenderTime`
- Adds `primary_hls` and `seconary_hls`
- Adds quality selection
- Overhauls time/datetime management
- Adds automatic failover to secondary HLS

## 0.2.4 (2021-07-15)

- Fixes pydantic issue in `XMLiveChannel`
- Adjusts selected HLS stream to (hopefully) fix `radio_time`
- Switches HTTP server to using `aiohttp`
- Adds `SXMClientAsync`

## 0.2.3 (2021-07-15)

- Splits typer params out into seperate variables

## 0.2.2 (2021-07-15)

- Adds type stubs

## 0.2.0 (2021-07-15)

- Fixes authentication (thanks @Lustyn)
- Replaces setuptools with filt
- Replaces click with typer
- Replaces requests with httpx
- Updates linting
- Replaces TravisCI with Github Actions
- Adds Pydantic for SXM models

## 0.1.0 (2018-12-25)

- First release on PyPI.

## sxm-player (pre-merge)

The player shipped as a separate `sxm-player` distribution before it merged
into this package. Its release history:

### 0.2.5 (2021-07-30)

- Fixes log_file option
- Updates requirements

### 0.2.4 (2021-07-23)

- Adds args from latest `sxm`
- Improves performance on `PlayerState.get_channel`

### 0.2.3 (2021-07-17)

- Adds env var for `CLIPlayer` `channel-id`: `SXM_CLI_CHANNEL_ID`
- Adds env var for `CLIPlayer` `filename`: `SXM_CLI_FILENAME`

### 0.2.2 (2021-07-17)

- Adds env var for `player_class`: `SXM_PLAYER_CLASS`

### 0.2.1 (2021-07-17)

- Adds missing py.typed to add stubs
- Renames `queue.Event` enum to `queue.EventTypes`

### 0.2.0 (2021-07-15)

- Replaces setuptools with flit
- Updates linting
- Replaces TravisCI with Github Actions
- Replaces requests with httpx
- Replaces click with typer
- Adds Pydantic `PlayerState`, `Song` and `Episode` models
- Updates for `sxm==0.2.5` client

### 0.1.0 (2018-12-25)

- First release on PyPI.
