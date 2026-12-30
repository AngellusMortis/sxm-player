# Metadata Database Plan

Pick a metadata backend, build a pluggable interface over it, and write the resolved metadata to the files the player records. The player currently has only `title`, `artist` and `album` strings from SXM (`src/sxm/models.py` `XMSong`, `src/sxm/player/models.py` `Song`/`DBSong`) — no ISRC, track number, or recording ID — so tagging needs an external title+artist string lookup, with a manual fallback for content the lookup cannot resolve.

Research date: 2026-12-29. Sources: official APIs, GitHub repos. Confidence is marked where a primary source was a JS shell or otherwise unverified.

## Goals

1. **Deezer as the metadata backend choice** (see Research below), with the interface kept pluggable so another API client (MusicBrainz, Spotify, …) can be dropped in later.
2. **A single interface** that fetches metadata (search + match scoring + ISRC/track-number resolution) and returns a normalized result, independent of which backend produced it.
3. **Write metadata to a file on disk** for all supported file formats in this repo: `m4a`, `aac` and `mp3` (`AudioFormat` in `src/sxm/player/utils.py`).
4. **Manual metadata** can be passed in, so content that misses in the backend (or where the lookup is wrong) falls back to the metadata provided by the live stream (title/artist/album from `XMSong`) or to user-supplied values.

Nothing will USE the client yet in this plan — the goal is just to _make_ it (interface + Deezer backend + tag writer + manual input), not wire it into the processor. A separate follow-up plan will wire it in.

## Non-Goals

- Audio fingerprinting (AcoustID covers it; see Research).
- Show/episode metadata — this is about songs only.
- Changing the splice path itself: tagging runs after `splice_file`/`splice_files` (`src/sxm/player/utils.py`) produce the final file.
- A GUI.
- Wiring the client into `ProcessorWorker` or the CLI — that is a follow-up plan.

## Research

### Deezer (Chosen Backend)

