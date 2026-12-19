# Known Issues

Working list of open issues. Items are removed once fixed; the fix history lives in the commit log and `HISTORY.md` releases.

## Open

### 1. [High] `SXM_503_RE` false-positives on ffmpeg segment numbers, resetting the SXM client

- **Where:** `src/sxm/player/handlers.py:18-21` (`SXM_503_RE`), used in `handle_hls_stderror_lines_event` (`handlers.py:456-469`).
- **Problem:** `re.compile(r"(?<!\d)503(?!\d)")` matches ffmpeg's HLS segment index (`Failed to open segment 503 of playlist 0` / `Segment 503 of playlist 0 failed too many times, skipping`), not just a bare HTTP status as its comment claims.
- **Evidence (`player.previous.log`, 2026-12-18):** all 3 `SXM Client acting up, restarting it` resets (08:39:05, 10:00:04, 18:16:28) fired ~1 ms after those segment-503 stderr lines. Each reset stopped all 16 HLS workers (`48` `SXM Client is dead, stopping hls_*` events) and restarted them. There were no real HTTP 503s in the log. Failing segment indices 377–388, 479–481 and 499–502 did not trigger a reset.
- **Fix:** match the actual ffmpeg HTTP-status phrasing (e.g. `Server returned 503`, `503 Service Unavailable`) and/or ignore `segment \d+ of playlist` lines. Add a regression test with real ffmpeg HLS 503 vs segment-failure lines.

## Verified Fixed (from the same log analysis)

- Scoped worker kill cascading to full app shutdown — fixed by `48b516f` (`src/sxm/player/workers/base.py`); the 18:35:08 triple archiver reset under the new code did not cascade.

## GitHub Triage Cross-Reference

- [#12](https://github.com/AngellusMortis/sxm-player/issues/12) — plugin docs.
