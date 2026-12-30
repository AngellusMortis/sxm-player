# Show Processing Plan

Promote spliced shows to pristine copies downloaded from the Shows API. Splices are raw and cut by air time; the on-demand episode is the complete, untampered recording. A periodic task replaces each raw splice with its pristine copy, tags it, and retires the splice.

## Goals

1. **Pristine copies.** Every spliced show that still exists on the Shows API ends up as a full on-demand download, not a splice.
2. **Status lifecycle.** `DBEpisode.status`: `raw` (spliced, not yet processed), `processed` (pristine copy on disk), `expired` (older than a week, no longer on the Shows API — never retried).
3. **One copy only.** Going forward, a show whose episode already has a `processed` copy is never spliced again.
4. **Runs unattended.** Every 6 hours, throttled, idempotent, safe to re-run after a crash.

## Non-Goals

- Song processing (that is `plans/smart-trim.md`).
- Changing the splice path itself: `ProcessorWorker._splice_cut` and `embed_xm_cut` stay as they are.
- A GUI, or a CLI to run the task manually (a `sxm db` command may follow once the worker exists).

## Depends On

- `plans/raw-property.md` — `DBEpisode.raw` column and the `raw/` layout. This plan supersedes the `raw` boolean for shows with `status`; the `raw` column itself is dropped once this plan lands (or kept as a migration stepping stone — decide in implementation).

## Design

### The `status` Column

Add to `DBEpisode` in `src/sxm/player/models.py`:

```python
status = Column(String, nullable=False, server_default="raw")
```

`server_default` matters: `_add_missing_columns` (`src/sxm/player/db.py`) only adds a non-null column when it has a server default, and existing rows read back as `raw` immediately. The `Episode` pydantic model gains `status: str = "raw"` so `from_attributes=True` maps it and existing call sites stay source-compatible.

`ProcessorWorker._db_item_for_cut` sets `status="raw"` explicitly on `DBEpisode(...)`. The processor's `XMEpisodeMarker` branch only creates rows; it never touches `status` afterwards.

### The Task: `ShowWorker`

New `src/sxm/player/workers/show.py`, a `LoopedWorker` (spawned via `runner.create_worker`, like `ProcessorWorker`) with a 6-hour loop interval. One worker per output folder, not per channel — the task is a DB scan, not a stream.

Each wakeup:

1. Query `DBEpisode` rows with `status = "raw"`, ordered by `air_time` ascending (oldest first — they expire soonest).
2. For each row, process it (below). One row's failure never stops the run.
3. Sleep 6 hours.

Per-row processing:

1. **Age check.** If `air_time` is more than a week old (`now - air_time > 7 days`), mark `status = "expired"` and skip — do not query the API. The raw splice stays on disk (only `processed` rows delete theirs).
2. **Search the Shows API.** Use `sxm.api.shows.search(session, query, episodes_only=True)` with the row's title (fall back to the show name), then match by episode guid. The `DBEpisode.guid` is the cut guid from the live timeline, not necessarily the episode id — so match on show + title + air date, and if the guid does not match any search result, use the `XMEpisodeMarker`'s `episode.guid` (the `XMEpisode.guid` from `XMEpisode.from_dict`, which is the API `id`) when available.
3. **Download the pristine copy.** Reuse the CLI episode download: `sxm.api.episode.get_playlist` → fetch segments via `get_segment` → write to the Plex date-based path (below). No UUID in the path. The extension follows the stream format: `.m4a` for `AudioFormat.M4A`, `.mp3` for `AudioFormat.MP3` — the download's container, not the splice's.
4. **Tag it.** Best attempt: fetch metadata from the Shows API (`sxm.api.shows.get_episode_page`) and write it into the file with `mutagen` — `TIT2`/`©nam` (episode title), `TPE1`/`©ART` (show name), `TALB`/`©alb` (show name), `TCOM`/`©wrt` (show description if any). If the Shows API metadata is missing, fall back to the `XMCut` metadata embedded in the raw file (`read_xm_cut`) — title, show, air time — so the pristine file always has tags. Keep `embed_xm_cut`'s custom `sxm:xm-cut` tag untouched — the pristine file carries both the standard tags and the embedded cut.
5. **Promote.** Update the row: `file_path` to the new storage key (relative to `processed/`, resolved via `get_processed_storage_backend()`), `status = "processed"`, `raw = False` if the column is kept. Then delete the old raw file through the backend (`delete(key)`, ignore missing).

