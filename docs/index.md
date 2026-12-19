# sxm

A Python library and CLI for the SiriusXM internet radio service, with a pluggable music player built on top.

!!! warning "Designed for personal use only"

    `sxm` is a 100% unofficial project and you use it at your own risk. It is designed to be used for personal use with a small number of users listening to it at once — similar to playing music over speakers from the radio directly. Using `sxm` in any corporate setting, to attempt to pirate music, or to try to make a profit off your subscription may result in you getting in legal trouble.

## Features

- An HTTP proxy that serves any SXM channel or on-demand episode as a stream a player can open: HLS, AAC, M4A or MP3
- A `sxm` CLI that lists the channel lineup, reports what is playing, and browses and downloads on-demand shows and episodes
- Sync and async Python clients for the SXM API, with pydantic models for its data
- An optional supervised player application, installed as the `player` extra: `sxm server` keeps the proxy connected, and `sxm player` records channels to audio files, archives them, and splices out the songs and shows
- A plugin API for building your own players on top of it

## Where to Go

- **Listen to a channel.** [Install](installation.md) `sxm`, [run the proxy](usage.md#http-proxy-server) and open a [stream URL](usage.md#streams) in a player. [Channels](channels.md) lists what there is to play.
- **Record or archive a channel.** [Player Usage](player/usage.md) covers recording to a file and archiving into songs and shows.
- **Use it from Python.** Start with the [Python API](usage.md#python-api), then the [API Reference](api.md).
- **Write a player.** [Writing a Player Class](player/usage.md#writing-a-player-class) has a working example, and [Architecture](player/architecture/index.md) covers the workers underneath.
- **Contribute.** [Contributing](contributing.md) covers the setup, the checks and the release steps.

Huge props to [andrew0](https://github.com/andrew0) for reverse engineering the original SXM APIs used.
