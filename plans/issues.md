# Known Issues

Verified against a live server on 2026-12-15 while smoke-testing the HLS
proxy; re-verified the lookup behavior on 2026-12-16. All are existing
behavior (present before the hatch-vcs/test-layout chores), so they are
documented here rather than fixed.

Issues are ordered by planned fix order, bottom-up: the last issue to be
fixed is #1, so start at the highest number when picking the next one.

## 1. Re-login fails after session expiry

- **Upstream:** [GitHub #8](https://github.com/AngellusMortis/sxm-client/issues/8),
  earlier [GitHub #4](https://github.com/AngellusMortis/sxm-client/issues/4),
  fix proposed in [PR #6](https://github.com/AngellusMortis/sxm-client/pull/6)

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
- **Risk:** low; closing GH #4 and GH #8 falls out of the same change.
- **Status note (2026-12-16):** Phase 2 of the edge-gateway modernization
  ([plan](edge-gateway-modernization.md)) removes Everest login entirely
  (no cookies in the edge flow), which supersedes this fix. Until Phase 2
  lands, the one-liner is still the right interim change.
