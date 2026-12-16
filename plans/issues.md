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
queue fixtures tear down wedge-safely), #3 (2026-12-16, one failed worker
startup crashed the entire player: `ServerWorker` now authenticates inside
`run()` after the startup event, and `event_loop` treats a failed spawn as a
failed connect attempt — `mark_failure()` + cooldown — instead of dying;
event handling is likewise guarded so a failed child spawn in a handler
cannot kill the main loop), #2 (2026-12-16, every graceful shutdown crashed
the server worker with `Runtime loop is closed`: the SXM client session is
now released inside the still-running event loop by the aiohttp cleanup
context instead of via the sync `close()` shim after `web.run_app` tears
the loop down), #1 (2026-12-16, worker supervision: the runner now reaps
dead workers (`check_dead_workers`, releasing their orphaned subscriber
queues), the event loop supervises every iteration (`check_workers`), and
recovery is policy-driven: server death synthesizes the standard SXM reset
(the connect/cooldown ladder owns the respawn), HLS death synthesizes the
stream-kill teardown so its siblings follow, a dead player worker is left
pruned for `check_player`'s clean shutdown, and everything else respawns
from the stashed spawn spec under a flat 30s per-worker restart cooldown;
`EventedWorker` logs its fatal exception with the traceback instead of a
bare message).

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
as the final lifecycle cluster — now fixed, so every issue on this roadmap
has landed.

---

## GitHub triage cross-reference (updated 2026-12-16)

Only issues that are still open are listed; everything else triaged from
this repo has been closed or transferred and dropped from this list.

- [#12](https://github.com/AngellusMortis/sxm-player/issues/12) — plugin
  docs.
