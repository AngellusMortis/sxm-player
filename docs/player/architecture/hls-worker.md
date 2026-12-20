# HLS Worker

`HLSWorker` (`sxm.player.workers.hls`) records one channel into a rolling buffer. It is the bridge between the [proxy](../../http-server.md) and the rest of the player's pipeline: it runs one ffmpeg process that consumes the channel's HLS playlist from the proxy and writes the audio twice — once as a playable MPEG-TS stream for listeners, and once as the continuous stream file the [archiver](archiver-worker.md) and [processor](processor-worker.md) work from.

The shared worker is named `hls`; one per archived channel, the recorders are scoped and named `hls_<channel_id>` (say `hls_octane`).

## The ffmpeg Process

The command copies the source AAC untouched (`-c:a copy`) from the proxy's `live.m3u8` into an MPEG-TS output with up to two sinks:

- **Playback sink** — `udp://ip:port` (defaulting to the proxy port + 1, or a free port when `--port 0` auto-selection is on) or a unix socket file (`-listen 1`), keyed by channel and proxy port so concurrent instances never collide. Without an output folder the sockets share one temp dir.
- **Buffer sink** — `streams/<channel>.aac` (or `.mp3` with `--format mp3`) via `file://…`, appended to by the same ffmpeg run. The buffer must stay a raw ADTS/MP3 stream: an mp4-family container only becomes readable at a clean shutdown. An existing buffer is deleted at startup, so position 0 always matches this run.

## Lifecycle

The stream starts lazily: a recorder spawned before the client finishes connecting waits until `sxm_running` turns true, then starts ffmpeg and announces `HLS_STREAM_STARTED` with its playback URL (the [player worker](cli-player-worker.md) in shared mode waits on exactly that event). Every loop pass then watches for three reasons to die — SXM going down, ffmpeg exiting (its stderr is drained first, so the exit reason lands in the log), or the stream file still missing after a 30-second grace window. Any of them sets the worker's local shutdown event, and the parent's [recovery policy](index.md#supervision-model) takes over. The shared recorder's pipeline is torn down and the next player trigger rebuilds it. A per-channel recorder has its archiver and processor torn down and restarts from its spawn spec, or with the reconnect when SXM is what went down.

ffmpeg runs in its own session and process group. Stopping it sends SIGKILL to the group at once: neither output has a trailer to write, and ffmpeg acts on SIGTERM only at its next playlist reload, up to a segment length away.

ffmpeg stderr lines ride to the main loop as `HLS_STDERROR_LINES`, where a served `503` among them is read as an upstream failure and forces a full SXM reset.

## Scheduled Buffer Reset

The buffer grows without bound, so scoped recorders check once a day — at `--stream-reset-time`, defaulting to 03:00 local — whether the buffer has outgrown 12 hours. If it has, they stop ffmpeg, delete the file and start fresh, re-announcing `HLS_STREAM_STARTED` so the [anchor](server-worker.md#stream-tracking) and the archive math restart from the new buffer's position 0. The shared recorder is exempt: taking it down on a schedule would kill live playback, and nothing downstream splices from it.

```mermaid
flowchart TD
    subgraph inputs["Inputs"]
        SS[/"SXM_STATUS event<br />sxm_running"/]
    end

    subgraph hw["HLSWorker (hls shared / hls_octane scoped)"]
        LZ{"stream started?"}
        W{"sxm_running?"}
        ST["start ffmpeg<br />publish HLS_STREAM_STARTED"]
        CK{"SXM up? ffmpeg alive?<br />stream file exists?"}
        RST{"reset time passed and<br />buffer over 12h? (scoped only)"}
        SR["scheduled reset:<br />stop ffmpeg, delete buffer,<br />restart, re-announce"]
        SD["set local shutdown<br />parent recovers the pipeline"]
        ER["drain ffmpeg stderr<br />publish HLS_STDERROR_LINES"]
    end

    PROXY["[Server Worker](server-worker.md) proxy<br />GET /api/channels/id/live.m3u8"]
    FF["ffmpeg<br />HLS in, -c:a copy"]
    PB["MPEG-TS playback<br />udp:// or unix socket<br />listeners attach"]
    BUF[("streams/channel-id.aac<br />rolling buffer")]
    ARCH["[Archiver Worker](archiver-worker.md)<br />[Processor Worker](processor-worker.md)"]

    SS --> W
    SS --> CK
    LZ -->|"no"| W
    LZ -->|"yes"| CK
    W -->|"yes"| ST
    W -->|"no, wait for the next pass"| LZ
    ST --> FF
    CK -->|"no to any"| SD
    CK -->|"healthy"| RST
    RST -->|"no"| ER
    RST -->|"yes"| SR
    SR --> FF
    FF -->|"pull HLS"| PROXY
    FF --> PB
    FF --> BUF
    BUF --> ARCH
    ER -->|"503 upstream failure"| MAIN["main loop<br />forces a SXM reset"]
```

## Related

- [Archiver Worker](archiver-worker.md) — splices the buffer into archive chunks
- [CLI Player Worker](cli-player-worker.md) — consumes the playback sink
- [Architecture overview](index.md)
