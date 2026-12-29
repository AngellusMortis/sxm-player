# Player Architecture

`sxm player` is a supervisor over a set of cooperating worker _processes_: one owns the SXM connection and the proxy, and the rest react to the events it publishes. This section documents that machinery — the supervision model shared by every player, then each worker and player class:

- [Server Worker](server-worker.md) — owns the SXM session and the HTTP proxy
- [Status Worker](status-worker.md) — watchdog polling the proxy for liveness
- [HLS Worker](hls-worker.md) — records a channel into a rolling buffer
- [Archiver Worker](archiver-worker.md) — splices the buffer into archive chunks
- [Processor Worker](processor-worker.md) — splices songs/shows out of the archive
- [CLI Player Worker](cli-player-worker.md) — records a channel to an audio file
- [Base Player](base-player.md) — the plugin contract every player follows
- [CLI Player](cli-player.md) — the built-in player putting it all together

## Supervision Model

The `Runner` (`sxm.player.runner`) spawns each worker as its own process, tracks it by name, and reaps the dead ones. The main process never talks to SXM itself: it only shuttles `EventMessage`s between workers and reacts to them through the handlers in `sxm.player.handlers`.

Each worker process signals readiness to the parent before the parent considers it started (`STARTUP_TIMEOUT` only bounds a hung startup), keeps a private `PlayerState` shaped by the events it receives, and can flag its own local shutdown when it can no longer do its job — or when it alone is sent SIGINT/SIGTERM (the shared shutdown flag is the runner's only to set); the parent then decides what to rebuild. Workers whose setup runs long (the server worker's authentication and catalog pull) override the timeout.

Dead workers are recovered by policy (`check_workers` in `sxm.player.cli`):

- **Server worker** — its respawn belongs to the connect-and-cooldown machinery.
- **Shared HLS recorder** (`hls`) — its teardown is synthesized so its archiver/processor come down, and the next player trigger rebuilds the pipeline.
- **Per-channel HLS recorder** (`hls_<channel_id>`) — its channel's archiver and processor are torn down and the recorder restarts from its spawn spec, which brings them back once its stream starts. While SXM is down it stays down: the reconnect starts every per-channel recorder again.
- **Player worker** — left pruned so `check_player` shuts the run down cleanly.
- **Anything else** — restarts from its spawn spec.

The SXM connection itself retries on an exponential backoff ladder that tops out at 10 minutes.

```mermaid
flowchart TD
    subgraph main["Main process"]
        RL["Runner<br />spawns, tracks, reaps workers"]
        EL["event_loop<br />drains the event queue"]
        HA["handlers<br />dispatch events to PlayerState + actions"]
        ST["PlayerState<br />channels, live data, anchors"]
        CW["check_workers<br />dead-worker recovery policy"]
    end

    Q[/"EventMessage queues<br />multiprocessing, per worker"/]
    D[/"shared dicts<br />stream data, channels, live data"/]

    RL <-->|"startup / death notices"| EL
    EL --> HA
    HA --> ST
    EL --> CW
    CW -->|"respawn / synthesize teardown"| RL
    RL <--> D
    HA -->|"broadcast: status, channels,<br />metadata, anchors"| Q
    Q -->|"deliver to subscriber workers"| HA
```

## Events

Every cross-process signal is an `EventMessage` pushed onto one of a worker's queues (`sxm.player.event_queue`). Two subscription traits decide who receives what: an **SXM status subscriber** cares about connection health, an **HLS status subscriber** cares about the recorded stream.

| Event                                      | Emitted by                     | Meaning                                                    |
| ------------------------------------------ | ------------------------------ | ---------------------------------------------------------- |
| `SXM_STATUS`                               | Main loop                      | Whether the SXM connection is up                           |
| `UPDATE_CHANNELS`                          | Server, status worker          | Fresh channel catalog                                      |
| `UPDATE_METADATA`                          | Server (playlist updates)      | Fresh live-channel data for the tuned channel              |
| `UPDATE_OFFSET`                            | Metronome in the server worker | Offset between radio and wall clock                        |
| `UPDATE_STREAM_ANCHOR`                     | Server worker                  | Radio-time position of a stream file's zero mark, on drift |
| `HLS_STREAM_STARTED`                       | HLS worker                     | A recorder started and its stream is playable              |
| `TRIGGER_HLS_STREAM`                       | Player worker                  | Requests a shared HLS stream for a channel                 |
| `KILL_HLS_STREAM`                          | HLS worker, archiver, handlers | Tears a stream pipeline down                               |
| `HLS_STDERROR_LINES`                       | HLS worker                     | Recorder error lines, watched for upstream failures        |
| `RESET_SXM`                                | Status worker                  | The proxy is unhealthy — restart the server worker         |
| `DEBUG_START_PLAYER` / `DEBUG_STOP_PLAYER` | Debug tooling                  | Only handled with `--verbose`                              |

## Worker Base Classes

`sxm.player.workers.base` layers the loop styles every worker picks from:

| Class                                         | Behavior                                                                                                                                |
| --------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| `BaseWorker`                                  | Process plumbing: name, queues, startup event, logging                                                                                  |
| `InterruptableWorker`                         | Installs SIGINT/SIGTERM handlers so signals shut the worker down cleanly                                                                |
| `LoopedWorker`                                | Sleeps a fixed delay, then calls `loop()`                                                                                               |
| `EventedWorker`                               | `LoopedWorker` plus event delivery: drains subscribed queues between loops, with monotonic deadlines controlling the next `loop()` pass |
| `SXMStatusSubscriber` / `HLSStatusSubscriber` | Mixins that own the corresponding event queue                                                                                           |
| `SXMLoopedWorker`                             | `EventedWorker` receiving SXM status                                                                                                    |
| `HLSLoopedWorker`                             | `EventedWorker` receiving HLS status (and with it, stream data and channels)                                                            |
| `ComboLoopedWorker`                           | `EventedWorker` receiving both                                                                                                          |

An `EventedWorker` always runs `cleanup()` on exit — including after a SIGINT/SIGTERM interrupt mid-loop — and then flushes its event queue with a bounded wait, abandoning unsent events rather than letting a wedged feeder thread hang the process (and the runner's shutdown).

Two more pieces cut across workers: the `AvRecorder` (`sxm.player.av`) demuxes HLS/MPEG-TS inputs and muxes packets to file and playback outputs, and the shared `PlayerState` holds everything the workers need to agree on — channel catalog, live data, the metronome offset, stream anchors and the song database.

Scoped workers repeat one pattern everywhere: a per-channel worker is named `<base>_<channel_id>` (say `hls_octane`), owns exactly that channel's files, and the parent's handlers spawn and tear down the whole per-channel pipeline together — while the un-scoped legacy workers (`hls`, `archiver`, `processor`) follow whatever channel the shared state names.
