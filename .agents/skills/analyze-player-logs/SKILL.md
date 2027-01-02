---
name: analyze-player-logs
description: Analyze recent `player.*.log` files (JSON-lines, under the storage backend's `files/logs` directory) for signs of code bugs, exclude SXM network errors, and record findings as numbered issues in `plans/issues.md`. Use when the user asks to triage player logs, check a long-lived run for bugs, or write up log findings as issues.
---

# Analyze Player Logs

Triage the recent `player.*.log` files for evidence of code bugs, discard SXM network flakiness, and record the remaining findings in `plans/issues.md`. Report only: do not fix code, do not commit or push.

## Required Tools

- `jq`, `grep`, and `head` are required. Verify with `command -v jq grep head` before analyzing; if any is missing (absent from the output, or the command exits nonzero), stop and ask the user to install it (do not substitute another tool).
- `rumdl` is optional. Only run it when `command -v rumdl` succeeds; if it is not installed, skip the markdown lint and leave a note in the final report that `rumdl` was not installed so the lint was skipped.

## Sandbox

Run every command in Zed's sandbox; never request `unsandboxed`, `allow_hosts`, `fs_write_paths`, or `allow_fs_write_all` for this workflow. The sandbox already grants everything it needs: read access to the discovered `player*.log` directory (the storage backend's `files/logs` directory or the repo root), write access to the worktree (for `plans/issues.md` and `.rumdl_cache/`), and no network access is required. `command -v` is a shell builtin and works inside the sandbox, as do `jq`, `grep`, `head`, and `rumdl check plans/issues.md`.

If a terminal call fails before the command runs with `bwrap: execvp ... (deleted): No such file or directory` (or `[sandbox] bwrap probe failed`), the sandbox runtime itself is broken — usually because Zed's executable was replaced on disk by an update while it was running. Stop and ask the user to restart Zed and re-run; do not bypass the sandbox and do not substitute tools.

## Parameters

- **Window**: how recent a log file must be to count. Default `24 hours` ("within the last day"). Accept an override from the invocation, e.g. "last 6 hours", "48h", "2 days", "1 week". Parse it into seconds; a file is _fresh_ when its modification time is within the window (`mtime > now - window_seconds`). Freshness is by file `mtime` only, never by the `timestamp` field inside log lines.

- **Log directory**: discover it automatically unless the invocation gives a path. An explicit path may be a single `player*.log` file or a directory containing them; use exactly that. Otherwise check, in order, and use the first directory that contains any `player*.log` file:

    1. `$SXM_DATA_DIR/files/logs` when `SXM_DATA_DIR` is set (the `--cache-dir` / `SXM_DATA_DIR` storage root; see `src/sxm/api/storage/paths.py`).
    2. The resolved `default_log_file()` directory: `uv run --no-sync python -c "from sxm.api.storage.paths import default_log_file; print(default_log_file().parent)"` (falls back to `platformdirs.user_data_dir("sxm-player")/files/logs`, e.g. `~/.local/share/sxm-player/files/logs` on Linux).
    3. The repository root (legacy location, before the log file moved under the storage backend).

    Do not search recursively. If no candidate directory contains a `player*.log` file, stop and ask the user where the logs are. State the discovered directory (and which candidate won) in the report.

## Select the Logs

List `player*.log` in the discovered log directory with sizes and modification times, then select:

1. If `player.previous.log` exists and is fresh, analyze only the fresh `player.N.log` files and `player.previous.log`. Exclude `player.log` entirely, fresh or not.
2. Otherwise (no `player.previous.log`, or it is stale), analyze only the fresh `player.log` and fresh `player.N.log` files.
3. If neither `player.log` nor `player.previous.log` is fresh, stop: report the error and ask the user where the logs are (or for a wider window). Do not analyze stale files as a fallback.

State the selected files and the ignored stale files (with modification times) in the report. Rotation semantics, for context: `player.log` is the current run, `keep_previous_log` moves it to `player.previous.log` on startup, and daily rotation shifts `player.log` to `player.1.log`, then `player.2.log`, and so on, so higher `N` is older.

## Analyze

- Log files are JSON-lines with keys `event`, `level`, `logger`, `timestamp`, `process`, `worker`. They can be hundreds of megabytes; never `cat` or dump a whole file into context. Always filter with `jq`/`grep` and `head`.
- `jq` gotcha: many lines have a boolean `event` (e.g. `{"event": true}`), so guard with `select(.event | type == "string")` before any `test(...)` on `.event`.
- Count levels first (`error`, `warning`, `info`, `debug`), then enumerate the distinct warning and error events with counts and timestamps. Triage every distinct event; do not sample.
- Verify each candidate against the code before reporting it: read the emitting function, cite `file:line`, and confirm the mechanism (what condition fires it, what it should be instead). A candidate is only a code error if the code itself is wrong or silent about which branch fired.
- Verify it is _not_ an SXM network error. Exclude plainly upstream failures: `ConnectError`/`TLSV1_ALERT_INTERNAL_ERROR`, `ReadTimeout`, DNS/5xx/CDN errors on `live-akc-prod-device.streaming.siriusxm.com` or similar, and primary→secondary playlist failovers that recover and keep serving. A repeat for the same clip, guid, or channel, a deterministic shape (e.g. the same clip failing on every load), or a failure with no accompanying request/key error line points at code, not the network.
- Deduplicate: the same event repeated for the same guid or clip is one finding; report the count and all timestamps.
- Performance problems are findings too: a multi-second gap between adjacent INFO lines (e.g. a startup hang with no log lines in between), per-row work that should be batched or concurrent, or a repeated slow operation. The log line itself is an INFO, but the latency is the bug. Report the gap timestamps and the count of operations that produced it.
- Ignore known-benign noise: ffmpeg `timestamp discontinuity` debug lines (normal for the HLS recorder), `stream file holds Ns, cut needs Ns; trying again next pass` debug lines (normal wait-for-media), and `GET /key/<guid>` → `308` → `GET /key/<guid>/` pairs (the trailing-slash redirect middleware working as designed).

## Write the Findings

Append to `plans/issues.md` under `## Open`, preserving the intro paragraph and the `## Open` heading exactly. Number issues starting at the highest existing number plus one, in the file's established format:

```markdown
### N. [Severity] Title in Title Case

- **Where:** `path:line` (`FunctionName`, the emitting code) and any sibling sites.
- **Problem:** what the code does wrong, in plain terms, with the mechanism.
- **Evidence:** timestamps and counts from the selected logs (a small markdown table is fine), plus the code lines that prove it.
- **Fix:** the suggested direction, and a test that would cover it.
```

Use `[High]` for wrong audio or wrong splices and for performance problems — multi-second startup hangs, per-row async-loop churn, or any latency the logs show is a bug — they are major issues even though no log line is an error, and a performance bug must never be skipped for lack of a matching severity bucket. Use `[Medium]` for wrong log levels or silent fallbacks that hide the real cause, `[Low]` for cosmetic noise. Do not invent issues: if nothing survives triage, leave `plans/issues.md` untouched and say so. If `rumdl` is installed, run `rumdl check plans/issues.md` afterwards (one line per paragraph and per list item, Title Case headings, `_emphasis_`, aligned tables, 4-space nested lists); otherwise skip it and note in the report that the markdown lint was skipped because `rumdl` is not installed.

## Report

Give the user the triage table (every distinct warning/error event, count, verdict), list the excluded SXM network errors and the benign noise, and list the issues written with their numbers. Leave everything uncommitted.
