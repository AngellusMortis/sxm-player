# sxm-client

[![CI Status][ci-badge]][ci-url]

[ci-badge]: https://github.com/AngellusMortis/sxm-client/actions/workflows/ci.yml/badge.svg
[ci-url]: https://github.com/AngellusMortis/sxm-client/actions/workflows/ci.yml

> [!WARNING]
> `sxm` is designed for **personal use only**. It is a 100% unofficial project
> and you use it at your own risk. It is meant to be used with a small number
> of users listening to it at once — similar to playing music over speakers from
> the radio directly. Using `sxm-client` in any corporate setting, to attempt to
> pirate music, or to try to make a profit off your subscription may result in
> you getting in legal trouble.

A Python library designed to help write applications for the popular XM Radio
service.

- Free software: MIT license
- Available on [PyPI](https://pypi.org/project/sxm/)
- Documentation: <https://angellusmortis.github.io/sxm-client/>
- Supported platforms: Linux, macOS, and containers (e.g. Docker) — Windows is
  not supported

## Features

- A simple HTTP Proxy server that can serve HLS streams for sxm-client channels
- A continuous decrypted AAC stream per channel, for players without HLS support
- A now-playing lookup for the song currently airing, via CLI or JSON endpoint
- Python sxm Client
- Python classes for interfacing with sxm channel data

`sxm-client` is designed to be a bare bones library to setup an anonymous HLS
stream. For a more in-depth application — a supervised proxy, archiving,
pluggable players — check out [sxm-player](https://github.com/AngellusMortis/sxm-player)
and its [documentation](https://angellusmortis.github.io/sxm-player/).

## Credits

Huge props to [andrew0](https://github.com/andrew0) for reverse engineering the
original SXM APIs used.

This package was created with [Cookiecutter] and the
[audreyr/cookiecutter-pypackage] project template.

[Cookiecutter]: https://github.com/audreyr/cookiecutter
[audreyr/cookiecutter-pypackage]: https://github.com/audreyr/cookiecutter-pypackage
