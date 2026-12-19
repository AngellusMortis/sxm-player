# Smart Trim Plan

Post-process spliced song files so they contain only the song — no DJ talk-over, jingles, sweepers, or splice padding. Runs unattended, long-term, over the whole archive.

## Goals

1. **Never clip song content.** A trimmed file that is missing the first or last second is worse than one with extra audio. Uncertainty always resolves toward keeping more audio.
2. Remove the ~20s splice padding and adjacent non-music audio so files are usable in a music library.
3. Survive long-term, low-supervision operation: throttled CPU use, no network, deterministic re-runs, observable results.
4. Improve over time: a song's trim can be refined later when more evidence (more captures) arrives.

## Non-Goals

- Song identification/recognition (SXM metadata already tells us what aired).
- Removing talk/jingles _inside_ a song (intros with DJ shout-outs stay).
- Sample-exact trims via re-encode. Trims stay lossless stream copy; the AAC frame quantum (~21ms) is inside every margin below.

## Strategy: Two Evidence Tiers

The same song airs repeatedly, and the processor already keeps up to `MAX_DUPLICATE_COUNT = 3` captures per (title, artist) in `songs.db`. Multiple captures of the _same performance_ are the strongest evidence available — they need no model, no training, and produce exact sample offsets.

### Tier 1 — Cross-Capture Consensus Alignment (Primary, No ML)

Two captures of the same performance contain identical audio for the song itself but _different_ adjacent junk (different DJ talk, different padding). Aligning them against each other reveals where the shared content — the song — actually starts and ends.

Algorithm, per duplicate group:

1. Decode each capture's head window (first ~45s) and tail window (last ~45s) to low-rate mono PCM (8–16 kHz, one channel). Windows sized to cover the worst observed padding plus margin.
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
- Live/remix variants of the same title may never align (the metadata dedupes on title+artist, not performance). Detected, not forced.
- DJ talk _during_ the song intro (drowning the music) exists in every capture if it's part of the broadcast mix; consensus cannot remove what the "identical" audio includes. Tier 2 edge classification trims the worst of these, but when talk overlaps music, we keep the music (Goal 1).

### Tier 2 — Single-Capture Boundary Estimation (Fallback; Small Model)

