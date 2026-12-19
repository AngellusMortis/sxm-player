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

### 2. [High] Shutdown wedges: HLS workers ignore SIGTERM and the runner hangs

- **Where:** `src/sxm/player/workers/base.py:143-168` (`EventedWorker.run`), `src/sxm/player/runner.py:183-211` (`Worker.full_stop` / `terminate`), `src/sxm/player/signals.py`, `src/sxm/player/queue.py`.
- **Problem:** on a Ctrl-C during startup all 16 `hls_*` workers log `ffmpeg stopping` and then never finish, ignoring SIGTERM; the runner SIGKILLs one worker and then hangs after starting to terminate the next, leaving the process wedged until killed manually.
- **Evidence (`player.log`, 2026-12-18, UTC):** all 16 `hls_*` workers logged `ffmpeg stopping` at 19:59:22.646–.664; none ever logged the 3s `did not stop gracefully` warning or `stopped successfully`. Runner: `Terminating: hls_octane` 19:59:26.079 → `hls_octane ignored SIGTERM, escalating to SIGKILL` 19:59:35.087 (survived 3 × SIGTERM) → `Terminating: hls_siriusxm-turbo` 19:59:35.108 → silence until the next manual start at 21:09:49 (70-minute wedge). Contrast run 1's already-clean shutdown: 19:59:02.74 → 19:59:03.92, all `Process X stopped successfully`. Also at 19:59:22.959 `Error while handling HLS_STREAM_STARTED event`: `RuntimeError('Process archiver_liquid-metal failed to startup: died during startup (exitcode -2)')` — a child killed by Ctrl-C's SIGINT while the event loop was still spawning workers.
- **Notes (hypothesis, not proven):** `EventedWorker.run` catches only `Exception` and calls `cleanup()` outside any `finally`, so a `KeyboardInterrupt`/`TerminateInterrupt` during `cleanup()` skips the rest; multiprocessing's `_bootstrap` → `util._exit_function()` then joins the queue feeder threads without a timeout, and a feeder blocked writing to an event queue (parent no longer draining) hangs in C `pthread_join`, where Python signal handlers cannot run — matching SIGTERM immunity. The runner-side hang after `Terminating: hls_siriusxm-turbo` is unexplained (its `join`/`is_alive` calls are bounded), so this needs a reproduction before fixing.
- **Fix:** reproduce the wedge; candidates are running `cleanup()` in a `try/finally` (or catching `BaseException` to finish cleanup) and calling `cancel_join_thread()` on the worker's queues before exit. Also treat a worker that dies with SIGINT during a shutdown as expected in `Worker._wait_for_startup`/`handle_hls_stream_started_event` (`cli.py:568` still logs it as an error with traceback).

### 3. [Medium] Permanently unspliceable cuts are retried and re-warned on every processor pass

- **Where:** `src/sxm/player/workers/processor.py:383-387` (`found a gap in the archive before … cannot splice`) and `processor.py:443-446` (`archive ends before <guid> does, cannot splice`), unlike `archive begins after the start of the cut` which uses `_record_splice_failure` (`processor.py:223-237`, called at `processor.py:338`).
- **Problem:** both cases return `None` (retry next pass), which is right for a transient ordering hiccup or a still-airing show, but for a cut whose span falls in a gap in the archive (e.g. between runs) it can never heal. The cut is re-attempted and a warning logged on every 10-minute pass, forever.
- **Evidence (`player.log`, 2026-12-18, UTC):** 88 `found a gap in the archive` warnings over 6 distinct cuts and 161 `archive ends before <guid> does` warnings over 15 distinct cuts; each cut repeats up to 21 times (~every pass for the rest of the 4.5-hour log). The referenced archive chunks are from before this log's first run (e.g. `liquid-metal.20261218-181633…`, 18:16Z), i.e. leftover unprocessed cuts from earlier runs whose span crosses an archive gap.
- **Fix:** record a permanent failure (via `_record_splice_failure`) when the gap can never heal — e.g. the selected chunks' span ends before the cut's end and no later chunk can arrive, or a gap sits entirely before the cut — or at least log the warning once and retry quietly afterwards.

### 4. [Low] `Error while handling HLS_STREAM_STARTED event` logged during Ctrl-C shutdown

- **Where:** `src/sxm/player/cli.py:568` (`run_event_loop` `except RuntimeError`), raised from `src/sxm/player/runner.py:159-161` (`Worker.__init__` failing startup via `_wait_for_startup`, `runner.py:163-181`).
- **Problem:** when a Ctrl-C arrives while the runner is starting workers, the children die with `exitcode -2` (SIGINT) and `create_worker` raises `RuntimeError('Process … failed to startup: died during startup (exitcode -2)')`; the event loop catches and logs it with a traceback as an error, although the shutdown is deliberate.
- **Evidence (`player.log`, 2026-12-18, UTC):** 1 occurrence at 19:59:22.959 right after all workers logged `ffmpeg stopping` (see #2).
- **Fix:** skip the error (log at info/debug) when `shutdown_event` is set, or treat `exitcode == -signal.SIGINT` during shutdown as an expected stop.

### 5. [Low] `status_check` reports `Could not reach SXM Client: timed out`

- **Where:** `src/sxm/player/workers/status.py:40-70` (`check_sxm`, `CHECK_TIMEOUT = 5.0` at line 14).
- **Problem:** the 5-second timeout on `GET /api/channels/` occasionally expires under load, logging a warning. Four occurrences are far below the `_failures > 3` → `RESET_SXM` threshold, so there was no reset in this log, but a burst of four timeouts would trigger one.
- **Evidence (`player.log`, 2026-12-18, UTC):** 4 warnings at 23:35:02, 00:03:53, 00:13:48, 00:18:35 (two during the 403 storm, two not).
- **Fix:** consider raising `CHECK_TIMEOUT` (the comment at `status.py:10-14` already notes the endpoint is slow under load) or count only timeouts, not transient load.

### 6. [Low] `spliced file too small` on a stream-file splice after a recorder stall

- **Where:** `src/sxm/player/workers/processor.py:514-529` (`_splice_cut` size check), stream-file source resolution at `processor.py:280-301`.
- **Problem:** a song spliced from the continuous stream file came out under 1 KB and was deleted (and retried once more before permanent failure). The splice window ran past what the stalled recorder had actually written to disk, since `p_end <= monotonic() - spawn` assumes the stream file grows in real time.
- **Evidence (`player.log`, 2026-12-18, UTC):** 1 error at 23:20:55 (`siriusxm-turbo`, Godsmack "Whatever", stream-file window 1548–1828s). The same channel hit `archive not increasing, resetting channel` at 23:30:21 (3 stalled channels at 23:30:21–25).
- **Fix:** likely stale — probably falls out of the stalled-recorder problem already reworked in `531df0f`; watch the next long run, and consider checking actual stream-file duration before picking a stream-file window.

### 7. [Low] `archive begins after the start of the cut … will not retry` warnings on every startup

- **Where:** `src/sxm/player/workers/processor.py:335-341` (`_resolve_archive_splice`) → `_record_splice_failure` (`processor.py:223-237`).
- **Problem:** by design (no audio exists before the recorder starts), but logged at warning for each cut that aired around recorder start. Not a correctness bug; noise.
- **Evidence (`player.log`, 2026-12-18, UTC):** 31 warnings in one batch per run, 11–12 minutes after each run start (21:21, 22:15, 23:00–23:01) — the first processor pass.
- **Fix:** demote to info (the cut is already recorded as permanently failed, so the warning adds no actionable signal).
