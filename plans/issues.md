# Known Issues

Working list of open issues. Items are removed once fixed; the fix history lives in the commit log and `HISTORY.md` releases.

## Open

### 1. [High] XTRA stream anchor oscillates, rebasing the archive chunk grid every second pass

- **Where:** `src/sxm/player/workers/archiver.py:297` (`ArchiveWorker._chunk_plan`) fed by `src/sxm/player/handlers.py:430-457` (`handle_update_stream_anchor_event`), anchored from `src/sxm/api/client.py:475-497` (`SXMClientAsync.segment_air_time`) / `src/sxm/api/xtra.py` (`XtraPlaybackState.epoch_wall`, `segment_starts`), delivery gate `src/sxm/player/workers/server.py:346-378` (`ServerWorker._on_segment_air`).
- **Problem:** the archiver repeatedly warns `stream anchor moved by Ns, rebasing chunk names onto the corrected grid`, only on XTRA channels. Rebasing renames the chunk grid onto the new anchor, so the next pass re-splices the whole archive under the new names while the superseded chunks are left to age out (duplicate/misaligned archive chunks; also triggers `found a gap in the archive` / `archive ends before …` skips).
- **Evidence (`player.log`, 2026-12-18, UTC):** 15 rebase warnings on 6 of the 10 XTRA channels, none on the 6 linear channels. Each occurs as a pair one archiver pass (10 min) apart with a near-identical drift, i.e. the anchor jumps by ~N, the grid rebases, then next pass it jumps back by ~N:

    | Channel           | Pass 1 (drift)     | Pass 2 (+10 min, drift)                   |
    | ----------------- | ------------------ | ----------------------------------------- |
    | octane-just-music | 21:41:10 — 163.4s  | 21:51:11 — 161.2s                         |
    | octane-just-music | 23:30:28 — 2434.0s | 23:40:29 — 2437.5s                        |
    | octane-workout    | 21:51:13 — 441.7s  | 22:01:13 — 416.0s (then 22:45:12 — 25.8s) |
    | turbo-top-100     | 21:51:14 — 557.4s  | 22:01:14 — 554.7s                         |
    | turbo-party       | 23:10:32 — 869.1s  | 23:20:32 — 870.1s                         |
    | turbo-workout     | 23:10:33 — 730.9s  | 23:20:33 — 735.2s                         |
    | octane-top-hits   | 23:50:26 — 1675.5s | 00:00:28 — 1671.9s                        |

    Drift of up to ~40 minutes is not jitter (`CHUNK_REBASE_TOLERANCE` is 15s). Anchor broadcasts (`UPDATE_STREAM_ANCHOR`) reach the archiver frequently (e.g. `octane-just-music` gets 6 between 21:25 and 21:41, including a pair 88 ms apart at 21:42:05), but the rebase only fires when the next archiver pass runs.

- **Notes / likely cause (unconfirmed):** a single `XtraPlaybackState` cannot jump — `epoch_wall` is set once (`xtra.py:251-255`) and `segment_starts[path]` is fixed on append (`xtra.py:137-142`), so the jump points at either a second state/epoch pair for the same channel, a stale `_playlist_cache` serve in `ChannelsRequestHandler._get_playlist`, or the first-match scan across all `_xtra_states` in `segment_air_time` (`client.py:492-497`).
- **Fix:** instrument first — debug-log `(radio_epoch, measure_mono, spawn, phi)` when the anchor handler runs (`handlers.py:444-457`) and old/new plan in `_chunk_plan` — and add a test driving `XtraPlaybackState` + `segment_air_time` over simulated rotations. Fix once the source of the toggling anchor is identified.
