# CLI Player Worker

`CLIPlayerWorker` (`sxm.player.workers.cli`) records a channel to an
audio file on disk. It is the worker behind the built-in
[`CLIPlayer`](cli-player.md) — `sxm player`'s default — and runs in two
modes:

- **Direct mode** — reads the proxy's HLS playlist
  (`/api/channels/{id}/live.m3u8`) itself and records from it. This is
  how `CLIPlayer` spawns it: each requested channel gets its own
  worker, named `cli_player` for a single channel or
  `cli_player_<channel_id>` for several.
- **Shared-HLS mode** — no HLS URL given, so the worker attaches to
  the shared [`HLSWorker`](hls-worker.md)'s MPEG-TS playback stream
  instead, waiting for its `HLS_STREAM_STARTED` announcement, and
  asks for the stream (`TRIGGER_HLS_STREAM`) when none is running. The
  debug player uses this mode; a real recording is better served by
  direct mode, which does not depend on the single shared recorder.

## Recording

One ffmpeg process runs per worker. The output filename decides the
codec treatment: an `.m4a` recording copies the source AAC untouched,
while a `.mp3` filename transcodes — so `CLIPlayer` derives
`player.<channel>.m4a` names by default and warns loudly when an
explicit `--filename` fights the requested codec. Depending on the
input URL the ffmpeg command reads HLS (`-f hls`) or the MPEG-TS
playback stream (`-f mpegts`). ffmpeg runs in its own session and
process group; stopping it signals the group with SIGTERM, waits 3
seconds for a clean shutdown, then escalates to SIGKILL.

## Loop and events

The loop reconciles three states: whether SXM is up (`SXM_STATUS`),
whether a playback URL exists, and whether ffmpeg is running. When
everything lines up and no process exists it starts one; when the
stream dies it stops it. Events update the worker's local view —
fresh channels and live data arrive through the queues, and
`KILL_HLS_STREAM` tears down a shared-mode recording (a direct-mode
recorder is deliberately unaffected, since it reads its own playlist).

```mermaid
flowchart TD
    subgraph cw["CLIPlayerWorker (cli_player / cli_player_octane)"]
        LP{"ffmpeg running?"}
        NP{"SXM up and<br />playback URL known?"}
        START["start ffmpeg<br />HLS or MPEG-TS input, filename-driven codec"]
        READ["read stderr<br />(must run to avoid deadlock)"]
        STOP["stop ffmpeg<br />clear the shared stream data"]
        TRIG["publish TRIGGER_HLS_STREAM<br />(10s cooldown, shared mode only)"]
    end

    URL["direct: proxy live.m3u8 URL<br />shared: HLSWorker playback URL"]
    PROXY["[Server Worker](server-worker.md) proxy"]
    HLS["[HLS Worker](hls-worker.md)"]
    FILE[("output file<br />player.m4a keeps source AAC<br />player.mp3 transcodes")]

    SS[/"SXM_STATUS"/]
    HSS[/"HLS_STREAM_STARTED<br />KILL_HLS_STREAM<br />UPDATE_CHANNELS, UPDATE_METADATA"/]

    SS --> NP
    HSS --> NP
    LP -->|"no"| NP
    LP -->|"yes, healthy"| READ
    NP -->|"ready"| START
    NP -->|"shared mode, no stream"| TRIG
    TRIG -.->|"spawn request"| HLS
    START --> URL
    URL -->|"HLS"| PROXY
    URL -->|"MPEG-TS"| HLS
    START --> FILE
    STOP --> FILE
    LP -->|"dead"| STOP
```

## Related

- [CLI Player](cli-player.md) — the player class spawning this worker
- [HLS Worker](hls-worker.md) — the shared stream it falls back to
- [Architecture overview](index.md)
