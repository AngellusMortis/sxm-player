# sxm

[![CI Status][ci-badge]][ci-url]

[ci-badge]: https://github.com/AngellusMortis/sxm-player/actions/workflows/ci.yml/badge.svg
[ci-url]: https://github.com/AngellusMortis/sxm-player/actions/workflows/ci.yml

> **Warning: Designed for PERSONAL USE ONLY**
>
> `sxm` is a 100% unofficial project and you use it at your own risk. It is
> designed to be used for personal use with a small number of users listening
> to it at once. Similar to playing music over speakers from the radio
> directly. Using `sxm` in any corporate setting, to attempt to pirate music,
> or to try to make a profit off your subscription may result in you getting
> in legal trouble.

A Python library and CLI for the SiriusXM internet radio service, with a
pluggable music player built on top.

- Free software: MIT license
- Available on [PyPI](https://pypi.org/project/sxm/)
- Documentation: <https://angellusmortis.github.io/sxm-player/>
- Supported platforms: Linux, macOS, and containers (e.g. Docker) — Windows is
  not supported

## Features

The base `sxm` package is a client for the SXM web-player API:

- Sync and async Python clients for the SXM API, with pydantic models for the
  channel lineup and live now-playing data
- An HTTP proxy server that serves any SXM channel as an anonymous HLS
  stream playable by VLC, ffmpeg, QuickTime, and friends
- A `sxm` CLI: list the channel lineup, check what is playing, or run the
  proxy server

Installing the `player` extra (`pip install 'sxm[player]'`) adds the
supervised player application on top:

- `sxm server` runs the HLS proxy supervised: network blips and SXM errors
  tear the client down and reconnect automatically
- `sxm player` records channels to audio files on disk (source-quality M4A by
  default, with an optional MP3 export), archives live streams, and splices
  the songs/shows out of them, cataloged in a SQLite database
- Pluggable API to allow you to create your own SXM players on top of it

## Docker

If you prefer to use `sxm` via a Docker container, check out
[sxm-docker](https://github.com/AngellusMortis/sxm-docker).

## Player Classes

Here are a list of known pluggable player classes you can use to extend
`sxm player`:

- [sxm-discord](https://github.com/AngellusMortis/sxm-discord): A Discord bot
  that lets you play SXM content

If you have developed your own player class, make a PR to add it here! Or
make an issue for me to add it.

## Credits

This package was created with [Cookiecutter] and the
[audreyr/cookiecutter-pypackage] project template.

[Cookiecutter]: https://github.com/audreyr/cookiecutter
[audreyr/cookiecutter-pypackage]: https://github.com/audreyr/cookiecutter-pypackage
