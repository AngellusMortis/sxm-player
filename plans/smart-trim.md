# Smart Trim Plan

Post-process spliced song files so they contain only the song — no DJ talk-over, jingles, sweepers, or splice padding. Runs unattended, long-term, over the whole archive.

## Goals

1. **Never clip song content.** A trimmed file that is missing the first or last second is worse than one with extra audio. Uncertainty always resolves toward keeping more audio.
2. Remove the ~20s splice padding and adjacent non-music audio so files are usable in a music library.
3. Survive long-term, low-supervision operation: throttled CPU use, no network, deterministic re-runs, observable results.
4. Improve over time: a song's trim can be refined later when more evidence (more captures) arrives.
5. **Match the same version.** Captures are grouped by version (Single/EP/Album release, ISRC, track number, duration) before any overlay, so a live, remix, or guest-artist capture never poisons a studio capture's trim.
6. **Pristine processed copies.** After trimming, each song gets the best metadata available (Single > EP > Album, artwork-matched, XMCut fallback), written as tags, and moves to the Plex layout under `processed/songs/` with `raw = False` and all raw copies deleted.
7. **Skip processed duplicates.** A splice that duplicates an already-processed song (same version) is skipped entirely.

## Non-Goals

- Song identification/recognition (SXM metadata already tells us what aired).
- Shows/episodes — songs only. `XMEpisodeMarker` splices and `DBEpisode` rows are untouched by this plan.
- Removing talk/jingles _inside_ a song (intros with DJ shout-outs stay).
- Sample-exact trims via re-encode. Trims stay lossless stream copy; the AAC frame quantum (~21ms) is inside every margin below.

## Depends On

This plan builds on two others and is not usable until both have landed:

- `plans/metadata-database.md` — `sxm.api.metadata`: the `MetadataClient`/`TrackMetadata` interface, the Deezer backend, `write_tags`, and `resolve_and_tag`. Smart-trim consumes it; it does not re-implement search or tagging. (Extended here with `release_type`/`album_art_url` — see Metadata Requirements.)
- `plans/raw-property.md` — the `raw` column on `DBSong` and the `raw/` layout. Smart-trim flips `raw` and deletes raw copies; it assumes that plan has landed.

## Strategy: Two Evidence Tiers

The same song airs repeatedly, and the processor already keeps up to `MAX_DUPLICATE_COUNT = 5` captures per (title, artist) in `songs.db`. Multiple captures of the _same performance_ are the strongest evidence available — they need no model, no training, and produce exact sample offsets. Version Matching (below) guarantees the group is one version, not just one title.

### Tier 1 — Cross-Capture Consensus Alignment (Primary, No ML)

Two captures of the same performance contain identical audio for the song itself but _different_ adjacent junk (different DJ talk, different padding). Aligning them against each other reveals where the shared content — the song — actually starts and ends.

Algorithm, per duplicate group:

1. Decode each capture's head window (first ~45s) and tail window (last ~45s) to low-rate mono PCM (8–16 kHz, one channel) with PyAV (`av`) — the repo is ffmpeg-free; `sxm.player.av` already demuxes/muxes with `av.open` and `sxm.api.av` decodes AAC packets to frames. Windows sized to cover the worst observed padding plus margin.
2. Compute a coarse feature sequence per window (e.g. 100ms-band energy or log-mel frames; plain numpy FFT, no scipy/librosa needed).
3. Pairwise cross-correlate head sequences (and tail sequences) to find the best alignment offset. A strong peak = the captures share content.
4. **Consensus:** trim bounds = the aligned extent of the shared audio. With 3 captures, take the median offset; require agreement within a tolerance (e.g. 250ms) or fall back.
5. Apply bounds minus a small head/tail margin (see Margins).

Properties that make this robust:

