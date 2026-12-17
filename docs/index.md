# sxm-player

A pluggable SXM music player written in Python, built on the
[sxm-client](https://angellusmortis.github.io/sxm-client/) library (code on
[GitHub](https://github.com/AngellusMortis/sxm-client)).

!!! warning "Designed for personal use only"

    `sxm-player` is a 100% unofficial project and you use it at your own risk. It is
    designed to be used for personal use with a small number of users listening
    to it at once — similar to playing music over speakers from the radio
    directly. Using `sxm-player` in any corporate setting, to attempt to pirate
    music, or to try to make a profit off your subscription may result in you
    getting in legal trouble.

## Features

- Runs an anonymous HLS proxy for any SXM channel, so any HLS-capable player
  (VLC, ffmpeg, QuickTime, …) can listen in
- Plays a channel to an audio file on disk from the CLI, keeping the
  source AAC audio (stored as M4A)
- Archives live streams and splices recorded songs/shows out of them,
  cataloged in a SQLite database
- Pluggable API to build your own players on top of it

## How it works

`sxm-player` wraps the [sxm](https://angellusmortis.github.io/sxm-client/) client with a
supervised, multiprocessing worker architecture: a server worker owns the SXM
session and the HLS proxy, while archiver, processor, and player workers react
to the events it publishes. That makes the proxy far more resilient to network
interruptions and SXM playback errors than the bare client — if the stream
hiccups, `sxm-player` tears the client down, cools off, and reconnects
automatically.

Beyond the proxy, player classes plug into the CLI as an argument
(`sxm-player MyPlayer`) to add their own command-line options and worker.
Out of the box `sxm-player` ships `CLIPlayer`, which records one or more
channels to audio files; [sxm-discord](https://github.com/AngellusMortis/sxm-discord) is a
larger example of a player class.

Continue to [Installation](installation.md) or [Usage](usage.md).