For captures with no usable consensus — singletons today (a song's first airing), groups whose captures won't align, and veto duty over suspicious Tier 1 results — classify audio frames around the expected boundary as music / speech / other, then refine:

1. **Frame classifier**: a small ONNX model scores sliding ~1s windows over the head/tail regions. Candidates evaluated below; the job is only "does this 1s sound like music vs. talking vs. sweeper?", not fine-grained boundaries.
2. **Boundary refinement**: run spectral-flux (onset) detection on the music↔non-music transition zone to pin the boundary to ~10ms, then clamp to a safe margin inside the transition.
3. **Duration sanity check**: SXM metadata gives `cut.duration`. Estimated music span vs. metadata duration beyond a tolerance → distrust the estimate, widen margins, keep audio.

### Best-Capture Selection

Among a duplicate group, once all captures are trimmed, rank and prune: prefer captures whose (trimmed) boundaries have the least adjacent non-music audio and no clipped edges; tie-break on earlier air time. Superseded captures are deleted per the existing duplicate-pruning behavior, but never the only copy of a song.

## Candidate Models for Tier 2 (Research)

| Tool                                    | Size/stack                       | Fit                                                                                                                                                                                                     |
| --------------------------------------- | -------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **YAMNet (ONNX)**                       | ~4MB weights, `onnxruntime`, CPU | 521 AudioSet classes incl. Speech/Music/music-genres; 0.96s frames; per-frame scores suit a head/tail classifier. Preferred: tiny, CPU-fast, no TensorFlow.                                             |
| **inaSpeechSegmenter**                  | TensorFlow (heavy, ~GB env)      | Purpose-built radio/TV segmentation (speech/music/noise; ranked #1 VAD on a French TV/radio benchmark; py3.8–3.13). Best _accuracy pedigree_ but TF is far too heavy as a runtime dep for this project. |
| **silero-vad**                          | ~2MB ONNX                        | Rejected: trained speech-vs-non-speech, known to fire on singing/music → would eat vocal-heavy intros.                                                                                                  |
| **dejavu / chromaprint fingerprinting** | python+mysql/postgres            | Rejected for alignment: Shazam-style fingerprinting solves _identification_, not offset measurement; deps (MySQL) unacceptable. Plain cross-correlation does the job.                                   |
| **Whisper / demucs**                    | GPU-class                        | Rejected: transcription/source-separation is overkill and too slow for unattended bulk passes.                                                                                                          |

Recommendation: **YAMNet via onnxruntime** if Tier 2 is needed at all. Verify in the prototype phase whether plain energy/spectral-flux heuristics alone suffice for the common cases (cold starts after jingles, talk-over detectable as non-music frames) — the model may end up only a tiebreaker.

## Margins (Bias Toward Over-Capture)

- Head/tail margin under confident Tier 1 consensus: **+250ms**.
- Tier 2 (model/heuristic estimate): **+750ms**.
- Duration check fails or correlation is ambiguous: keep current padding (file stays effectively untrimmed, flagged for later refinement).

Stream-copy trimming quantizes to ~21ms AAC frames; all margins dwarf it.

## Integration

- New **`TrimWorker`** (multiprocessing worker, one per channel, spawned alongside the processor) — trim failures must never take down splicing, which stays the critical path.
- Trigger points:
    - on splice (Tier 2 pass);
    - when a new duplicate capture lands (re-run Tier 1 for the group; re-trim files whose bounds change; prune per best-capture selection).
- DB: extend `songs` with trim state (`trim_state`: pending/tier1/tier2/ failed, `trim_start`, `trim_end` relative to file start, `consensus_group`). Migration runs through the existing upgrade machinery.
- Files: trim to a temp file then atomically rename; never modify in place. Originals under `archive/` are untouched, so any trim is reversible by re-splicing.
- Throttle: analyze at most N minutes of audio per worker wakeup; idle otherwise. Alignment work is ~seconds of CPU per song on low-rate PCM.
- CLI: `--smart-trim` / `--no-smart-trim` (default on once stable), with the usual player-only gating alongside `--output-folder`.
- Logging: one INFO line per trimmed file (bounds, tier, margins), DEBUG for correlation details; failures WARN with reason.

## Dependencies

- `numpy` (new direct dep; py3.9-compatible wheels exist for the 1.26/2.0 lines — pin inside the existing freeze the same way other deps are).
- `onnxruntime` + YAMNet weights, **only if** the prototype shows Tier 2 needs a model. Ship the model file via a lazy download pinned by checksum, or vendored into a cache dir like the HLS one. Kept optional: consensus alone works for most of the archive over time.
- Decoding in the prototype uses ffmpeg CLI; migrates to pyav with the planned pyav migration (decode path is isolated behind one function).

## Phased Implementation

1. **Prototype (`sxm-player/.analysis/`)** — no production code changes. Build head/tail cross-correlation over the _current real corpus_ (`output/processed`, plus the known-good and known-bad files tracked in `archiver.md`). Deliverable: per-file proposed bounds + confidence, and a spot-check report for listening. Gate: user listens to a handful and signs off on the bounds.
2. **Tier 2 bake-off (offline)** — run YAMNet ONNX vs. spectral-flux-only on the same corpus; measure how often each correctly marks the boundary on the known-bad examples. Pick the lightest thing that works.
3. **Integration** — `TrimWorker`, DB columns + migration, re-trim on duplicate arrival, best-capture pruning, CLI flags, logging, tests (synthetic corpus: generated tones/noise/talk-shaped bursts with known ground-truth bounds; correlation math unit-tested directly).
4. **Soak** — a long stress run alongside the user's normal archiving; review trimmed bounds in bulk stats before defaulting the feature on.

## Risks / Open Questions

- **Beat-mixed channels** (dance formats crossfade tracks): the true "song start" is a mix, not an edge. Consensus still yields a _consistent_ trim across captures; document that trimmed files on mixed channels keep the crossfade tail rather than cutting it.
- **Talk-over baked into every capture**: kept (Goal 1). If this annoys in practice, a future feature flag can mark such files instead.
- **Different performances sharing a title**: alignment refuses (flat peak), falls back safely.
- **CPU budget while recording 9+ channels**: prototype measures real cost; worker stays throttled and skip-clean when the box is busy.
- Open: exact margin values, and whether Tier 2 needs the model at all — both decided by prototype data, not assumed.
