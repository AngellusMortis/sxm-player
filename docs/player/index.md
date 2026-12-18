# Player

The `sxm` player is a pluggable SXM music player built on the
[sxm](../index.md) client library, installed as the `player` extra:

```bash
pip install 'sxm[player]'
```

!!! warning "Designed for personal use only"

    `sxm` is a 100% unofficial project and you use it at your own risk. See
    the [home page](../index.md) for details.

## Features

- Runs an anonymous HLS proxy for any SXM channel, so any HLS-capable player
  (VLC, ffmpeg, QuickTime, …) can listen in
- Plays a channel to an audio file on disk from the CLI, keeping the
  source AAC audio (stored as M4A)
- Archives live streams and splices recorded songs/shows out of them,
  cataloged in a SQLite database
- Pluggable API to build your own players on top of it

## How it works

`sxm player` and `sxm server` wrap the [sxm](../index.md) client with a
supervised, multiprocessing worker architecture: a server worker owns the SXM
session and the HLS proxy, while archiver, processor, and player workers react
to the events it publishes. That makes the proxy far more resilient to network
interruptions and SXM playback errors than the bare client — if the stream
hiccups, `sxm player` tears the client down, cools off, and reconnects
automatically. Each worker, player, and the proxy itself is documented in
detail, with flow diagrams, under
[Architecture](architecture/index.md); the proxy routes are also covered on
their own [HTTP Server](../http-server.md) page.

Beyond the proxy, player classes plug into the CLI as an argument
(`sxm player MyPlayer`) to add their own command-line options and worker.
Out of the box `sxm player` runs `CLIPlayer`, which records one or more
channels to audio files; [sxm-discord](https://github.com/AngellusMortis/sxm-discord) is a
larger example of a player class.

Continue to [Installation](installation.md) or [Usage](usage.md).
