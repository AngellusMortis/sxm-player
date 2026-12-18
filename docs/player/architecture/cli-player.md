# CLI Player

`CLIPlayer` (`sxm.player.players.cli`) is the built-in player
`sxm player` runs by default: it records one or more channels to
audio files, and — when an output folder is given — feeds those
channels into the full archiving pipeline instead. It is the best
worked example of the [player contract](base-player.md): two
command-line options in, a set of worker specs out.

## Options

- `--channel-id` — one or more SXM channel ids to record (repeatable)
- `--filename` — output file, single channel only

## Three modes

`get_worker_args` branches on the player-wide options:

**Recording mode** (no output folder) — every channel gets its own
[`CLIPlayerWorker`](cli-player-worker.md) in direct mode, each reading
the proxy's `live.m3u8` itself. A single channel records to
`--filename` (or `player.m4a`; `player.aac` / `player.mp3` with `--format aac` / `--format mp3`);
several channels fan out to `player.<channel>.m4a` files. This is
plain recording — nothing is archived or spliced.

**Archive mode** (output folder, no filename) — no recording worker is
spawned at all: the channels are registered as the run's archive
channels, and once the SXM catalog resolves, the main loop spawns the
per-channel pipeline for each — a scoped
[`HLSWorker`](hls-worker.md), then an [`ArchiveWorker`](archiver-worker.md) and a [`ProcessorWorker`](processor-worker.md)
behind it — producing the documented
[output layout](../usage.md), not `player.*` files.

**Hybrid mode** (output folder and filename) — archive mode, plus one
direct recorder for the single channel writing `--filename`.

A `--filename` alongside more than one channel is a usage error, and
a `--filename` fighting the requested format (`.mp3` without `--format mp3`,
`.m4a` with `--format mp3`) prints a loud warning instead of
silently diverging from it.

## Full flow

```mermaid
flowchart TD
    CLI["sxm player<br />--channel-id … [--filename f]"]
    OPT{"output folder<br />given?"}

    subgraph rec["Recording mode"]
        R["one CLIPlayerWorker per channel<br />direct, own live.m3u8"]
        RF[("player.channel.m4a files")]
    end

    subgraph arc["Archive mode"]
        AC["register archive channels"]
        HS["hls_<channel> recorders<br />spawned once the catalog resolves"]
        AB["archiver_<channel>"]
        PS["processor_<channel>"]
        OF[("output folder:<br />archive/ + processed/ + streams/")]
    end

    subgraph shared["Shared machinery"]
        SX["ServerWorker (sxm)<br />[HTTP server](../../http-server.md)"]
        ST["StatusWorker (status_check)"]
        Q[/"events + PlayerState"/]
    end

    CLI --> OPT
    OPT -->|"no"| R --> RF
    OPT -->|"yes"| AC --> HS
    OPT -->|"yes + --filename"| AC
    OPT -->|"yes + --filename"| R
    HS --> AB --> PS --> OF
    SX --> Q
    ST --> Q
    Q --> HS
    Q -.->|"now-playing drives splicing"| PS
```

With several channels, each channel's pipeline is fully independent —
its own recorder, buffer, chunks, processor and database rows — so
one flapping channel never disturbs the others'.

## Related

- [CLI Player Worker](cli-player-worker.md) — the recording worker
- [HLS](hls-worker.md), [Archiver](archiver-worker.md),
  [Processor](processor-worker.md) workers — the archive pipeline
- [Usage](../usage.md) — command invocations and output layout
- [Base Player](base-player.md) — the contract this implements