- Access: **keyless** — `api.deezer.com/search/track` works with no key (verified live). OAuth 2.0 token only for user endpoints. Free-tier quota/rate limits unverified.
- Python: [`browniebroke/deezer-python`](https://github.com/browniebroke/deezer-python) v8.0.0 (Nov 2026), maintained. No official SDK.
- Coverage: label/distributor-supplied catalog; new releases appear fast when pushed (unverified). Fringe/indie only if on Deezer.
- Accuracy: returns `isrc`, `track_position`, `disk_number`, `duration`. Default 25 results/page. No release groups. `strict` mode + advanced `artist:"..." album:"..."` syntax for disambiguation.
- Ease: ~4 lines to search and read `isrc`/`track_position`/`disk_number`.
- Cost: free; paid plans unverified.
- Verified live 2026-12-29: Ninth Key — 7 singles found, all one-track releases (2023–2026).

### MusicBrainz (+ Picard)

- Access: no API key, no auth for search; `User-Agent` required. Rate limit 1 req/sec per IP (503 on breach), 300 req/sec global.
- Python client: no official SDK. [`python-musicbrainzngs`](https://github.com/alastair/python-musicbrainzngs) last tag v0.7.1, last commit 2022-01-16 — effectively stale. [Picard](https://github.com/metabrainz/picard) (release-3.0.6, Dec 2026) is actively maintained but is a GUI app, not a library.
- Coverage: community-curated by thousands of editors; strongest for indie/classical/non-English and the long tail. New releases appear only when an editor adds them — hours to months, no ingestion feed. Paid Live Data Feed exists.
- Accuracy: Lucene search, ISRC via `inc=isrcs`, release groups, track numbers, media positions. Disambiguation strong, but string search is fuzzy and needs manual scoring.
- Ease: ~15 lines with musicbrainzngs. Unlimited queries at 1 req/sec, no quota.
- Cost: free forever. Paid Live Data Feed / commercial hosting prices unverified.
- Reliability: nonprofit (MetaBrainz Foundation); breaking changes announced on the blog (digest-auth removal Aug 2027). No public uptime SLA.
- Verified live 2026-12-29: Ninth Key — only 5 of 7 singles found (`GOOD THINGS` and `HELLO LØNELINESS` missing entirely, years after release); entries lack release type, country and label. The API also spent most of the session returning "web server is currently busy".

### Discogs

- Access: free Discogs account; user token or OAuth 1.0a. Rate limit 60 req/min.
- Python client: [`joalla/discogs_client`](https://github.com/joalla/discogs_client) v2.11 (Dec 2026) — actively maintained (the original was deprecated June 2020).
- Coverage: community-curated, physical-media centric (vinyl/CD/cassette). Excellent for reissues, underground, non-English physical releases; **weak for new digital-only/streaming-first releases** (many never get an entry). New releases appear days to weeks after a collector submits them.
- Accuracy: artist/release/track/barcode/catno search; master/release/tracklists with position and duration. **No ISRC field** — barcodes (EAN/UPC) only. No release-group concept.
- Ease: ~5 lines. Free, no published paid tier for the database API.

### Spotify

- Access: OAuth 2.0 Client Credentials (app-only). Free Client ID/Secret. Personal tier (new apps default): free, non-commercial, owner + up to 5 users, requires Premium. Quotas are account-level and unpublished; rate limits return 429 + `Retry-After`.
- Python client: [`spotipy`](https://github.com/spotipy-dev/spotipy) 2.26.1 (Dec 2026) — actively maintained.
- Coverage: label/distributor-fed; new releases appear at release time (often early). Excellent for mainstream/new; **weak for fringe/self-released** unless distributed via Spotify ingestion partners (DistroKid, TuneCore, …).
- Accuracy: `external_ids.isrc`, `track_number`, `disc_number`, album `release_date`. Search `limit` 1–10, `offset` + `limit` ≤ 1000. Decent popularity-ranked disambiguation; duplicate/regional editions common.
- Ease: ~6 lines. Business tier price unpublished (quote-based).
- Ruled out: SXM is North America only (US + CA), and Spotify structurally misses direct-to-radio/unsigned bands and singles that never hit its label/distributor pipeline.

### Gracenote

- Access: Client ID from `developer.gracenote.com`, then `pygn.register(clientID)` → `userID`. No free tier, quota, or rate-limit info found — enterprise, "contact sales".
- Python: no official SDK. Unofficial [`cweichen/pygn`](https://github.com/cweichen/pygn) — single file, last commit 2018-11-20.
- Coverage: marketing claims 100M+ tracks, 70 languages; new/fringe speed and curation unverified.
- Accuracy: reputation best-in-class, unverified here. Returns track number, `album_gnid`/`track_gnid`, genre/mood/era descriptors — **no ISRC field**.
- Verdict: best data, worst Python story. Needs its own client written from scratch.

### AcoustID (+ ChromaPrint)

- Access: application key on every request; user key required for submissions and lookups from 1 Jan 2027. ~3 req/sec/user.
- Python: [`beetbox/pyacoustid`](https://github.com/beetbox/pyacoustid) v1.3.1 (Apr 2026), maintained. Needs the [Chromaprint](https://github.com/acoustid/chromaprint) lib or `fpcalc` binary.
- Coverage: 95.6M fingerprints, 77.4M AcoustIDs, 22.7M MusicBrainz recordings. Crowd-sourced via MusicBrainz — new/fringe releases appear only once someone fingerprints them.
- Accuracy: not string search — audio fingerprint matching, near-identical audio only. Returns MusicBrainz recording/releasegroup data and ISRCs via `meta=isrcs`. Disambiguation excellent when present, zero when absent.
- Cost: free unlimited (3 req/s); paid plans €50/mo for 1M searches, €100/mo for 15M, €500/mo for 150M.
- Verdict: best if you have audio files; wrong tool for pure title+artist string search.

### Tidal

- Access: official API requires a token (`api.tidal.com/v2/search` → 400 unauthenticated). Auth details, quota, pricing unverified — `developer.tidal.com` returns no text.
- Python: [`EbbLabs/python-tidal`](https://github.com/EbbLabs/python-tidal) v0.9.0 (Dec 2026), maintained. `Session.search(...)`, `get_tracks_by_isrc()`, `Track` parses `isrc`, `track_num`, `volume_num`. OAuth via `login_oauth()`.
- Coverage: label-supplied; fast for new releases (unverified). Fringe only if on Tidal.
- Verdict: solid client, but official API facts and pricing are unverified.

### Head-to-Head

| Criterion              | MusicBrainz           | Discogs           | Spotify           | Deezer            | AcoustID           |
| ---------------------- | --------------------- | ----------------- | ----------------- | ----------------- | ------------------ |
| New releases appear    | Hours–months (editor) | Days–weeks        | At release        | Fast (unverified) | On fingerprinting  |
| Fringe / self-released | **Strongest**         | Physical only     | Weak              | If on Deezer      | If fingerprinted   |
| Non-English            | Strong                | Strong (physical) | Good              | Good              | Via MB             |
| ISRC                   | ✅                    | ❌                | ✅                | ✅                | ✅                 |
| Track number           | ✅                    | ✅                | ✅                | ✅                | Via MB             |
| Release groups         | ✅                    | ❌                | ❌                | ❌                | ✅                 |
| Free tier              | Unlimited @1 req/s    | 60 req/min        | Personal, 5 users | Keyless           | Unlimited @3 req/s |
| Python client          | Stale (2022)          | Active            | Active            | Active            | Active             |
| Auth friction          | None                  | Token             | OAuth             | None              | App key            |

Gracenote and Tidal are dropped: Gracenote's Python story is dead (2018) and its free tier is unverified; Tidal's official API auth/quota/pricing could not be verified.

**Decision: Deezer.** Keyless, free, ISRC + track numbers, maintained client, and it found 7/7 Ninth Key singles where MusicBrainz found 5/7. MusicBrainz stays the obvious second backend to plug into the interface later for the fringe tail Deezer structurally misses.

Biggest unverified gaps: Deezer free-tier quota/rate limits, Tidal official API auth/quota/pricing, Gracenote free tier/quota/ISRC, and all four on new/fringe coverage speed.

## Design

### Interface: `sxm.api.metadata`

A new `src/sxm/api/metadata/` package (the `sxm.api` layer already owns client/catalog/playback concerns):

- `base.py` — the interface. A `MetadataClient` protocol (or ABC) with one method:

    ```python
    def search(
        self, *, title: str, artist: str, album: Optional[str] = None
    ) -> List[TrackMetadata]: ...
    ```

    Implementations return a `List[TrackMetadata]`; the caller picks the best match (or `None` on a miss). No backend-specific types leak past this boundary.

- `models.py` — normalized pydantic models: `TrackMetadata` with `title`, `artist`, `album: Optional[str]`, `isrc: Optional[str]`, `track_number: Optional[int]`, `disc_number: Optional[int]`, `duration: Optional[timedelta]`, `release_date: Optional[date]`, `source: str` (backend name, e.g. `"deezer"`). This mirrors the repo's `models.py` pydantic style.

- `deezer.py` — the only backend in this plan. Wraps [`deezer-python`](https://github.com/browniebroke/deezer-python) (`deezer.Client()`, keyless): `client.search(query, artist=, album=, track=, strict=True)` → map each `Track` to `TrackMetadata` (`isrc`, `track_position` → `track_number`, `disk_number` → `disc_number`, `duration` seconds → `timedelta`). Add `deezer-python` to `pyproject.toml` dependencies (the package is frozen; this is the one new dependency).

- `manual.py` — a `ManualClient` implementing the same interface, backed by a caller-supplied mapping (e.g. `Dict[Tuple[str, str], TrackMetadata]` keyed by `(title, artist)`) or a single pre-resolved `TrackMetadata`. It is the fallback backend: a miss in Deezer, or a wrong Deezer match, is resolved by a manual entry, or by a `TrackMetadata` built directly from the live-stream `XMSong` (title/artist/album only, other fields `None`).

A second backend (MusicBrainz) would be a new module implementing the same protocol — no changes to callers.

### Tag Writer: `sxm.api.metadata.writer`

- `write_tags(path: Path, metadata: TrackMetadata) -> None` — dispatch on the file's extension (`.m4a`, `.aac`, `.mp3`) and write the tags that apply:

    | Field        | m4a (MP4/ISO 14496-12) | aac (ADTS) | mp3 (ID3v2)            |
    | ------------ | ---------------------- | ---------- | ---------------------- |
    | title        | `©nam`                 | —          | `TIT2`                 |
    | artist       | `©ART`                 | —          | `TPE1`                 |
    | album        | `©alb`                 | —          | `TALB`                 |
    | track number | `trkn`                 | —          | `TRCK`                 |
    | disc number  | `disk`                 | —          | `TPOS`                 |
    | ISRC         | `©isrc`                | —          | `TSRC`                 |
    | duration     | —                      | —          | — (derived from audio) |

    ADTS `.aac` has no in-band tag container, so `write_tags` on an `.aac` file is a no-op for tags (the file is only ever an intermediate stream buffer — see `AudioFormat.stream_ext` in `src/sxm/player/utils.py`); the tag writer is exercised on the final `.m4a`/`.mp3` outputs.

- Use `mutagen` (add to `pyproject.toml` dependencies) — `mutagen.File` handles MP4 and ID3v2; it does not handle ADTS, which is why `.aac` is a no-op.

- `None` fields are skipped, never written as empty strings. Writing preserves any existing tags not set by this call.

### Entry Point

A single helper that composes the pieces:

```python
def resolve_and_tag(
    path: Path,
    *,
    title: str,
    artist: str,
    album: Optional[str] = None,
    client: MetadataClient,
    manual: Optional[TrackMetadata] = None,
) -> Optional[TrackMetadata]: ...
```

1. Try `client.search(title=, artist=, album=)`; take the best-scoring match (simple score: exact title + artist match, then album, then duration closeness — keep it simple in this plan).
2. If no match (or `manual` is given), fall back to `manual`, or to a `TrackMetadata` built from the live-stream fields (`title`, `artist`, `album`, everything else `None`).
3. Call `write_tags(path, resolved)` and return the resolved metadata.

## Testing

- `tests/test_metadata.py`: fake Deezer client responses (recorded JSON fixtures) → `TrackMetadata` mapping, including missing ISRC/track-number fields. `ManualClient` hit/miss. Match scoring picks the exact title+artist+album over a fuzzy one.
- `tests/test_metadata_writer.py`: write tags to real `.m4a` and `.mp3` files (generate tiny fixtures with PyAV/`av`, as the repo already uses `av`) and read them back with `mutagen`; `.aac` is a no-op and does not corrupt the file. `None` fields are not written.
- No live Deezer calls in the suite (consistent with the repo's `--no-sxm-creds` live-test split).

## Follow-Up

Wire `resolve_and_tag` into `ProcessorWorker._splice_cut` (`src/sxm/player/workers/processor.py`) after `splice_file`/`splice_files`, using the cut's `XMSong` fields as the lookup and live-stream fallback. That is a separate plan.