### Plex Date-Based Naming

Plex has no podcast/audio-show type, so use its **Date-Based Television Shows** layout — the closest match. Episodes are date-based, not season/episode-numbered, and the file is named `ShowName - YYYY-MM-DD - Optional_Info.ext`:

```text
{output}/processed/shows/
   {channel}/
      {show_name}/
         {YYYY}/
            {show_name} - {YYYY-MM-DD} - {episode_name}.{ext}
```

- One `{YYYY}/` folder per air year under the show (date-based shows have no seasons; episodes are grouped by the year they aired).
- The date is the episode's air date (the row's `air_time`, `YYYY-MM-DD`), not the download date.
- `Optional_Info` is the name of the episode (the episode title, `episode_name` above) — never the show name or a UUID. Omit it when the episode has no title — `ShowName - YYYY-MM-DD.ext`.
- No UUID anywhere in the path. Sanitize with the existing `_path_filter`.
- The `{channel}` segment is kept from the raw layout so the same show on two channels does not collide.

A row still `raw` and younger than a week but not found in search stays `raw` — retry next wakeup. Search failures (network, `None` response) leave the row `raw`; they are not `expired`.

### Going Forward: Skip Processed Duplicates

In `ProcessorWorker._process_cuts`, in the `XMEpisodeMarker` branch, before splicing, query for a `DBEpisode` with `status = "processed"` and the same `guid` (the cut guid) — and, when the cut's `episode.guid` differs, also query by `show` + `title` + `air_time`. On a hit, skip the splice entirely: no file, no row, no `MAX_DUPLICATE_COUNT` accounting. Only one good copy is needed.

## Integration

- `ShowWorker` spawned from `runner.create_worker` alongside `ProcessorWorker`, gated on the resolved output folder (`SXM_DATA_DIR/files` by default; `--output-folder` only migrates then halts).
- `sxm.api.shows.search` and `sxm.api.episode.get_playlist`/`get_segment` are async; the worker runs them via `asyncio.run` (the worker is a sync `LoopedWorker` — check how `ProcessorWorker` drives its async client, and mirror it).
- Logging: one INFO line per processed/expired row (guid, status, path), DEBUG for search details; failures WARN with reason.

## Phased Implementation

1. **Schema + skip** — `status` column, `Episode.status`, `_db_item_for_cut` default, `_process_cuts` skip. Tests: `tests/player/test_models.py` (default), `tests/player/test_processor.py` (skip when a `processed` row exists).
2. **Worker** — `ShowWorker` loop, search, download, tag, promote, delete. Tests: `tests/player/test_workers.py` with a fake Shows API session and fake segment fetcher; age → `expired`, found → `processed` + old file deleted, not found → stays `raw`.
3. **Docs** — `docs/player/architecture/show-worker.md` (new worker page, mermaid flow), `docs/player/usage.md` tree gains `processed/shows/`; full lint/test pass.

## Risks / Open Questions

- **Guid identity.** `DBEpisode.guid` is the cut guid; the Shows API episode id is `XMEpisode.guid`. If they differ, the skip check and search match must use both. Verify against a real `XMEpisodeMarker` payload in the test fixtures.
- **Search is fuzzy.** `search` returns raw JSON; the match must tolerate title punctuation differences and duplicate episodes. Decide the match key in implementation (show + title + air date is the safest).
- **Download container.** On-demand episodes ship as `.m4a`/`.mp3` segments; if the playlist is ADTS `.aac`, the pristine file needs a remux to `.m4a` (PyAV, as `AvRecorder` does) before `write_tags` can tag it — verify against a live episode.
- **6-hour window vs. expiry.** A row ages out at 7 days; a run every 6 hours leaves up to 6 hours of slack. If the API purges at exactly 7 days, the last run may miss — the `expired` mark is the safety net, not a bug.
- **Two workers, one DB.** `ShowWorker` and `ProcessorWorker` both open `songs.db`. SQLite handles concurrent reads fine; writes are short. `init_db` in both is idempotent, so no migration race.
