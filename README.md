# sxm

[![CI Status][ci-badge]][ci-url]

[ci-badge]: https://github.com/AngellusMortis/sxm-player/actions/workflows/ci.yml/badge.svg
[ci-url]: https://github.com/AngellusMortis/sxm-player/actions/workflows/ci.yml

> **Warning: Designed for PERSONAL USE ONLY**
>
> `sxm` is a 100% unofficial project and you use it at your own risk. It is designed to be used for personal use with a small number of users listening to it at once. Similar to playing music over speakers from the radio directly. Using `sxm` in any corporate setting, to attempt to pirate music, or to try to make a profit off your subscription may result in you getting in legal trouble.

A Python library and CLI for the SiriusXM internet radio service, with a pluggable music player built on top.

- Free software: MIT license
- Available on [PyPI](https://pypi.org/project/sxm/)
- Documentation: <https://angellusmortis.github.io/sxm-player/>
- Supported platforms: Linux, macOS, and containers (e.g. Docker) — Windows is not supported

## Features

The base `sxm` package is a client for the SXM web-player API:

- Sync and async Python clients for the SXM API, with pydantic models for the channel lineup and live now-playing data
- An HTTP proxy server, started from Python with `run_http_server`, that serves any SXM channel as an anonymous HLS stream playable by VLC, ffmpeg, QuickTime, and friends
- A `sxm` CLI: list the channel lineup, check what is playing, and browse or download on-demand shows and episodes

Installing the `player` extra (`pip install 'sxm[player]'`) adds the supervised player application on top:

- `sxm server` runs the HLS proxy supervised: network blips and SXM errors tear the client down and reconnect automatically
- `sxm player` records channels to audio files on disk (source-quality M4A by default, with an optional MP3 export), archives live streams, and splices the songs/shows out of them, cataloged in a SQLite database
- Pluggable API to allow you to create your own SXM players on top of it

## Install

```bash
pip install 'sxm[player]'
```

`pip install sxm` leaves out `sxm server` and `sxm player`. Recording needs [ffmpeg](https://ffmpeg.org/download.html). [Installation](https://angellusmortis.github.io/sxm-player/installation/) has the details.

## Quick Start

Run the proxy:

```bash
export SXM_USERNAME=myuser
export SXM_PASSWORD=mypassword
sxm server
```

Then open `http://127.0.0.1:9999/api/channels/octane/live.m3u8` in VLC or any other HLS player. `octane` can be any channel's name, number or ID, and `sxm channels` lists them.

Or record a channel to a file. `sxm player` runs the proxy itself, so stop `sxm server` first:

```bash
sxm player --channel-id octane --filename octane.m4a
```

## Documentation

- [Usage](https://angellusmortis.github.io/sxm-player/usage/): the CLI, the proxy's stream URLs and the Python API
- [Channels](https://angellusmortis.github.io/sxm-player/channels/): the channel lineup
- [Player](https://angellusmortis.github.io/sxm-player/player/usage/): recording, archiving and writing a player class
- [Contributing](https://angellusmortis.github.io/sxm-player/contributing/): the development setup, the checks and the release steps

## Docker

If you prefer to use `sxm` via a Docker container, check out [sxm-docker](https://github.com/AngellusMortis/sxm-docker).

## Player Classes

Here are a list of known pluggable player classes you can use to extend `sxm player`:

- [sxm-discord](https://github.com/AngellusMortis/sxm-discord): A Discord bot that lets you play SXM content

If you have developed your own player class, make a PR to add it here! Or make an issue for me to add it.