- The middle of the song overlaps identically across captures, so alignment succeeds even when the _edges_ differ (one capture has talk-over intro, another doesn't). Alignment anchors on the shared middle, then projects out to the divergent edges.
- No concept of "what a song sounds like" is needed — only "these two files contain the same audio".
- Failures are detectable: a flat correlation peak (no shared content — different performance, live variant, corrupted capture) downgrades the group to Tier 2.

Limitations:

- Needs ≥2 captures of the same performance. New songs have one.
- Live/remix variants of the same title are split into their own version groups before alignment (see Version Matching). The flat-peak check remains a backstop.
- DJ talk _during_ the song intro (drowning the music) exists in every capture if it's part of the broadcast mix; consensus cannot remove what the "identical" audio includes. Tier 2 edge classification trims the worst of these, but when talk overlaps music, we keep the music (Goal 1).

## Version Matching

Songs from different channels are different versions of the same title — another guest artist, a live take, a remix. The processor dedupes on (title, artist) in `_process_cuts`, so without a version test a live capture would be overlaid against a studio capture and produce bounds that fit neither.

- **Version key.** Resolve each cut once via `sxm.api.metadata` (Single > EP > Album, see Metadata Requirements) and key the capture on `(title, primary artist, release_type, album, track_number, disc_number, isrc)`. When the lookup misses, fall back to the `read_xm_cut` fields `(title, artist, album)` plus trimmed duration within 1.5s.
- **Grouping.** Captures overlay (Tier 1) only when version keys match exactly. A group whose captures disagree on the key is split into version subgroups; overlay runs within each subgroup. A capture with no version-mate stays a singleton (Tier 2).
- **Backstop.** A version key alone does not prove identical audio — a live version can reuse the studio ISRC. Tier 1's flat-peak check stays and still downgrades to Tier 2 on a flat peak.

## Tier 2 — Single-Capture Boundary Estimation (Fallback; Small Model)

For captures with no usable consensus — singletons today (a song's first airing), groups whose captures won't align, and veto duty over suspicious Tier 1 results — classify audio frames around the expected boundary as music / speech / other, then refine:

1. **Frame classifier**: a small ONNX model scores sliding ~1s windows over the head/tail regions. Candidates evaluated below; the job is only "does this 1s sound like music vs. talking vs. sweeper?", not fine-grained boundaries.
2. **Boundary refinement**: run spectral-flux (onset) detection on the music↔non-music transition zone to pin the boundary to ~10ms, then clamp to a safe margin inside the transition.
3. **Duration sanity check**: SXM metadata gives `cut.duration` (an `XMCut.duration: timedelta` on the pydantic model in `src/sxm/models.py`). Estimated music span vs. metadata duration beyond a tolerance → distrust the estimate, widen margins, keep audio.

### Best-Capture Selection

Among a duplicate group, once all captures are trimmed, rank and prune: prefer captures whose (trimmed) boundaries have the least adjacent non-music audio and no clipped edges; tie-break on earlier air time. Superseded captures are deleted per the existing duplicate-pruning behavior, but never the only copy of a song. Selection runs within a version group only — never across versions.

## Candidate Models for Tier 2 (Research)

| Tool                                    | Size/stack                       | Fit                                                                                                                                                                                                       |
| --------------------------------------- | -------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **YAMNet (ONNX)**                       | ~4MB weights, `onnxruntime`, CPU | 521 AudioSet classes incl. Speech/Music/music-genres; 0.96s frames; per-frame scores suit a head/tail classifier. Preferred: tiny, CPU-fast, no TensorFlow.                                               |
| **inaSpeechSegmenter**                  | TensorFlow (heavy, ~GB env)      | Purpose-built radio/TV segmentation (speech/music/noise; ranked #1 VAD on a French TV/radio benchmark; py3.8–py3.13). Best _accuracy pedigree_ but TF is far too heavy as a runtime dep for this project. |
| **silero-vad**                          | ~2MB ONNX                        | Rejected: trained speech-vs-non-speech, known to fire on singing/music → would eat vocal-heavy intros.                                                                                                    |
| **dejavu / chromaprint fingerprinting** | python+mysql/postgres            | Rejected for alignment: Shazam-style fingerprinting solves _identification_, not offset measurement; deps (MySQL) unacceptable. Plain cross-correlation does the job.                                     |
| **Whisper / demucs**                    | GPU-class                        | Rejected: transcription/source-separation is overkill and too slow for unattended bulk passes.                                                                                                            |

Recommendation: **YAMNet via onnxruntime** if Tier 2 is needed at all. Verify in the prototype phase whether plain energy/spectral-flux heuristics alone suffice for the common cases (cold starts after jingles, talk-over detectable as non-music frames) — the model may end up only a tiebreaker.

## Margins (Bias Toward Over-Capture)

- Head/tail margin under confident Tier 1 consensus: **+250ms**.
- Tier 2 (model/heuristic estimate): **+750ms**.
- Duration check fails or correlation is ambiguous: keep current padding (file stays effectively untrimmed, flagged for later refinement).

Stream-copy trimming quantizes to ~21ms AAC frames; all margins dwarf it.

## Metadata Requirements

`TrackMetadata` (in `plans/metadata-database.md`) gains `release_type: Optional[str]` ("single" | "EP" | "album") and `album_art_url: Optional[str]`, populated by the Deezer backend from `album.record_type` and `album.cover_xl`. Verify `record_type` values against the pinned deezer-python; if it only returns "album"/"single", classify EP by track count (3–6 tracks and not a single) — decide in implementation, record the decision.

Candidate scoring (in smart-trim, not in `resolve_and_tag`): release-type rank first (Single, then EP, then Album), then artwork similarity, then duration closeness to the trimmed file's duration.

- **Artwork similarity.** Fetch the XMCut image (largest square from `cut.cut.album.arts`; the DB row's `image_url` is the fallback) and each candidate's `album_art_url`; decode with PyAV, compute an 8×8 average hash with numpy, and rank by Hamming distance. SXM often uses the actual single/EP/album art, so a close match is strong evidence the broadcast used that release. Tiebreaker only — it never overrides the release-type rank (open question: exact distance-0 match).

## Processing Pipeline

After a song is trimmed, metadata is written to the file and it moves to its final home. The raw splice is never modified; the trimmed file is a new file promoted only after tagging.

1. **Splice** (existing): raw file under `raw/<channel>/songs/…`, `embed_xm_cut`, row with `raw=True`, `status=pending`.
2. **Trim** (Tier 1 or Tier 2) into a new file beside the raw one.
3. **Resolve metadata** (Version Matching + Metadata Requirements). Fall back to the `read_xm_cut` XMCut fields (title/artist/album only) when the API misses.
4. **`write_tags`** on the trimmed file.
5. **Move** to the Plex layout (below) and update the row: `file_path`, `title`/`artist`/`album`/`isrc`/`track_number`/`disc_number`/`release_type` from the resolved metadata, `raw=False`, `status=processed`.
6. **Delete** every other raw row for the same version key — file from disk, row from DB. The unpromoted trimmed file beside the raw one is deleted too.

### Plex Layout

`{output}/processed/songs/<Artist>/<Album>/<TrackNumber> - <Title>.<ext>` (a `StorageBackend` key relative to `processed/`, resolved via `get_processed_storage_backend()`) — Singles, EPs and albums are all albums in Plex, each in its own folder under the artist:

```text
{output}/processed/songs/
   ArtistName/
      AlbumName/
         01 - TrackName.m4a
         302 - TrackName.m4a   (disc 3, track 2)
```

Track numbers are zero-padded to 2 digits; multi-disc files prepend the disc number to the track number. Use the resolved metadata for artist/album/title (not the path-filtered raw strings), sanitized with the existing `_path_filter`. When no track number resolved (XMCut fallback), the filename is `<Title>.<guid>.<ext>` under `<Artist>/<Album>/` (or `<Artist>/Unknown Album/` when no album).

### Going Forward: Skip Processed Duplicates

In `_process_cuts`, before splicing, resolve the cut's version key (metadata, cached per (title, artist) per run) and query for a `raw=False` row with the same version key (title + artist + ISRC + track_number, or title + artist + album + duration when ISRC/track_number are unknown). On a hit, skip the splice entirely — no file, no row. The `MAX_DUPLICATE_COUNT` check stays for raw duplicates.

## Integration

- New **`TrimWorker`** (multiprocessing worker, one per channel, spawned alongside the processor via `runner.create_worker`, as `start_archive_streams` does for `HLSWorker`) — trim failures must never take down splicing, which stays the critical path.
- Trigger points:
    - on splice (Tier 2 pass);
    - when a new duplicate capture lands (re-run Tier 1 for the version group; re-trim files whose bounds change; prune per best-capture selection).
- DB: extend the `DBSong` table in `src/sxm/player/models.py` with trim state (`trim_state`: pending/tier1/tier2/failed, `trim_start`, `trim_end` relative to file start, `consensus_group`) plus `status` (String, `server_default="pending"`, non-nullable) and `isrc`, `track_number`, `disc_number`, `release_type` (nullable). `raw` comes from `plans/raw-property.md`. Nullable columns pick up the existing migration machinery for free: `init_db` runs `Base.metadata.create_all` then `_add_missing_columns` (`src/sxm/player/db.py`), which `ALTER TABLE ADD COLUMN`s any missing nullable column on an existing `songs.db`.
- Files: trim to a temp file then atomically rename; never modify in place. Originals under `archive/` are untouched, so any trim is reversible by re-splicing. The raw splice under `raw/` is also never modified; the trimmed file is a new file promoted only after tagging.
- Throttle: analyze at most N minutes of audio per worker wakeup; idle otherwise. Alignment work is ~seconds of CPU per song on low-rate PCM.
- CLI: a cyclopts `OPTION_SMART_TRIM` boolean on `sxm.cli.player.main` (the player CLI is cyclopts, not typer/click), default on once stable. It is only meaningful with the archive pipeline running, which defaults to `SXM_DATA_DIR/files` (no `--output-folder`; that flag only migrates then halts), so it rides the same gate rather than adding a new one.
- Logging: one INFO line per trimmed file (bounds, tier, margins), DEBUG for correlation details; failures WARN with reason.

## Dependencies

- `numpy` (new direct dep in the `player` dependency group, numpy 2.x for Python ≥3.12 — pinned exactly, `uv lock` with the existing freeze).
- `onnxruntime` + YAMNet weights, **only if** the prototype shows Tier 2 needs a model. Ship the model file via a lazy download pinned by checksum, or vendored into a cache dir like the HLS one. Kept optional: consensus alone works for most of the archive over time.
- Decoding uses PyAV (`av`, already pinned in the `player` group) throughout: decode head/tail windows to mono PCM via `av.open`, and trim by stream-copy re-muxing (e.g. `av.open` + `add_stream_from_template`, as `AvRecorder` does) rather than ffmpeg CLI.

## Phased Implementation

1. **Dependencies** — land `plans/metadata-database.md` (extended per Metadata Requirements) and `plans/raw-property.md`.
2. **Prototype (`.scratch/`)** — no production code changes. Build head/tail cross-correlation over the _current real corpus_ (`output/processed`, plus the known-good and known-bad files tracked in `archiver.md`). Deliverable: per-file proposed bounds + confidence, and a spot-check report for listening. Gate: user listens to a handful and signs off on the bounds.
3. **Tier 2 bake-off (offline)** — run YAMNet ONNX vs. spectral-flux-only on the same corpus; measure how often each correctly marks the boundary on the known-bad examples. Pick the lightest thing that works.
4. **Integration** — `TrimWorker`, version grouping, DB columns + migration, metadata pipeline (Single > EP > Album + artwork), processed move + raw cleanup + `status`, duplicate skip, CLI flags, logging, tests (synthetic corpus: generated tones/noise/talk-shaped bursts with known ground-truth bounds; correlation math unit-tested directly; version grouping splits live vs. studio captures; metadata scoring picks Single over Album and artwork tiebreak; processed move sets `raw=False`, `status=processed`, deletes raw copies; duplicate skip).
5. **Soak** — a long stress run alongside the user's normal archiving; review trimmed bounds in bulk stats before defaulting the feature on.

## Risks / Open Questions

- **Beat-mixed channels** (dance formats crossfade tracks): the true "song start" is a mix, not an edge. Consensus still yields a _consistent_ trim across captures; document that trimmed files on mixed channels keep the crossfade tail rather than cutting it.
- **Talk-over baked into every capture**: kept (Goal 1). If this annoys in practice, a future feature flag can mark such files instead.
- **Different performances sharing a title**: alignment refuses (flat peak), falls back safely.
- **CPU budget while recording 9+ channels**: prototype measures real cost; worker stays throttled and skip-clean when the box is busy.
- **Deezer `record_type` reliability**: if it does not distinguish EP, the track-count heuristic misclassifies some EPs as albums — the artwork tiebreaker mitigates, but priority order degrades. Verify against live Deezer data in the metadata-database plan.
- **Artwork similarity threshold**: how close is "the same art"? Distance-0 vs. ≤4 Hamming distance; SXM crops/resizes, so expect small distances. Decide from the corpus.
- **Version key from metadata vs. audio**: ISRC identifies the recording, not the performance; a live version reusing the studio ISRC would still mis-group — the Tier 1 flat-peak backstop covers it.
- Open: exact margin values, and whether Tier 2 needs the model at all — both decided by prototype data, not assumed.
