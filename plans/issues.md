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

Issue #3 (startup crash), #4 (status worker), and #7 (archiver
`FileNotFoundError`) are all entry points into this gap.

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
authentication (bad network, SXM outage, credential prompt needed) kills the
whole process instead of retrying — this matches the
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

## 4. StatusWorker dies permanently on a transient connection error

- **Evidence:** reproduced 2026-12-16 — a `StatusWorker` pointed at a
  refused port logs
  `Exception occurred in status_check: [Errno 111] Connection refused`
  and `run()` returns in 0.03s (a healthy worker loops until shutdown):

    ```python
    w = StatusWorker(port=59999, ip="127.0.0.1", sxm_status=True, ...)
    w.start()  # returns immediately; worker is dead
    ```

`workers/status.py check_sxm` calls `httpx.get(...)` with no exception
guard. Any connection error — e.g. the server worker restarting while
`sxm_running` is still `True`, exactly the window during a reset — escapes
into `EventedWorker.run`'s swallow-and-exit (issue #1). Channel refreshes
then silently stop, and because the 503→`RESET_SXM` failover counts
failures inside `check_sxm`, that failover can never fire either. The
worker's `RESET_SXM` event after 3 failed probes is effectively dead code
for connection-level failures.

- **Where:** `sxm_player/workers/status.py` → `check_sxm`.
- **Fix:** wrap the `httpx.get` in `try/except httpx.HTTPError`, treat it
  exactly like `r.is_error` (increment `_failures`, shrink delay).
- **Risk:** low.

## 5. Stream lifecycle handlers stop/track the wrong workers

Two independent bugs in `handlers.py`:

