# Known Issues

Verified against a live server on 2026-12-15 while smoke-testing the HLS
proxy; re-verified the lookup behavior on 2026-12-16. All are existing
behavior (present before the hatch-vcs/test-layout chores), so they are
documented here rather than fixed.

Issues are ordered by planned fix order, bottom-up: the last issue to be
fixed is #1, so start at the highest number when picking the next one.

No open issues. The last one, #1 (re-login failing after a session expired,
[GitHub #8](https://github.com/AngellusMortis/sxm-client/issues/8) and
[GitHub #4](https://github.com/AngellusMortis/sxm-client/issues/4)), went away
with the cookie-based Everest login in Phase 2 of the
[edge-gateway modernization](edge-gateway-modernization.md): sessions are
token-based now and renew themselves.
