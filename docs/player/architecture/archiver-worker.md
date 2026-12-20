# Archiver Worker

`ArchiveWorker` (`sxm.player.workers.archiver`) turns a channel's continuous [stream buffer](hls-worker.md#the-ffmpeg-process) into immutable archive chunks: fixed ten-minute M4A files (or `.aac` / `.mp3` with `--format aac` / `--format mp3`) whose filenames carry their radio-time span, written under `archive/<channel>/` in the output folder. Those chunks are the durable record the [processor](processor-worker.md) splices songs and shows from — durable because they survive a recorder restart, unlike the rolling buffer.

The shared worker is named `archiver`; one per archived channel, the workers are scoped and named `archiver_<channel_id>`.

## Loop

The worker wakes every 10 minutes (its first pass runs after 11 minutes, guaranteeing a full chunk of audio exists) and, for the channel it owns:

1. **Validates the buffer's name** — anything in `streams/` that is not this channel's buffer is a stray file and is deleted.

2. **Checks the buffer is growing** — a buffer that is byte-for-byte unchanged since the previous pass is tolerated for a few passes, since an upstream playlist rewrite can stall the recorder's ffmpeg temporarily. After three consecutive stalled passes (about 30 minutes without growth) the buffer is considered wedged, so the worker publishes `KILL_HLS_STREAM` and the main loop tears the channel's pipeline down for a rebuild.

3. **Splices completed chunks** — with the buffer's position 0 [anchored](server-worker.md#stream-tracking) in radio time, every completed 10-minute window after the initial 5-second buffer offset is spliced out as `archive/<channel>/<channel>.<start>.<end>.m4a` and never touched again. Chunk names stay truthful even across recorder restarts, because the anchor maps position 0 to when the recorder actually spawned.

    Two guards make that pass idempotent:

    - **No anchor, no pass.** Until the server reports a segment and establishes the anchor — a fresh recording, or the first pass after a restart — the pass is skipped rather than naming chunks from a guess. Guessed names never match later passes, so the exists check would always miss and re-splice everything.
    - **The chunk grid is locked per recorder spawn.** Segment air times jitter a few seconds pass to pass; measuring the anchor fresh every pass would shift every chunk name and re-splice the whole archive under near-identical names forever. Instead the position-0 creation time is measured once and locked: jitter never renames a chunk, and only a sustained movement beyond 15 seconds (a real upstream resync) rebases the grid with a warning. Chunks from a superseded grid are not deleted — they age out via the 24-hour retention, and the processor skips overlapping duplicate chunks when splicing.

    Chunks stop where the buffer's measured length ends: a recorder that fell behind has written less audio than the clock implies, and those windows wait for a later pass.

    A chunk that ended more than 24 hours ago is not spliced: pruning has already dropped it, and a fresh copy would live another 24 hours.

    A failed splice leaves nothing behind: a partial output file would shadow the retry with truncated media, so it is unlinked before the next pass re-attempts the chunk. A splice whose output holds no media counts as failed.

4. **Prunes** — at the start of every pass, independently of splicing: a chunk is deleted when it is older than 24 hours — _unless_ it overlaps a show that has aired but not been spliced yet, in which case it is kept until the processor catches up. Age is judged by modification time, since reading a chunk does not extend its life. Nothing is pruned before the first chunk exists (the channel's archive folder is created on the first splice).

The anchor is what keeps the archive honest: a recorder restart rewrites the buffer from position 0 while the run's original start time no longer describes it, so splices are placed by elapsed audio (`position 0 + seconds of audio since spawn`) rather than wall clock alone.

```mermaid
flowchart TD
    subgraph aw["ArchiveWorker (archiver / archiver_octane scoped)"]
        L["loop, every 10 minutes<br />(first pass after 11)"]
        V{"buffer file name<br />matches the channel?"}
        DEL["delete the stray file<br />and move on"]
        G{"buffer grew since<br />the last pass?"}
        A{"stream anchor<br />established?"}
        NOA["skip the splice —<br />chunk names would be guesses,<br />pruning still runs"]
        GRID["lock the chunk grid per spawn:<br />jitter keeps names stable,<br />only a sustained &gt;15s move rebases"]
        SP["splice completed windows:<br />buffer +5s offset, then every 10 min,<br />failed splices leave no partial file"]
        PR["prune chunks over 24h old,<br />spare pending-show chunks,<br />every pass, before splicing"]
        KS["publish KILL_HLS_STREAM"]
        ST["set local shutdown"]
    end

    BUF[("(stream buffer)<br />streams/channel-id.aac<br />from the [HLS Worker](hls-worker.md)")]
    ANC[/"stream anchor<br />UPDATE_STREAM_ANCHOR"/]
    CH[("archive/channel-id/<br />channel-id.start.end.m4a<br />immutable 10-minute chunks")]
    PROC["[Processor Worker](processor-worker.md)<br />skips overlapping duplicate chunks"]
    DB[("song database<br />episode guids already spliced")]

    BUF --> L
    ANC --> A
    L --> PR
    L --> V
    V -->|"stray file"| DEL
    V -->|"this channel's buffer"| G
    G -->|"stalled 3 passes"| KS
    KS -.->|"teardown"| HLS["[HLS Worker](hls-worker.md) rebuilt by the parent"]
    G -->|"growing"| A
    A -->|"no anchor yet"| NOA
    A -->|"anchored"| GRID --> SP --> CH
    CH --> PROC
    CH --> PR
    DB -->|"pending shows to keep"| PR
```

## Related

- [HLS Worker](hls-worker.md) — produces the buffer this worker chunks
- [Processor Worker](processor-worker.md) — consumes the chunks
- [Architecture overview](index.md)
