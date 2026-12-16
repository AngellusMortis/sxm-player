# Known Issues

Verified against a live server on 2026-12-16 (port 18080, authenticated via
`.env`): 763 channels served (472 linear + 291 XTRA), linear and XTRA
playback confirmed by recording short clips through the proxy, clean SIGINT
shutdown exercised. Six issue repros were also run in-process — every one
reproduced; the minimal repro for each is embedded with the issue it proves.

Baseline behavior is otherwise healthy: the problems below are all existing
behavior in the current `master`, documented here rather than fixed.

Issues are ordered by planned fix order, bottom-up: the last issue to be
fixed is #1, so start at the highest number when picking the next one.

Fixed and removed (never renumbered): #12 (2026-12-16, `PlayerState`
live-metadata invariants), #11 (2026-12-16, `FFmpeg.read_errors()` EOF
spin), #10 (2026-12-16, archiver wrong-file unlink), #9 (2026-12-16,
archiver timestamps: local-as-UTC mislabel and `st_atime` drop-off age),
#8 (2026-12-16, stream lifecycle handlers: kill loop stopped only the HLS
worker; trigger stored the whole event tuple in `state.stream_channel`),
#7 (2026-12-16, StatusWorker: unguarded `httpx.get` in `check_sxm` let a
connection-level failure kill the worker and its 503 failover), #6
(2026-12-16, cleanup bundle: `interupt_signal_handler` →
`interrupt_signal_handler`, "does not inside in" typo, screen clear gated
on a TTY + unconditional spawn start method, `stop_worker`'s dead `failed`
counter wired to termination failures, stale discord/websockets logger
filters, dead `channels=` plumbing to `CLIPlayerWorker`, unrecognized CLI
arguments now warned, commented-out rtsp/rtmp branches), #5
(2026-12-16, CLI entry: missing/unreadable or bad-TOML config files exit
with a usage error instead of a raw traceback; `SXM_PLAYER_CLASS` and a
config-file `player_class` register the player's own CLI params like the
positional argument does), #4 (2026-12-16, `mp.Queue` feeder-thread
deadlock on oversized undrained payloads: joins on shutdown paths are now
bounded via `Queue.safe_join_thread` + `safe_close`, abandoning a wedged
feeder with `cancel_join_thread()` so shutdown always completes; test
queue fixtures tear down wedge-safely).

