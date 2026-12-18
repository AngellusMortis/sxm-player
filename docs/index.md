# sxm-client

A Python library designed to help write applications for the SiriusXM internet
radio service.

!!! warning "Designed for personal use only"

    `sxm` is a 100% unofficial project and you use it at your own risk. It is
    designed to be used for personal use with a small number of users listening
    to it at once — similar to playing music over speakers from the radio
    directly. Using `sxm-client` in any corporate setting, to attempt to pirate
    music, or to try to make a profit off your subscription may result in you
    getting in legal trouble.

## Features

- A simple HTTP proxy server that can serve HLS streams for SXM channels
- Sync and async Python clients for the SXM API
- Pydantic models for interfacing with SXM channel data

## How it works

`sxm` authenticates against the SiriusXM web player API, then relays the
HLS stream infrastructure behind it: it fetches channel playlists and their
AAC segments with your session credentials and re-serves them without
authentication, decrypting nothing itself (each stream's AES-128 key is
fetched from SXM and served as-is). A `sxm` process holds exactly one
authenticated session — one account, one active channel at a time — which is
what makes it suitable for personal single-listener use, not serving a crowd.

Two clients sit at the center: `SXMClientAsync` implements the API calls as
coroutines, and `SXMClient` wraps them with synchronous versions of the same
methods for plain-script use. Raw API payloads are parsed into
[pydantic](https://docs.pydantic.dev/) models — `XMChannel` for the lineup,
`XMLiveChannel` for live now-playing data — so the data arrives typed and
validated. The bundled `sxm` CLI wraps the proxy server for zero-config use.

`sxm-client` is designed to be a bare-bones library to set up an anonymous HLS
stream. For a more in-depth application — a supervised proxy, archiving,
pluggable players — check out [sxm-player](https://github.com/AngellusMortis/sxm-player)
and its [documentation](https://angellusmortis.github.io/sxm-player/).

Huge props to [andrew0](https://github.com/andrew0) for reverse engineering the
original SXM APIs used.

Continue to [Installation](installation.md) or [Usage](usage.md).
