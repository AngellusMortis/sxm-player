# Archiving Options Plan

Give the archive pipeline explicit controls over what gets spliced, so a run can record songs only, shows only, or neither — and so show splicing can be narrowed to a specific set of shows. Today every `ProcessorWorker` splices both `state.live.song_cuts` and `state.live.episode_markers` on every pass, with no way to turn either off.

## Goals

1. **Song/show toggles** on the player CLI (cyclopts `OPTION_*` in `src/sxm/player/cli.py`, following the existing `OPTION_PRECACHE` / `OPTION_FORMAT` pattern) plus matching `SXM_*` env vars, covering all four combinations: both (default), neither, songs only, shows only.
2. **Show allow/deny lists** matched on show title (`XMEpisodeMarker.episode.show.title`, the `XMShow.title` on `src/sxm/models.py`): an allow list splices only shows whose title matches; a deny list splices all shows except those whose title matches. The two are mutually exclusive — setting both is a usage error.
3. **Backwards compatible**: no flags set means exactly today's behavior (both enabled, no filtering).
4. **Filtered-out shows are skipped, not retried**: a show excluded by the list is not re-spliced (and not re-warned) on every 10-minute pass, and its `DBEpisode` row is never written.

## Non-Goals

- Filtering songs by title/artist/album (only shows get a list; songs get a toggle only).
- Filtering by channel, guid, or episode title (only the show's title is matched).
- Changing what the `ArchiveWorker` records: it still records every channel's continuous stream, and `_pending_show_windows` still keeps chunks alive for unprocessed shows. Filtering happens in the processor only.
- A config file: options are CLI/env only, like every other player option.
- Pruning already-spliced files or `DBEpisode` rows when a filter changes (filters only affect future splices; a future `--prune` story can own that).

## Design

### Song/Show Toggles

Two independent cyclopts booleans on `main` (and only `main` — `server` has no archiver, so it takes neither):

- `OPTION_ARCHIVE_SONGS` — `--archive-songs` / `--no-archive-songs`, env `SXM_ARCHIVE_SONGS`, default `True`.
- `OPTION_ARCHIVE_SHOWS` — `--archive-shows` / `--no-archive-shows`, env `SXM_ARCHIVE_SHOWS`, default `True`.

Cyclopts already provides the `negative_alias` convention used by `OPTION_PRECACHE` (`-n`), so `--no-archive-songs` and `--no-archive-shows` come free; follow its shape for the explicit pair (name the negative alias after the positive flag rather than a single letter).

Thread them through `_supervise` → `event_loop(**locals())` → `handle_hls_stream_started_event` / `_spawn_scoped_pipeline`, which pass them positionally into `runner.create_worker(ProcessorWorker, ...)` as `archive_songs` / `archive_shows` keyword arguments — the same way `audio_format` already flows. `ProcessorWorker.__init__` stores them, and `loop()` gates the two `_process_cuts` calls:

```python
if self.archive_songs:
    processed_songs = self._process_cuts(archives, self._state.live.song_cuts)
if self.archive_shows:
    processed_shows = self._process_cuts(archives, self._state.live.episode_markers)
```

When both are off, `loop()` returns after the early `self._channel` / `self._state.live` guards — no archive scan, no splice attempts. The worker still spawns (it is part of the per-channel pipeline started by the handlers); it just idles, which keeps `_spawn_scoped_pipeline` and `handle_hls_stream_started_event` single-path. (Alternative considered: skip spawning `ProcessorWorker` entirely when both are off. Rejected: the archiver's `_pending_show_windows` retention depends on `DBEpisode` rows the processor writes, and a processor-less path would need a second spawn decision in two handler sites for no runtime saving — the idle loop is ~free.)

### Show Allow/Deny Lists

Two repeatable cyclopts list options on `main`:

- `OPTION_ARCHIVE_SHOW_ALLOWLIST` — `--archive-show-allowlist TITLE` (repeatable), env `SXM_ARCHIVE_SHOW_ALLOWLIST`.
- `OPTION_ARCHIVE_SHOW_DENYLIST` — `--archive-show-denylist TITLE` (repeatable), env `SXM_ARCHIVE_SHOW_DENYLIST`.

Follow the existing repeatable-option precedent in this CLI (e.g. `--channel-id` on the player-class options). Env values are comma-separated; cyclopts' list handling should accept repeated flags and a comma-split env value the same way the existing list-typed options do — verify against the current cyclopts version in the lockfile, since env parsing for lists is version-sensitive.

**Matching rule**: exact match on the show title, case-insensitive (titles come from SXM and users type them from memory; case-fold both sides). Match against `XMEpisodeMarker.episode.show.title` — not `episode.title`, which is the episode name, not the show name. A list entry matches if the folded title equals the folded entry exactly (no globbing, no substring; a future "pattern" flag can relax this).

**Mutual exclusivity**: both lists non-empty → usage error before any worker spawns (raise `cyclopts.CycloptsError`, same as `_parse_stream_reset_time`). The check lives in `main`, next to `_prompt_credentials`, so `event_loop` never sees both.

**Semantics**:

- Allow list set (non-empty): a show splices only if its title matches an entry. A non-matching show is skipped.
- Deny list set (non-empty): a show splices only if its title matches no entry.
- Neither set: all shows splice (today's behavior).

**Where filtering applies**: in `ProcessorWorker._process_cuts`, before the `DBEpisode` lookup / `_process_cut` call, for `XMEpisodeMarker` cuts only — the song branch (`XMCutMarker` / `XMSong`) never consults the lists. The lists are passed into `__init__` as `show_allowlist` / `show_denylist` (frozensets of case-folded titles, built once in `main` so the worker does no re-normalization per pass).

**Skipped vs. retried**: a filtered show is skipped silently at DEBUG (one line per pass, not a warning) and — importantly — it is not recorded as a splice failure, so the 10-minute pass just moves on. The show's `DBEpisode` row is never written, so `_pending_show_windows` still protects its chunks until 24h retention; that is acceptable because filtering is meant to be a steady state, not a temporary one. Document that in the plan's Risks section.

## Files to Touch

- `src/sxm/player/cli.py` — four new `OPTION_*` constants; `main` gains the four parameters, mutual-exclusion check, and forwards them through `_supervise` → `event_loop` kwargs. `server` unchanged.
- `src/sxm/player/handlers.py` — `_spawn_scoped_pipeline` and `handle_hls_stream_started_event` forward `archive_songs` / `archive_shows` / `show_allowlist` / `show_denylist` into both `ProcessorWorker` spawns.
- `src/sxm/player/workers/processor.py` — `__init__` takes the four parameters; `loop()` gates the two `_process_cuts` calls; `_process_cuts` skips non-matching `XMEpisodeMarker` cuts.
- `docs/player/usage.md` — new "Archiving Options" subsection under "Archiving and Processing" with the four flags and env vars.
- `docs/player/architecture/processor-worker.md` — inputs/outputs: the four parameters and the skip behavior.
- Tests (see below).

## Tests

All runs go through `./.bin/test.sh`, plus `ruff check .`, `ruff format --check .`, `ty check --error-on-warning`. Suite style: module-level `test_<what>[_<case>]`, annotated, `-> None`, one-line docstrings, `<name>_fixture`.

- `tests/player/test_cli.py` (or the existing player CLI test module — confirm) — `main` accepts each flag, env var beats default, flag beats env, both lists set → `CycloptsError`.
- `tests/player/test_processor.py` (or the existing processor test module — confirm) — with a fake `state.live` and a fake `db`:
    - `archive_songs=False` → `song_cuts` never processed, `episode_markers` still are; and the reverse.
    - both off → neither `_process_cuts` runs (assert no splice attempt).
    - allow list: only matching show titles splice; non-matching shows produce no `DBEpisode` row.
    - deny list: matching show titles skipped, others splice.
    - case-insensitivity: `"The Daily Show"` entry matches `"the daily show"` marker.
    - song cuts are unaffected by show lists (a `XMSong` splices even when a show list is set).
- One end-to-end-ish test through `handle_hls_stream_started_event` (or `_spawn_scoped_pipeline`) asserting the four values reach `create_worker` — the same threading `audio_format` already gets.

## Phased Implementation

1. **Toggles**: `OPTION_ARCHIVE_SONGS` / `OPTION_ARCHIVE_SHOWS` on `main`, threaded through `_supervise` / `event_loop` / handlers into `ProcessorWorker`, gated in `loop()`. Tests for the four combinations.
2. **Lists**: `OPTION_ARCHIVE_SHOW_ALLOWLIST` / `OPTION_ARCHIVE_SHOW_DENYLIST`, mutual-exclusion check in `main`, filtering in `_process_cuts` on `XMEpisodeMarker`. Tests for allow, deny, case-folding, song immunity.
3. **Docs**: `docs/player/usage.md` + `docs/player/architecture/processor-worker.md`, full lint/test pass.

## Risks / Open Questions

- **Env list parsing**: cyclopts' handling of comma-separated env values for a repeatable list option is version-sensitive; if the lockfile's cyclopts splits on whitespace only, env parsing needs a converter (like `OPTION_QUALITY`'s) — decide in phase 2.
- **Filtered shows and retention**: a filtered show's chunks stay alive only until the 24h retention window (`_pending_show_windows` keeps them while the show is unspliced, but only up to 24h after the chunk was written). If a user toggles a show back on after 24h, its earlier chunks are gone and the splice fails as head-less — same as today for any show the processor missed. Acceptable; document it.
- **Show title stability**: SXM renames shows occasionally; a case-insensitive exact match means a rename silently stops splicing until the list is updated. DEBUG logging of skips makes this visible.
- **Name choice**: `--archive-songs` / `--archive-shows` vs. a single `--archive-mode {both,songs,shows,none}`. The two independent booleans were picked because they compose with the allow/deny lists and match the existing per-option cyclopts style; a mode enum would be one option but couples the two toggles. Settle in phase 1 if `--no-archive-songs --no-archive-shows` feels clunky in `--help`.
