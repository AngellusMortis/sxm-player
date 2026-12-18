# Archiver Worker

`ArchiveWorker` (`sxm.player.workers.archiver`) turns a channel's
continuous [stream buffer](hls-worker.md#the-ffmpeg-process) into
immutable archive chunks: fixed ten-minute M4A files (or MP3 with
`--export-mp3`) whose filenames carry their radio-time span, written
under `archive/<channel>/` in the output folder. Those chunks are the
durable record the [processor](processor-worker.md) splices songs and
shows from — durable because they survive a recorder restart, unlike
the rolling buffer.

The shared worker is named `archiver`; one per archived channel, the
workers are scoped and named `archiver_<channel_id>`.

## Loop

The worker wakes every 10 minutes (its first pass runs after 11
minutes, guaranteeing a full chunk of audio exists) and, for the
channel it owns:

1. **Validates the buffer's name** — anything in `streams/` that is
   not this channel's buffer is a stray file and is deleted.
2. **Checks the buffer is growing** — a byte-for-byte stalled buffer
   means the recorder has gone bad, so the worker publishes
   `KILL_HLS_STREAM` and the main loop tears the channel's pipeline
   down for a rebuild.
3. **Splices completed chunks** — with the buffer's position 0
   [anchored](server-worker.md#stream-tracking) in radio time, every
   completed 10-minute window after the initial 5-second buffer offset
   is spliced out as
   `archive/<channel>/<channel>.<start>.<end>.m4a` and never touched
   again. Chunk names stay truthful even across recorder restarts,
   because the anchor maps position 0 to when the recorder actually
   spawned.
4. **Prunes** — a chunk is deleted when it is superseded by a newer
   chunk with the same start time, or older than 24 hours — _unless_
   it overlaps a show that has aired but not been spliced yet, in
   which case it is kept until the processor catches up. Age is judged
   by modification time, since reading a chunk does not extend its
   life.

The anchor is what keeps the archive honest: a recorder restart
rewrites the buffer from position 0 while the run's original start
time no longer describes it, so splices are placed by elapsed audio
(`position 0 + seconds of audio since spawn`) rather than wall clock
alone.

```mermaid
flowchart TD
    subgraph aw["ArchiverWorker (archiver / archiver_octane scoped)"]
        L["loop, every 10 minutes<br />(first pass after 11)"]
        V{"buffer file name<br />matches the channel?"}
        DEL["delete the stray file<br />and move on"]
        G{"buffer grew since<br />the last pass?"}
        SP["splice completed windows:<br />buffer +5s offset, then every 10 min"]
        PR["prune chunks over 24h old,<br />spare pending-show chunks,<br />drop superseded duplicates"]
        KS["publish KILL_HLS_STREAM"]
        ST["set local shutdown"]
    end

    BUF[("(stream buffer)<br />streams/channel-id.aac<br />from the [HLS Worker](hls-worker.md)")]
    ANC[/"stream anchor<br />UPDATE_STREAM_ANCHOR"/]
    CH[("archive/channel-id/<br />channel-id.start.end.m4a<br />immutable 10-minute chunks")]
    PROC["[Processor Worker](processor-worker.md)"]
    DB[("song database<br />episode guids already spliced")]

    BUF --> L
    ANC --> SP
    L --> V
    V -->|"stray file"| DEL
    V -->|"this channel's buffer"| G
    G -->|"stalled"| KS
    KS -.->|"teardown"| HLS["[HLS Worker](hls-worker.md) rebuilt by the parent"]
    G -->|"growing"| SP --> CH
    CH --> PROC
    CH --> PR
    DB -->|"pending shows to keep"| PR
```

## Related

- [HLS Worker](hls-worker.md) — produces the buffer this worker chunks
- [Processor Worker](processor-worker.md) — consumes the chunks
- [Architecture overview](index.md)
