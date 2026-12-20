# Processor Worker

`ProcessorWorker` (`sxm.player.workers.processor`) splices individual songs and shows out of a channel's recorded audio and catalogs them in the SQLite song database under `processed/`. It is the last stage of the archiving pipeline: the [HLS worker](hls-worker.md) records the buffer, the [archiver](archiver-worker.md) chunks it, and this worker cuts each [song/show marker](index.md#events) out as its own file under `processed/<channel>/songs/` or `…/shows/`, with a row in the database pointing at it by path.

The shared worker is named `processor`; one per archived channel, the workers are scoped and named `processor_<channel_id>`.

## Loop

Waking every 10 minutes (its first pass after 90 seconds, and each later one about 30 seconds behind an archiver pass), the worker walks the current channel's live markers — song cuts and episode markers from `UPDATE_METADATA` — and for each one not already in the database:

1. **Resolves the media source.** When the buffer's position 0 is [anchored](server-worker.md#stream-tracking) and the cut's audio already lies within it, the splice comes from the continuous stream file — one unbroken timeline, no chunk seams. The file's measured length must also reach the cut's end (a stalled recorder writes less than the clock implies); until it does the cut waits for the next pass. Otherwise the cut is resolved against the [archive chunks](archiver-worker.md): a cut longer than one chunk (a show) or straddling a chunk boundary becomes several windows, each on its own chunk's timeline. Chunks must cover the padded span continuously; a real gap means the cut is skipped whole rather than spliced with a hole. Overlapping duplicate chunks (leftovers from a superseded chunk grid) are skipped so a span is never spliced twice.
2. **Applies the padding.** Linear-channel air-time stamps run ahead of the audio and drift, so cuts get a wide head and tail pad to guarantee the whole song is captured — capture-completeness beats tightness, and trimming is a future feature. XTRA channels stitch on-demand clips onto an exact timeline, so their pads only absorb a couple of seconds of anchor jitter.
3. **Splices and catalogs.** Each window is cut with ffmpeg and the windows are concatenated into the final M4A (or `.aac` / `.mp3` with `--format`) file. A song is laid out as `processed/<channel>/songs/<Artist>/<Album>/<Title>.<guid>.m4a`, with no album folder when the cut names no album, and a show as `processed/<channel>/shows/<Show>/<Title>.<YYYY-MM-DD-HH.MM>.<guid>.m4a`. The database row stores the path relative to the database file, so the whole output folder stays movable.
4. **Remembers unrecoverable failures.** A cut whose head predates the oldest media on disk (the archive begins after the song started) can never be spliced. So can a cut whose span crosses a hole in the archive, a cut that no chunk holds or whose tail is missing once newer media exists (or the cut ended over an hour ago), and a cut whose splice repeatedly fails or comes out too small — tried once more, then treated the same way. Its GUID is recorded in `processed/<channel>/.splice_failures.json` — bounded and TTL'd — so later passes skip it instead of re-warning, keeping the log for real issues only. A cut that aired before or around recorder start is expected, so it is logged at info; a repeated too-small splice is still a warning.
5. **Checks episode exposure.** After a show is spliced, the worker searches the proxy's `GET /api/episodes/` route for the same episode and logs whether SXM lists it on demand; a failed check is logged and never interrupts the loop.

```mermaid
flowchart TD
    subgraph pw["ProcessorWorker (processor / processor_octane scoped)"]
        L["loop, every 10 minutes<br />(first pass after 90s)"]
        SRC["resolve the source, with pads:<br />wide for linear, tight for XTRA"]
        CHK{"where does the cut's<br />media live?"}
        WIN["build windows per chunk straddled,<br />continuity checked,<br />overlapping duplicates skipped"]
        CUT["splice with ffmpeg, concatenate windows"]
        ROW["insert database rows<br />(paths relative to the DB)"]
        FAIL["record unrecoverable cut<br />in .splice_failures.json<br />(includes repeats of failed or too-small splices)"]
        PROBE["GET the local proxy's<br />/api/episodes/?q=show name route<br />(search, never tunes)"]
    end

    LIVE[/"live markers<br />song cuts + episode markers<br />from UPDATE_METADATA"/]
    ANC[/"stream anchor<br />UPDATE_STREAM_ANCHOR"/]
    BUF[("(stream buffer)<br />continuous timeline")]
    CH[("(archive chunks)<br />immutable 10-minute windows")]
    FAILF[(".splice_failures.json<br />bounded, TTL'd")]
    OUT[("processed/channel-id/<br />songs/Artist/Album/Title.guid.m4a<br />shows/Show/Title.date.guid.m4a")]
    DB[("processed/songs.db")]
    API[/"local HTTP proxy<br />/api/episodes/?q=show name"]
    LOGS[("(player log)<br />exposed / not listed / check failed")]

    LIVE --> L
    ANC --> SRC
    BUF --> SRC
    CH --> SRC
    L --> SRC --> CHK
    CHK -->|"inside the anchored buffer"| CUT
    CHK -->|"across archive chunks"| WIN --> CUT
    CHK -->|"not on disk yet"| SKIP["skip, retry next pass"]
    CHK -->|"head predates the oldest media"| FAIL --> FAILF
    CUT --> OUT
    CUT --> ROW --> DB
    CUT -->|"episode marker"| PROBE
    PROBE --> API
    PROBE --> LOGS
    DB -->|"already-spliced guids"| L
```

## Related

- [Archiver Worker](archiver-worker.md) — produces the chunks this worker splices
- [HLS Worker](hls-worker.md) — produces the continuous buffer
- [Architecture overview](index.md)