1. `handle_kill_hls_stream_event` (L191-202) loops over
   `(HLSWorker.NAME, ArchiveWorker.NAME, ProcessorWorker.NAME)` but the
   body does `worker = runner.workers.get(HLSWorker.NAME)` every iteration.
   Net effect: only the HLS worker is stopped and deleted; the archiver and
   processor keep running (still writing to the killed stream's files), and
   their stale `Worker` entries linger in `runner.workers`. The next
   `handle_hls_stream_started_event` calls `create_worker(ArchiveWorker...)`
   again, which overwrites the dict entry and silently leaks the old
   worker's queues (they stay open in `runner.queues` until shutdown).
2. `handle_trigger_hls_stream_event` (L176) does
   `state.stream_channel = event.msg`, assigning the whole
   `(channel_id, protocol)` tuple instead of `event.msg[0]`. Every later
   `state.stream_channel` consumer (archiver name validation, debug player
   guard, `state.stream_data`) sees a tuple where a channel id belongs.

- **Where:** `sxm_player/handlers.py` → `handle_kill_hls_stream_event`,
  `handle_trigger_hls_stream_event`.
- **Fix:** `worker = runner.workers.get(worker_name)`; use `event.msg[0]`.
- **Risk:** low; both are one-liners, but they feed issue #1's stale-entry
  problem, so verify with a start→kill→start cycle.

## 6. Archiver timestamps are mislabeled local-as-UTC and aged by `st_atime`

- **Evidence:** reproduced 2026-12-16 — on this machine (US Central) the
  pattern used by the archiver is skewed 5 hours:
  `datetime.fromtimestamp(1764000000).replace(tzinfo=timezone.utc)` →
  `11:00Z`, while the correct
  `datetime.fromtimestamp(1764000000, tz=timezone.utc)` → `16:00Z`.

Two consumers:

1. `workers/archiver.py _process_stream_file` (L128-131) and
   `_delete_old_archives` (L105-107) build "UTC" datetimes via
   `datetime.fromtimestamp(...).replace(tzinfo=timezone.utc)`, which stamps
   _local_ wall-clock time as UTC. Archive filenames (`create_fs_datetime`)
   and the `now - creation_time` chunk math are off by the local UTC offset
   (up to ±14h).
2. `_delete_old_archives` purges anything older than 24h using `st_atime`.
   atime is unreliable as "when archived": `splice_file` and any read or
   backup touch of the file bumps it on most Linux mounts (relatime), while
   `noatime` mounts leave it at creation. The 24h drop-off can therefore
   delete fresh archives or keep stale ones — a data-loss-shaped heuristic.

- **Fix:** `datetime.fromtimestamp(ts, tz=timezone.utc)`; use `st_mtime`
  for drop-off age.
- **Risk:** low.

## 7. Archiver deletes the wrong file (or dies) on an invalid stream file name

- **Evidence:** reproduced 2026-12-16 — with a `someoneelse.mp3` in the
  streams folder and an identically-named file in the worker's CWD:

    ```
    CWD victim deleted=True, streams copy still present=True
    ```

    and when no same-named file exists in CWD, it raises `FileNotFoundError`
    instead.

`workers/archiver.py _validate_name` (L68-74) reassigns
`stream_file = os.path.basename(stream_file)` and then
`pathlib.Path(stream_file).unlink()` — unlinked _relative to the current
working directory_, not the streams folder. A stray file in `output/streams`
(mismatched prefix or non-`mp3`) either deletes an innocent file in CWD or
raises `FileNotFoundError`, which `EventedWorker.run` turns into a
permanently dead archiver (issue #1). Any single unexpected file wedges
archiving for the rest of the run.

- **Fix:** unlink the `abs_path` passed in, before the basename reassignment.
- **Risk:** low.

## 8. `FFmpeg.read_errors()` hangs forever at stderr EOF

- **Evidence:** reproduced earlier on 2026-12-16 with a subprocess that
  exits immediately; `read_errors()` never returned and had to be killed
  (timeout, exit 124).

`utils.py FFmpeg.read_errors` (L204-213) registers stderr with
`POLLIN` and loops `while self._stderr_poll.poll(0.1)` reading
`self.process.stderr.readline()`. Once ffmpeg dies and the pipe hits EOF,
the poll keeps reporting the fd (HUP) and `readline()` returns `b""`
instantly — an infinite loop appending empty lines. In `HLSWorker` this
wedges the worker whenever ffmpeg exits between `check_process()` and
`read_errors()`.

- **Where:** `sxm_player/utils.py` → `FFmpeg.read_errors`.
- **Fix:** break on empty line, stop polling at EOF, and unregister the fd
  (also in `stop_ffmpeg`) so the `poll` object doesn't leak.

## 9. `PlayerState` live-metadata invariants (reproduced)

Three small model bugs, all reproduced on 2026-12-16:

1. `models.py Episode.get_pretty_name` (L123-125): the `air_time is None`
   branch is missing its `return`, so it falls through and renders
   `'"Show" (Title) from None'` instead of the shorter form.
2. `models.py PlayerState.set_raw_live` (L238-247): unlike
   `update_live`, it does not clear `_live` when the raw payload is `None`,
   leaving a stale `XMLiveChannel` — `live`/`start_time`/`radio_time`
   report data for a dead stream.
3. `models.py PlayerState.update_live` (L230): the `else` branch assigns
   `_time_offset = 0` (an `int` into an `Optional[timedelta]` field);
   `radio_time` does `now - self._time_offset`, and `datetime - int` raises
   `TypeError` (`unsupported operand type(s) for -: 'datetime.datetime'
and 'int'`). Latent today (the branch is unreachable from current event
   flow), but it is the kind of hole the planned test pass will trip over.

- **Fix:** add the `return`; mirror `update_live`'s reset; assign
  `timedelta(0)`/`None`.
- **Risk:** low.
- **Test gap:** per the testing rules (never assert a known bug), the
  regression tests for #2 and #3 are intentionally omitted from
  `tests/test_models.py` until these are fixed — `set_raw_live((None,
None, None))` must clear `live`/`start_time`, and the `update_live` reset
  branch must not poison `radio_time`.

## 10. Cleanup bundle (dead code, typos, environment assumptions)

Small items found during the same review, batched so they don't fragment
the changelog:

- `signals.py`: `interupt_signal_handler` is a misspelling of
  `interrupt` (public-ish name, fix before the test pass locks it in).
- `command.py`: validation message reads "does not inside in".
- `cli.py` L98: unconditional `os.system("/usr/bin/clear")` — garbage in
  non-TTY/containers, no-op on non-POSIX; use `click.clear()` or gate on
  `sys.stdout.isatty()`.
- `cli.py` L95-96: `set_start_method("spawn")` only when `--verbose` — the
  process start method silently differs between debug and normal runs;
  make it unconditional or document why fork is the default.
- `models.py Episode.get_pretty_name`: the `air_time is None` branch
  builds a string but never returns it (dead statement), so a `None`
  air time falls through and formats as `"..." (Show) from None`.
  Found during the public-surface test pass (2026-12-16); the `None`
  case is deliberately untested until fixed.
- `runner.py stop_worker`: `failed` is initialized and returned but never
  incremented (dead counter); `stop_workers` returns
  `(num_failed, num_terminated)` — unused by the sole caller
  (`Runner.__exit__`), decide the contract or drop it.
- `utils.py unrelated_loggers`: still silences `discord.*`/`websockets.*`
  — leftovers from before sxm-discord split out.
- `players/cli.py` + `workers/cli.py`: the player passes `channels=` that
  `CLIPlayerWorker` accepts via `**kwargs` and drops (dead plumbing).
- `__main__.py`: `allow_extra_args` silently swallows unknown positionals;
  at least warn.
- `workers/hls.py _get_playback_url`: commented-out `rtsp`/`rtmp` branches
  are dead weight; delete or implement behind the `udp` branch.

- **Risk:** low.

## 11. CLI entry: config file + `SXM_PLAYER_CLASS` parsing gaps

Found while writing the first test suite (2026-12-16); all reproduce with
`runner.invoke(app, ...)` against the packaged CLI:

1. **Missing config file crashes with a traceback** instead of a usage
   error: `ConfigCommandClass.make_context` opens and `yaml.safe_load`s the
   `-c` file _before_ click validates `exists=True`, so `sxm-player -c
/no/such/file.yml` exits 1 with a raw `FileNotFoundError`. (Probe: exit 1,
   traceback.)
2. **Bad YAML crashes with a raw `yaml.YAMLError`** (exit 1 traceback) for
   the same reason — no friendly message pointing at the file.
3. **`SXM_PLAYER_CLASS` env var never registers the player's CLI params.**
   `ConfigCommandClass.parse_args` decides whether to append the player's
   params from a _raw parser_ pass (`parser.parse_args(args)`), which only
   resolves command-line tokens — values arriving via the `SXM_PLAYER_CLASS`
   envvar (or a `player_class:` key in the config file) are not in that dict,
   so e.g. `SXM_PLAYER_CLASS=sxm_player.players.CLIPlayer` +
   `--channel-id octane` fails with `no such option: --channel-id`.
   Everything still works when the class is passed as the positional
   argument.

- **Where:** `sxm_player/command.py` → `ConfigCommandClass.make_context`
  (cases 1-2), `ConfigCommandClass.parse_args`/`get_config_file`
  (case 3).
- **Fix:** move the config read behind a click-friendly check (catch
  `OSError`/`yaml.YAMLError` → `typer.BadParameter`/`UsageError`); for the
  envvar gap, resolve the player param through
  `Parameter.handle_parse_result` on the _raw parse_ result the same way
  `get_player_class` already does, but keyed off the param's envvar too
  (or simply run the raw parse against `os.environ`-expanded defaults).
- **Risk:** low; the test suite now pins the working paths (`--help`,
  player-param registration via the argument, config→default_map), so
  regressions surface immediately.

---

## 12. `mp.Queue` feeder-thread deadlock on oversized undrained payloads

Found while stabilizing the worker tests (2026-12-16); reproduced
empirically, not speculation:

`multiprocessing.Queue.put` is asynchronous — a feeder thread pickles the
item and writes it into the underlying pipe. If a single pickled event
exceeds the pipe buffer (~64 KiB) and no reader ever consumes it, the
feeder blocks in the pipe write _forever_, and any later
`close()`/`join_thread()` on that queue deadlocks. During the test work
this wedged the whole pytest session: an `UPDATE_CHANNELS` event carrying
the 363-channel listing (~hundreds of KiB pickled) was left undrained, and
the fixture teardown's `join_thread()` hung in `futex_wait` next to the
feeder stuck in `anon_pipe_write`.

The production shutdown path has the same shape:

- `Runner.stop_queues` drains each queue first, which usually empties the
  pipe and lets the feeder finish — but `drain()` polls with a 0.02s
  `safe_get`, and a feeder blocked mid-write of an oversized pickle is
  invisible to it (`get` sees only complete items), so the drain can
  legitimately return nothing while the feeder is stuck, and the following
  `join_thread()` hangs.
- Real-world trigger: a subscriber worker (`HLSWorker`, `ProcessorWorker`,
  `ArchiverWorker`) dies with big events (`UPDATE_CHANNELS`,
  `UPDATE_METADATA`) still queued; `stop_workers` reaps the dead child,
  then `stop_queues` can wedge the whole `Runner` shutdown.

- **Where:** `sxm_player/runner.py` `stop_queues`; same hazard in any
  code path that closes a queue that might still hold large events.
- **Fix options:** bound the `join_thread` wait (feeder threads have no
  timeout API — needs a watchdog or `cancel_join_thread()` on shutdown
  paths where leftover data is acceptable), or cap/avoid sending the full
  channel listing as one event (e.g. send slabs/deltas), or drain with a
  reader loop that tolerates partial flushes before closing.
- **Risk:** medium — deadlock at shutdown is ugly but rare (needs a dead
  worker + an oversized event in flight); data loss is already implied by
  the dead worker, so `cancel_join_thread` on shutdown is safe.

---

## GitHub triage cross-reference (2026-12-16)

Closed as fixed elsewhere or not applicable (details in the sxm-client
plans):

- [#16](https://github.com/AngellusMortis/sxm-player/issues/16) — fixed by
  sxm-client `dd9bc02` (XTRA channel support).
- [#11](https://github.com/AngellusMortis/sxm-player/issues/11),
  [#15](https://github.com/AngellusMortis/sxm-player/issues/15) — sxm-client
  PR
  [#6](https://github.com/AngellusMortis/sxm-client/pull/6) + the
  [edge-gateway modernization plan](../sxm-client/plans/edge-gateway-modernization.md);
  the player-side residue is issues #1-#3 above.
- [#10](https://github.com/AngellusMortis/sxm-player/issues/10) — Windows
  `select.poll` support; non-goal since
  "Clarify platform support (no Windows)" (`474f000`).
- [#18](https://github.com/AngellusMortis/sxm-player/issues/18) — belongs
  to sxm-discord.

Still open, out of scope of this file (tracked in their own repos/issues):

- [#19](https://github.com/AngellusMortis/sxm-player/issues/19) — low-res
  artwork; needs clarification, likely an sxm-client art-selection issue.
- [#12](https://github.com/AngellusMortis/sxm-player/issues/12) — plugin
  docs.
- [#9](https://github.com/AngellusMortis/sxm-player/issues/9),
  [#7](https://github.com/AngellusMortis/sxm-player/issues/7) — sxm-discord
  misfiles.
- [#8](https://github.com/AngellusMortis/sxm-player/issues/8) — SIGINT CLI
  player hang; most likely superseded by the `queue.py` rewrite and the
  `just ffmpeg` recipe; verify during the test pass, then close.
