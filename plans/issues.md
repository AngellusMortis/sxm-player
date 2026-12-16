# Known Issues

Verified against a live server on 2026-12-15 while smoke-testing the HLS
proxy; re-verified the lookup behavior on 2026-12-16. All are existing
behavior (present before the hatch-vcs/test-layout chores), so they are
documented here rather than fixed.

## 1. Playlist route rejects `channelGuid`

The HTTP server resolves `/{id}.m3u8` through `get_channel()`, which matches
`channelId` or name — but not the `channelGuid` that `/channels/` also exposes.
A player building the playlist URL from `channelGuid` gets a 503; `channelId`
(e.g. `9585`) and name work, and the channel number is broken separately
(#5).

- **Where:** `src/sxm/client.py` → `get_channel()` (and its sync wrapper);
  `XMChannel.guid` (`src/sxm/models.py`) is populated but unused for lookup.
- **Fix:** match `x.guid.lower() == name` in `get_channel()`, plus a test
  that resolves a channel by guid from the fixture data.
- **Risk:** low; the match is additive, no existing lookup changes.

## 2. `SXMClientAsync` has no clean teardown

`SXMClientAsync` exposes only `close_session()` (and an internal `__del__`
that calls async teardown through `make_it_sync`). When an instance is
garbage-collected after the event loop has closed — the normal case in
short scripts on Python 3.9 — `__del__` emits noisy tracebacks and an
httpx "Unclosed client" warning.

- **Where:** `src/sxm/client.py` → `SXMClientAsync.close_session()`,
  `__del__`; `SXMClient` has no public close at all.
- **Fix:** add a public async `close()` that closes the session and stops
  background tasks, call it from `__del__` defensively (suppress or skip
  when no loop is running), and mirror a sync `close()` on `SXMClient`.
- **Risk:** moderate; teardown paths are easy to get subtly wrong across
  the sync/async bridge. Needs tests for both sync and async lifetimes.

## 3. Dead upstream makes `.m3u8` hang for ~25s

`get_playlist()` retries up to 25 times with a 1s fixed wait. With an
unreachable/expired upstream the playlist request blocks the handler for
~25s before returning the 503 instead of failing fast.

- **Where:** `src/sxm/client.py` → `get_playlist()` decorator
  (`@retry(stop=stop_after_attempt(25), wait=wait_fixed(1))`).
- **Fix:** lower attempts/shorten waits (or use exponential backoff with a
  deadline) so the handler responds in a few seconds at most.
- **Risk:** low for the proxy use case; a genuine transient blip on SXM's
  side might start returning 503 sooner, which clients handle by retrying
  the playlist themselves.

## 4. `--quality` reads `SXM_REGION`

`OPTION_QUALITY` declares `envvar="SXM_REGION"` — a copy-paste from
`OPTION_REGION` directly above it. Setting `SXM_REGION` therefore feeds the
value to both the region and quality options; no value parses as both a
`RegionChoice` and a `QualitySize`, so **any** `SXM_REGION` value aborts CLI
startup with a validation error, and the natural `SXM_QUALITY` does nothing.
Reported upstream as [GitHub #12](https://github.com/AngellusMortis/sxm-client/issues/12).

- **Where:** `src/sxm/cli.py` → `OPTION_QUALITY`.
- **Fix:** change the envvar to `SXM_QUALITY`.
- **Risk:** low; the region flag `--region` still works, and the env var is
  unusable today anyway.

## 5. Channel-number lookup never matches

`get_channel()` tests `x.channel_number == name`, but `channel_number` is an
`int` (pydantic coerces the string `siriusChannelNumber` from the lineup)
while `name` is the lowercased URL path string, so the comparison is always
`False`. `/{siriusChannelNumber}.m3u8` (e.g. `/155.m3u8` for Top of the
Country Radio) returns a 503 even though the docstring advertises number
lookup. Reported upstream as [GitHub #7](https://github.com/AngellusMortis/sxm-client/issues/7);
[GitHub #14](https://github.com/AngellusMortis/sxm-client/issues/14) also reduces
to this — the streaming-only (`ipOnly`) channels it asks for are already in
the lineup and playable by `channelId`, but players tune them by number.

- **Where:** `src/sxm/client.py` → `get_channel()` (and its sync wrapper).
- **Fix:** compare `str(x.channel_number) == name`, plus a fixture-driven test
  that resolves a channel by siriusChannelNumber.
- **Risk:** low; `channelId` values never collide with `siriusChannelNumber`
  values in the current lineup, so no existing lookup changes behavior.

## 6. Re-login fails after session expiry

`is_logged_in` checks for the `SXMAUTHNEW` cookie. Reports on
[GitHub #8](https://github.com/AngellusMortis/sxm-client/issues/8) (and earlier
[GitHub #4](https://github.com/AngellusMortis/sxm-client/issues/4)) show that
after a session expires mid-stream, the re-login + authenticate loop fails
("Failed to authenticate") because SXM no longer reliably sets that cookie;
users confirmed switching the check to the `SXMDATA` cookie fixes it.
Fresh logins still see `SXMAUTHNEW`, so day-to-day use works — the failure
only appears on session renewal.

- **Where:** `src/sxm/client.py` → `SXMClientAsync.is_logged_in`.
- **Fix:** adopt the one-line change from
  [PR #6](https://github.com/AngellusMortis/sxm-client/pull/6)
  (`"SXMDATA" in self._session.cookies`) or land an equivalent; `SXMDATA` is
  the better indicator anyway since `gup_id` reads from it and is required
  for every playlist/segment request.
- **Risk:** low; closing GH #4 and #8 falls out of the same change.
