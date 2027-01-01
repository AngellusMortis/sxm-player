# Server Worker

`ServerWorker` (`sxm.player.workers.server`) is the process that actually talks to SXM. It is an `InterruptableWorker` named `sxm` that owns one `SXMClient` and one aiohttp application serving the [HTTP API handlers](../../http-server.md) — the same proxy `sxm server` runs, embedded in the player's supervision.

No other worker contacts SXM directly: everything they learn about the connection and the channel lineup arrives as [events](index.md#events) this worker publishes.

## Startup

Startup runs authentication and the full channel catalog pull (with XTRA channels included) before the process reports ready, so its `STARTUP_TIMEOUT` is 60 seconds rather than the 10-second default — and once ready, it announces the catalog as `UPDATE_CHANNELS`. A bind failure (the port already taken) is fatal: the worker logs it and dies before reporting ready, so the parent's startup wait notices the dead process and fails immediately instead of waiting out the timeout.

## Stream Tracking

Because the proxy serves many concurrent clients, the worker wraps every request in per-client bookkeeping before handing it to the handler:

- Channel keys are normalized (guid, name or channel number all fold to the catalog id), so one physical stream logs one consistent channel name.
- Playlist requests record which channel a client tuned; segment requests are attributed from the segment path, the playlist body that carried the segment, or the tuned channel — in that order. The URL's channel id also disambiguates XTRA segments, whose paths are shared across channels.
- Each `(client, channel)` pair gets a disconnect timer, extended by every fetch and renewed by playlist polls. A segment fetch keeps the stream attached for 1.1 segment lengths, and a playlist poll for 1.5 times the target duration of the playlist it returned, which covers a client waiting out a long segment before its next poll. The timer only fires once a client stops fetching entirely, producing the `started streaming` / `stopped streaming` log pairs.
- While serving segments, the segment's wall-clock air time implies where the recorded stream file's position 0 sits in radio time. The worker ships that as `UPDATE_STREAM_ANCHOR` when it drifts more than a second from the last broadcast anchor — that is how the [processor](processor-worker.md) learns to splice against the continuous stream file. The anchor is attributed from the segment path, the requesting URL channel, or the playlist body that carried the segment — in that order.

## Events Published

| Event                  | Trigger                                                                                                    |
| ---------------------- | ---------------------------------------------------------------------------------------------------------- |
| `UPDATE_CHANNELS`      | Startup catalog pull, right after the login attempt                                                        |
| `UPDATE_METADATA`      | The client's `update_handler` firing on every playlist update (~every 10 seconds while a channel is tuned) |
| `UPDATE_OFFSET`        | The metronome loop measuring the radio-vs-wall-clock offset, every 15 minutes                              |
| `UPDATE_STREAM_ANCHOR` | A served segment implying a stream anchor more than 1s from the last one                                   |

## Failure and Recovery

The worker exits when its process is terminated (a reset after upstream SXM trouble) or crashes, and both end the same way. A rejected refresh token is neither: `authenticate()` returns `False` instead of raising and the worker does not check it, so it keeps serving on an anonymous session that can browse the lineup but cannot play anything. The main loop notices a dead worker and handles it specially: it does not respawn the worker itself but marks the connection down and retries on the exponential backoff ladder, announcing every reconnect through `SXM_STATUS`. A [`RESET_SXM`](status-worker.md) from the status worker tears it down preemptively when the proxy answers slowly or not at all.

```mermaid
flowchart TD
    subgraph upstream["SXM edge gateway"]
        U1["Login + session tokens"]
        U2["Channel catalog + live data"]
        U3["HLS playlists + keys + segments"]
    end

    subgraph sw["ServerWorker (name: sxm)"]
        C["SXMClient<br />auth, tune, segment fetch"]
        AP["aiohttp app<br />HTTP API handler routes"]
        TK["Stream tracking<br />client/channel keys, disconnect timers"]
        AN["Anchor tracking<br />segment air time vs radio time"]
        MO["Metronome<br />radio vs wall clock offset"]
    end

    subgraph clients["Local clients (VLC, ffmpeg, recorders…)"]
        H["HLS + raw audio + metadata requests"]
    end

    EQ[/"event queue"/]

    C -->|"tune, fetch"| U1
    C -->|"catalog, live data"| U2
    AP -->|"playlist, key, segment requests"| U3
    H -->|"HTTP requests"| TK --> AP
    AP -.->|"served segments"| AN
    MO --> EQ
    AN -->|"UPDATE_STREAM_ANCHOR on drift"| EQ
    C -->|"UPDATE_METADATA on playlist updates"| EQ
    C -->|"UPDATE_CHANNELS at startup"| EQ

    EQ ==>|"to PlayerState and<br />HLS / archiver / processor workers"| OUT["see [HLS Worker](hls-worker.md),<br />[Archiver Worker](archiver-worker.md),<br />[Processor Worker](processor-worker.md)"]
```

Death of this worker takes every dependent down with it: recorders watch `sxm_running` and stop their recorders, and the whole player waits on the backoff ladder to rebuild.

## Related

- [HTTP Server](../../http-server.md) — the routes this worker serves
- [Status Worker](status-worker.md) — the watchdog that restarts it
- [Architecture overview](index.md)
