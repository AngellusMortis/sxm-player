# sxm-player

[![CI Status][ci-badge]][ci-url]

[ci-badge]: https://github.com/AngellusMortis/sxm-player/actions/workflows/ci.yml/badge.svg
[ci-url]: https://github.com/AngellusMortis/sxm-player/actions/workflows/ci.yml

> **Warning: Designed for PERSONAL USE ONLY**
>
> `sxm-player` is a 100% unofficial project and you use it at your own risk.
> It is designed to be used for personal use with a small number of users
> listening to it at once. Similar to playing music over speakers from the
> radio directly. Using `sxm-player` in any corporate setting, to
> attempt to pirate music, or to try to make a profit off your subscription
> may result in you getting in legal trouble.

A pluggable SXM music player written in Python, built on
[sxm-client](https://github.com/AngellusMortis/sxm-client)
([docs](https://angellusmortis.github.io/sxm-client/)).

- Free software: MIT license
- Available on [PyPI](https://pypi.org/project/sxm-player/)
- Documentation: <https://angellusmortis.github.io/sxm-player/>
- Supported platforms: Linux, macOS, and containers (e.g. Docker) — Windows is
  not supported

## Features

- Provides a CLI SXM client
- Can easily provide any SXM client via an anonymous HLS stream that can be
  played on any compatible remote client
- Provides CLI interface to play SXM channel to an audio file on disk
  (source-quality M4A by default, with an optional MP3 export)
- Can archive live streams from a channel and process any songs/shows from it
- Pluggable API to allow you to create your own SXM clients on top of it

## Docker

If you prefer to use `sxm-player` via a Docker container, check out
[sxm-docker](https://github.com/AngellusMortis/sxm-docker).

## Player Classes

Here are a list of known pluggable player classes you can use to extend
`sxm-player`:

- [sxm-discord](https://github.com/AngellusMortis/sxm-discord): A Discord bot
  that lets you play SXM content

If you have developed your own player class, make a PR to add it here! Or
make an issue for me to add it.

## Credits

This package was created with [Cookiecutter] and the
[audreyr/cookiecutter-pypackage] project template.

[Cookiecutter]: https://github.com/audreyr/cookiecutter
[audreyr/cookiecutter-pypackage]: https://github.com/audreyr/cookiecutter-pypackage
