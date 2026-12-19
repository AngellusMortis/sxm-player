# Processor Worker

`ProcessorWorker` (`sxm.player.workers.processor`) splices individual
songs and shows out of a channel's recorded audio and catalogs them in
the SQLite song database under `processed/`. It is the last stage of
the archiving pipeline: the [HLS worker](hls-worker.md) records the
buffer, the [archiver](archiver-worker.md) chunks it, and this worker
cuts each [song/show marker](index.md#events) out as its own file
under `processed/<channel>/songs/` or `…/shows/`, with a row in the
database pointing at it by path.

The shared worker is named `processor`; one per archived channel, the
workers are scoped and named `processor_<channel_id>`.

## Loop

Waking every 10 minutes (its first pass after 90 seconds, just behind
the archiver's), the worker walks the current channel's live markers —
song cuts and episode markers from `UPDATE_METADATA` — and for each
one not already in the database:

1. **Resolves the media source.** When the buffer's position 0 is
   [anchored](server-worker.md#stream-tracking) and the cut's audio
   already lies within it, the splice comes from the continuous stream
   file — one unbroken timeline, no chunk seams. The file's measured
   length must also reach the cut's end (a stalled recorder writes
   less than the clock implies); until it does the cut waits for the
   next pass. Otherwise the cut is
   resolved against the [archive chunks](archiver-worker.md): a cut
   longer than one chunk (a show) or straddling a chunk boundary
   becomes several windows, each on its own chunk's timeline. Chunks
   must cover the padded span continuously; a real gap means the cut
   is skipped whole rather than spliced with a hole. Overlapping
   duplicate chunks (leftovers from a superseded chunk grid) are
   skipped so a span is never spliced twice.
2. **Applies the padding.** Linear-channel air-time stamps run ahead
   of the audio and drift, so cuts get a wide head and tail pad to
   guarantee the whole song is captured — capture-completeness beats
   tightness, and trimming is a future feature. XTRA channels stitch
   on-demand clips onto an exact timeline, so their pads only absorb
   a couple of seconds of anchor jitter.
3. **Splices and catalogs.** Each window is cut with ffmpeg and the
   windows are concatenated into the final M4A (or `.aac` / `.mp3` with
   `--format`) file, laid out as
   `processed/<channel>/<songs|shows>/<Artist>/<Album>/<Title>.<guid>.m4a`.
   The database row stores the path relative to the database file, so
   the whole output folder stays movable.
4. **Remembers unrecoverable failures.** A cut whose head predates the
   oldest media on disk (the archive begins after the song started)
   can never be spliced. So can a cut whose span crosses a hole in the
   archive, or whose tail is missing once newer media exists (or the cut
   ended over an hour ago), and a cut that repeatedly splices to a
   too-small file — tried once more, then treated the same way. Its
   GUID is recorded in
   `processed/<channel>/.splice_failures.json` — bounded and TTL'd —
   so later passes skip it instead of re-warning, keeping the log for
   real issues only. A headless cut is expected for anything that aired
   around recorder start, so it is logged at info; a repeated too-small
   splice is still a warning.
5. **Probes episode exposure.** After a live show (an episode marker) is
   spliced, the worker GETs the running proxy's existing
   `GET /api/episodes/` search route with `q=<show name>` (the proxy owns
   the SXM client and the search route never tunes anything), and looks
   for an episode with the cut's title and show name aired within an 8-hour
   window of the cut (the API assigns an episode its own GUID, and a rebroadcast
   reuses the original airing's entry). The log records whether it is
   exposed, not listed yet (with how long after air the check ran), or
   that the check failed. This is research instrumentation for deciding
   whether shows can be ripped from the API instead of spliced from the
   live stream; a failed probe is logged and never interrupts the loop,
   and without a proxy address the check is skipped. No SXM credentials
   enter this worker.

```mermaid
flowchart TD
    subgraph pw["ProcessorWorker (processor / processor_octane scoped)"]
        L["loop, every 10 minutes<br />(first pass after 90s)"]
        SRC["resolve the source, with pads:<br />wide for linear, tight for XTRA"]
        CHK{"where does the cut's<br />media live?"}
        WIN["build windows per chunk straddled,<br />continuity checked,<br />overlapping duplicates skipped"]
        CUT["splice with ffmpeg, concatenate windows"]
        ROW["insert database rows<br />(paths relative to the DB)"]
        FAIL["record unrecoverable cut<br />in .splice_failures.json<br />(includes repeats of too-small splices)"]
        PROBE["GET the local proxy's<br />/api/episodes/?q=show name route<br />(search, never tunes)"]
    end

    LIVE[/"live markers<br />song cuts + episode markers<br />from UPDATE_METADATA"/]
    ANC[/"stream anchor<br />UPDATE_STREAM_ANCHOR"/]
    BUF[("(stream buffer)<br />continuous timeline")]
    CH[("(archive chunks)<br />immutable 10-minute windows")]
    FAILF[(".splice_failures.json<br />bounded, TTL'd")]
    OUT[("processed/channel-id/songs|shows/<br />Artist/Album/Title.guid.m4a")]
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