Also integrated (2026-12-16, the former deferred item): the metronome
server-clock offset from sxm-client. `ServerWorker` measures it on the
aiohttp loop (the sync client's own metronome task is disabled by design)
and ships it as an `UPDATE_OFFSET` event; `PlayerState` shifts its
wall-clock reads into the radio's time base, and the offset rides the
raw-live tuple (now a 4-tuple; `set_raw_live` still accepts legacy
3-tuples) out to the HLS-side workers. Residual: the live-baseline check
that the metronome clock and the live-metadata `tune_time` share a time
base is still outstanding — the handler logs the measured offset at INFO
so its magnitude can be eyeballed on a live run (a sane value is within
a few seconds).

Renumbered 2026-12-16 to match the actual fix order (the original numbering
was by discovery order). Old → new: #4→#7, #5→#8, #6→#9, #7→#10, #8→#11,
#9→#12, #10→#6, #11→#5, #12→#4; #1-#3 keep their numbers and land together
as the final lifecycle cluster. Dependencies behind the order:

- **#3, #2, #1:** one intertwined supervision redesign — see issue #1.

## 1. Worker lifecycle: no supervision, transient errors permanently kill workers

- **Related:** [GitHub #11](https://github.com/AngellusMortis/sxm-player/issues/11)
  (stream stops silently; restart required)

Three separate mechanisms combine into one systemic gap:

1. `workers/base.py` → `EventedWorker.run` wraps the whole loop in
   `except Exception as e`, logs a single message (no traceback), then falls
   through to `cleanup()` and **exits**. Archiver, processor, and status
   workers all die permanently on their first unexpected exception.
2. Nothing supervises them. `cli.py check_player` is the only liveness check
   and only watches the player worker. A dead `Worker` entry stays in
   `runner.workers` forever (with its orphaned queues still tracked in
   `runner.queues`).
3. Consequence chain: `handle_trigger_hls_stream_event` sees the dead HLS
   entry as "already running" and refuses to start a new stream, so one
   worker crash bricks streaming until a full restart — the recurring
   "nothing plays anymore, had to restart" symptom.

Issue #3 (startup crash) is an entry point into this gap; the other two
entry points, the archiver's `FileNotFoundError` (#10) and the status
worker's connection-error death (#7), are fixed and removed.

Reset semantics to preserve while redesigning (found while testing #10):
`PlayerState.update_channels(None)` wipes `stream_url`/`stream_channel`,
and `handle_reset_sxm_event` relies on that to reset streaming. The same
wipe in `HLSLoopedWorker.__init__(channels=None)` also discards the
constructor's `stream_data` — currently harmless because real spawns
always pass a channel listing, but a redesigned spawn path should not
depend on that ordering.

- **Fix sketch:** per-worker liveness checks in the main `event_loop`
  (`psutil` status or `process.is_alive()`) that prune dead entries and
  either restart the worker or emit a reset event; keep `except Exception`
  but log with `exc_info=True` and restart-with-backoff for transient
  classes; reserve worker exit for `local_shutdown_event`/fatal states.
- **Risk:** medium — touches `runner.py`, `cli.py`, `workers/base.py` at
  once, but they are all in the same lifecycle cluster and should land
  together.

## 2. Every graceful shutdown crashes the server worker (`Event loop is closed`)

- **Evidence:** reproduced live on 2026-12-16 — SIGINT to a healthy running
  server always produces this traceback and `Process sxm ended with exitcode 1`:

    ```
    File "sxm_player/workers/server.py", line 100, in run
        self.sxm.close()
    ...
    File "asyncio/base_events.py", line 515, in _check_closed
        raise RuntimeError('Event loop is closed')
    RuntimeError: Event loop is closed
    RuntimeWarning: coroutine 'SXMClientAsync.close' was never awaited
    ```

`ServerWorker.run`'s `finally: self.sxm.close()` calls the sync client's
`close()`, which goes through `make_it_sync` → `loop.run_until_complete` on
the loop aiohttp just closed in `web.run_app` teardown. So the intended
"release the HTTP session cleanly" teardown itself crashes: the exit code
becomes 1 and the coroutine is never awaited.

- **Where:** `sxm_player/workers/server.py` → `ServerWorker.run` (finally).
- **Fix:** close inside the loop before it tears down (an `async with` /
  aiohttp cleanup-signal handler, or an async wrapper around the client), or
  skip the sync shim and close the aiohttp session via
  `web.run_app`'s cleanup hooks.
- **Risk:** low.

## 3. One failed worker startup crashes the entire player

`ServerWorker.__init__` runs blocking `self.sxm.authenticate()` (internally
retried up to 10 times by tenacity) _before_ the inherited
`BaseWorker.start()` sets `startup_event`. `runner.py Worker.__init__` waits
only `STARTUP_WAIT_SECS = 10.0` and then terminates the child and raises
`RuntimeError("Process {name} failed to startup ...")`. Nothing in
`cli.py spawn_sxm_worker`/`event_loop` catches that, so a slow SXM
authentication (bad network, SXM outage, credential prompt needed) kills
the whole process instead of retrying — this matches the
"Process sxm failed to startup" trace in
[GitHub #11](https://github.com/AngellusMortis/sxm-player/issues/11)'s
thread. Only auth slower than 10s triggers it, so it hides until SXM is
having a bad day.

- **Where:** `sxm_player/workers/server.py` → `ServerWorker.__init__`;
  `sxm_player/runner.py` → `Worker.__init__`; `sxm_player/cli.py` →
  `spawn_sxm_worker`/`event_loop`.
- **Fix:** authenticate inside `run()` after signaling startup (and let the
  status worker discover auth failure), or catch the `RuntimeError` in
  `event_loop` and treat it as a failed connect attempt
  (`state.mark_failure()` + cooldown), mirroring how the runner already
  handles a dead server worker.
- **Risk:** low.

---

## GitHub triage cross-reference (updated 2026-12-16)

Only issues that are still open are listed; everything else triaged from
this repo has been closed or transferred and dropped from this list.

- [#12](https://github.com/AngellusMortis/sxm-player/issues/12) — plugin
  docs.
