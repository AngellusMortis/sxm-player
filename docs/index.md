# sxm

A Python library designed to help write applications for the SiriusXM internet
radio service, with a pluggable player built on top.

!!! warning "Designed for personal use only"

    `sxm` is a 100% unofficial project and you use it at your own risk. It is
    designed to be used for personal use with a small number of users listening
    to it at once — similar to playing music over speakers from the radio
    directly. Using `sxm` in any corporate setting, to attempt to pirate music,
    or to try to make a profit off your subscription may result in you getting
    in legal trouble.

## Features

- A simple HTTP proxy server that can serve HLS streams for SXM channels
- Sync and async Python clients for the SXM API
- Pydantic models for interfacing with SXM channel data
- An optional supervised player application — archiving, processing, and
  pluggable players — installed as the `player` extra

## How it works

`sxm` authenticates against the SiriusXM web player API, then relays the
HLS stream infrastructure behind it: it fetches channel playlists and their
AAC segments with your session credentials and re-serves them without
authentication, decrypting nothing itself (each stream's AES-128 key is
fetched from SXM and served as-is). A `sxm` process holds exactly one
authenticated session — one account — with several channels playable at
once, which is what makes it suitable for personal use, not serving a crowd.

Two clients sit at the center: `SXMClientAsync` implements the API calls as
coroutines, and `SXMClient` wraps them with synchronous versions of the same
methods for plain-script use. Raw API payloads are parsed into
[pydantic](https://docs.pydantic.dev/) models — `XMChannel` for the lineup,
`XMLiveChannel` for live now-playing data — so the data arrives typed and
validated. The bundled `sxm` CLI wraps the proxy server for zero-config use.

For a more hands-off setup — a supervised proxy that reconnects on its own,
stream archiving, and pluggable players — install the `player` extra
(`pip install 'sxm[player]'`) and see the [Player](player/index.md) section.

Huge props to [andrew0](https://github.com/andrew0) for reverse engineering the
original SXM APIs used.

Continue to [Installation](installation.md) or [Usage](usage.md).
