# Known Issues

Working list of open issues. Items are removed once fixed; the fix history lives in the commit log and `HISTORY.md` releases.

## Open

### 1. [High] `SXM_503_RE` false-positives on ffmpeg segment numbers, resetting the SXM client

- **Where:** `src/sxm/player/handlers.py:18-21` (`SXM_503_RE`), used in `handle_hls_stderror_lines_event` (`handlers.py:456-469`).
- **Problem:** `re.compile(r"(?<!\d)503(?!\d)")` matches ffmpeg's HLS segment index (`Failed to open segment 503 of playlist 0` / `Segment 503 of playlist 0 failed too many times, skipping`), not just a bare HTTP status as its comment claims.
- **Evidence (`player.previous.log`, 2026-12-18):** all 3 `SXM Client acting up, restarting it` resets (08:39:05, 10:00:04, 18:16:28) fired ~1 ms after those segment-503 stderr lines. Each reset stopped all 16 HLS workers (`48` `SXM Client is dead, stopping hls_*` events) and restarted them. There were no real HTTP 503s in the log. Failing segment indices 377–388, 479–481 and 499–502 did not trigger a reset.
- **Fix:** match the actual ffmpeg HTTP-status phrasing (e.g. `Server returned 503`, `503 Service Unavailable`) and/or ignore `segment \d+ of playlist` lines. Add a regression test with real ffmpeg HLS 503 vs segment-failure lines.

### 2. [High] `probe_duration` passes invalid `-nostdin` to ffprobe

- **Where:** `src/sxm/player/utils.py:373-404` (`probe_duration`, args at 382-392).
- **Problem:** `-nostdin` is an ffmpeg option; ffprobe rejects it (`Failed to set value '-v' for option 'nostdin': Option not found`, exit 1), so `CalledProcessError` is caught and every probe returns `None`.
- **Evidence:** `1,347` `could not probe duration of` warnings on `117` distinct archive `.m4a` files; `65` of them were simultaneously logged as successfully spliced by the app. Downstream: `437` `archive ends before <guid> does, cannot splice` and `172` `found a gap in the archive`. Introduced by `e027e0c` (2026-12-17); unit test (`tests/player/test_utils.py:814`) mocks `subprocess.run`, so never caught.
- **Fix:** drop `-nostdin` from the ffprobe argv (keep for ffmpeg), use `stdin=subprocess.DEVNULL` if needed; make the test assert the exact argv or exercise real ffprobe.

### 3. [Medium] XTRA segment 403s retry an expired URL 5x, return HTTP 500, and never re-tune

- **Where:** `src/sxm/api/client.py:346-393` (`get_segment`), `src/sxm/api/xtra.py:183-257` (`get_playlist`).
- **Problem:** `get_segment` is wrapped in `@retry(wait=wait_fixed(1), stop=stop_after_attempt(5))`. For `xtra/` paths `state` stays `None`, so the `if state is not None: state.valid_until = 0.0` invalidation never runs (linear-only). `XtraPlaybackState` has no `valid_until`, and `xtra.get_playlist` only tunes while `state.tuned` is false, so a lapsed clip URL is retried 5x against SXM and then `tenacity.RetryError` escapes the aiohttp handler (HTTP 500 to ffmpeg).
- **Evidence:** `630` `Received status code 403 on segment` = `126 × 5` retries (1 s apart, e.g. 19:48:06–19:48:10), followed by `126` `Error handling request from 127.0.0.1`. The upstream 403s are SXM-side; the app's retry/invalidation/response behavior is app code. The warning omits the segment path and channel.
- **Fix:** on 401/403 for `xtra/`, reset the affected XTRA state (clear `bases` / set `tuned = False` so the next playlist re-tunes), do not retry 4xx, and log the segment path.

## Verified Fixed (from the same log analysis)

- Scoped worker kill cascading to full app shutdown — fixed by `48b516f` (`src/sxm/player/workers/base.py`); the 18:35:08 triple archiver reset under the new code did not cascade.

## GitHub Triage Cross-Reference

- [#12](https://github.com/AngellusMortis/sxm-player/issues/12) — plugin docs.
