# Known Issues

Working list of open issues. Items are removed once fixed; the fix history lives in the commit log and `HISTORY.md` releases.

## Open

### 1. [High] Discord Extra Missing Davey Dependency

- **Where:** `pyproject.toml:63` and `pyproject.toml:72` (the `discord` dependency group and extra), consumed by `src/sxm/player/discord/worker.py:79` (`discord.Client` construction).
- **Problem:** the `discord` extra installs `discord.py>=2.6`, `PyNaCl`, and `humanize`, but not `davey`. discord.py requires `davey` for voice (voice_state.py:74-79 sets `has_dave` from the import; voice_client.py:219-222 raises `RuntimeError('davey library needed in order to use voice')` without it). Since the bot's entire purpose is playing SXM audio into voice channels, a `discord`-extra install without `davey` leaves the bot unable to ever join voice — the `AudioPlayer` discards everything (`_add` at audio.py:186-187) and `update()` never gets a voice client. The worker dies during startup (exitcode 1) before it can log anything useful.
- **Evidence:** from the selected `discord.log` (the invocation's target; 11 lines, all within the last day):

| Timestamp                   | Level   | Event                                                                                                         |
| --------------------------- | ------- | ------------------------------------------------------------------------------------------------------------- |
| 2027-01-02T03:41:37.349380Z | warning | `davey is not installed, voice will NOT be supported` (worker process 1460449)                                |
| 2027-01-02T03:41:37.679384Z | info    | `Terminated discord after 0 attempt(s)` (runner)                                                              |
| 2027-01-02T03:41:37.680772Z | error   | `Exception: Process discord failed to startup: died during startup (exitcode 1)` (runner, traceback attached) |
| 2027-01-02T03:41:38.003036Z | error   | `Process discord ended with exitcode 1` (runner)                                                              |

The warning fires from `discord.Client.__init__` (discord/client.py:345), one statement before the crash, and no further worker-side log line appears — the real cause never reaches the log. The runner's traceback (worker.py:476 → runner.py:493 → runner.py:189) only says the process died, not why. `pyproject.toml` lists the `discord` extra without `davey` at lines 63 and 72.

- **Fix:** add `davey` to the `discord` dependency group and extra in `pyproject.toml` (both lines 63 and 72), then `just lock` to regenerate `uv.lock` and `pylock.toml`. Cover with a test that installs the `discord` extra and asserts `davey` imports (or a dependency pin test that the extra's resolved set contains `davey`).

### 2. [Medium] Silent Exception Swallow in DiscordWorker.run Hides Real Failures

- **Where:** `src/sxm/player/discord/worker.py:121` (`DiscordWorker.run`, the `except (KeyboardInterrupt, TerminateInterrupt, RuntimeError): pass`).
- **Problem:** `discord.Client.run()` raises `RuntimeError` for real misconfiguration (bad token, failed static login, gateway problems), but `run()` catches it and passes, so the worker exits silently with no log line. The runner then sees the process die with exitcode 1 and blames "startup", while the true cause never surfaces in the player's log. The `finally: self.cleanup()` then calls `self._bot.loop.create_task(...)` from a non-async context (worker.py:128-133), which on a closed/idle loop raises `AttributeError: loop attribute cannot be accessed in non-async contexts` (discord/client.py:163) — a second silent failure mode during cleanup.
- **Evidence:** the only evidence is the same log as issue 1: no exception line from the worker, and the runner's generic `RuntimeError: Process discord failed to startup: died during startup (exitcode 1)` (2027-01-02T03:41:37.680772Z). The swallow at worker.py:121-122 is the code that guarantees this silence.
- **Fix:** narrow the swallow to only `KeyboardInterrupt`/`TerminateInterrupt`, log other `RuntimeError`s at ERROR with the message, and guard the cleanup tasks so they are scheduled only when the bot loop is still alive. Cover with a test that `run()` logs the cause for a non-interrupt `RuntimeError` and does not raise `AttributeError` during cleanup when the loop is closed.
