# Passwordless Auth Plan

One-time interactive device link so `sxm` / `sxm player` never asks for or stores a SiriusXM email/password, and stays logged in indefinitely (like a Sonos speaker). The user opens one URL in a browser, signs in however they like (password, OTP, passkey — never seen by our code), and the CLI finishes linking on its own.

## Goals

1. **Never handle the account password.** No prompt, no env var requirement, no storage. The user's browser holds the login session; the app only receives device/session tokens.
2. **Stay logged in "forever".** Automatic refresh with rotating tokens; no re-prompting in normal use.
3. **Dead-simple UX:** run `sxm login`, open the printed URL, sign in, done.
4. **Backwards compatible.** Existing `--username` / `--password` / env vars and the public `SXMSession(username, password)` API keep working.
5. Frozen dependency set (Python ≥3.12; `str | None`, `tuple[...]`, and `timedelta` throughout; new code stdlib-only except `httpx`, already a dependency).

## Non-Goals

- Official OIDC/OAuth/API keys — SXM does not offer them (verified: no `/.well-known/*`, no authorize/token endpoints; `session/v1/oauth/auth-code` exists but needs a server-side-allowlisted `clientId` with no way to obtain one).
- Storing or refreshing the account password.
- Supporting the broken standard device-authorization flow (`device-authorization/sessions/create` returns a deterministic 500 on the current gateway build; a Gateway regression as of 2026-12-17). Revisit only if SXM fixes it and it offers something the Sonos flow lacks.

## Verified Flow (Sonos Device Linking)

All endpoints on `https://api.edge-gateway.siriusxm.com`, verified live end to end 2026-12-18:

1. `POST /device/v2/devices` — body `{devicePlatform: "web-desktop", deviceAttributes: {browser: {…}}, grantVersion: "v2", tenant: "sxm"}` → `{deviceId, grant (~30d), refreshGrant (~6mo), …}`.
2. `POST /session/v1/sessions/anonymous` (Bearer device grant, empty body) → `{accessToken (~3h)}` + `Set-Cookie: sxm-refresh-token` (ignore cookie).
3. `POST /session/v1/sonos/link-codes/generate` `{householdId: <uuid>}` (Bearer anon token) → `{linkCode, linkDeviceId}`.
4. **User** opens `https://care.siriusxm.com/phx-wc/onboarding/device-linking/login?activationcode=<CODE>&vendor=sonos` and signs in. The page calls `POST /session/v1/sonos/link-codes/authorize` `{"linkCode": CODE}` with their browser-authenticated token.
5. Poll `POST /session/v1/sonos/sessions/create` `{householdId, linkCode, linkDeviceId}` (Bearer the **same** anon token). Pending returns `401 tokenServicesTeam.sessionService.unauthorized`; success returns `{accessToken (~3h), accessTokenId, refreshToken (1y), refreshTokenExpiresAt, …}`. The access token is a `device.platform: "sonos"` JWT with roles `[authenticated, identity]`.
6. `POST /session/v1/sonos/sessions/refresh` (empty body, Bearer the Sonos refresh token) → new `accessToken` + **rotated** `refreshToken`, each with a fresh 1-year expiry. Confirmed live; treat as single-use/rotating.
7. `POST /device/v2/grant/refresh` (no auth, body = stored `refreshGrant`) → renewed device grant (~6mo). Run occasionally, not per request.

The resulting Sonos token works with the existing API surface unchanged — verified with the real library: `iter_channels` catalog and `tune_source` playback both succeed.

## Critical Quirks Learned During Testing

- **Care-page bug:** the base device-linking page (`/onboarding/device-linking`) reads `activationcode` then navigates to the login step with `queryParams: {activationCode: …}` — dropping `vendor=sonos`. The login page then falls back to `user-codes/authorize`, which rejects a link code and displays "Your activation code has expired". **Always generate the `/login` route URL with both params**; never the base URL.
- **Poll state is 401**, not an `invalid-link-code` error. Anything other than 200/401 (or repeated 401 past timeout) is a real failure.
- **Link-code TTL is short** (observed expiry after a few minutes of inattention). Regenerate on expiry rather than showing a dead code.
- `sessions/create` requires all three body fields (`householdId`, `linkCode`, `linkDeviceId`) or fails with a misleading `invalid-link-code`.
- Sonos refresh is `/session/v1/sonos/sessions/refresh` — not `/session/v1/sessions/refresh` (cookie-based, for web sessions).
- Creating a **new anonymous session on the same device grant invalidates the previous anon token** (401). Keep exactly one live anon token per device during the link, or register a fresh device per attempt.
- `sessions/refresh` rotates: persist the new refresh token before anything else; retries after a failed write are unrecoverable.

## Storage and Token Lifecycle

- Credential file: `$XDG_CONFIG_HOME/sxm/credentials.json` (fallback `~/.config/sxm/credentials.json`), same XDG-resolution pattern as `src/sxm/api/cache.py` (`_cache_root` checks `XDG_CACHE_HOME` absolute, else `~/.cache`). Mode `0600`, atomic write (`tempfile` in the same dir + `chmod` + `os.replace`). Once `plans/storage-backend.md` lands, this moves to `SecretsBackend` (`secrets/credentials.json` under `SXM_DATA_DIR/secrets`, default `platformdirs.user_data_dir("sxm-player")/secrets`); the `0600` file / `0700` dir contract is unchanged.
- Contents: device grant + expiry, `refreshGrant` + expiry, `householdId`, `linkDeviceId`, current Sonos refresh token + expiry, cached access token + expiry. **No username, email, or password.**
- Access token: on startup or when within a renewal margin (~2 min, existing `TOKEN_RENEW_MARGIN`) → `/session/v1/sonos/sessions/refresh`, store both new tokens atomically. On mid-flight 401, existing retry in `SXMSession.request` already clears the token and re-enters `_get_token`, which becomes a refresh.
- Refresh failure (rejected/expired refresh token) → clear cached access token, log an actionable "run `sxm login`" message, return None.
- Device-grant refresh: when `deviceGrantExpiresAt` is near (e.g. inside 7 days), call `/device/v2/grant/refresh` once and persist the result. Failure is non-fatal while the session refresh token is valid.
- Concurrency: player workers and server processes can each construct a session. Rotation means two processes refreshing concurrently could race. Options to settle in implementation: file lock (`fcntl.flock`) around load-refresh-persist, or re-read the file before every refresh and only use the stored refresh token if the cached access token still covers this process (prefer the latter if simple; the server is one process, the player spawns workers that may not all need API auth — check wiring).

## Integration

- **`src/sxm/api/credentials.py`** — `Credentials` pydantic model (like the models in `src/sxm/models.py`), XDG path helper, load/save/delete, atomic write, redacted `__repr__`/logging.
- **`src/sxm/api/linking.py`** — link-flow helper: register device, anon session, generate code, build the care-page `/login` URL, poll `sessions/create` (e.g. every 3s, overall timeout ~10 min), regenerate the code on expiry, return the session tokens. Generic over an injected HTTP client so tests use the existing fake-transport pattern.
- **`src/sxm/api/session.py`** — `SXMSession` gains an optional passwordless mode (a keyword-only constructor argument, e.g. `credentials: Credentials | None = None`) that sources tokens from `Credentials` instead of the password chain. `SXMSession.__init__(username, password, user_agent=None, *, metronome=True)` and the async `request(method, path, json_body, max_attempts=3)` / `_get_token(max_attempts=3)` / `_authenticate()` signatures are unchanged. The existing `_authenticate()` password path stays as-is for legacy callers.
- **`src/sxm/cli.py`** — new top-level `login` / `logout` commands registered on the cyclopts `App` alongside `channels`, `shows`, and `episodes` (the CLI is cyclopts, not typer/click):
    - `login` prints "Open this URL and sign in" + the care-page URL;
    - polls until linked, then saves credentials and prints the path;
    - Ctrl+C exits cleanly (optionally refresh the code on a keypress? no — just regenerate automatically on TTL expiry and reprint the new URL);
    - `logout` deletes the credential file;
    - credential resolution order for existing commands: explicit `--username`/`--password` (the `OPTION_USERNAME` / `OPTION_PASSWORD` cyclopts options) or env vars → stored credentials if present → current prompt (`_resolve_credentials` / `_prompt_credentials` in `cli.py` / `player/cli.py`).
- **`src/sxm/player/cli.py`** — same credential resolution (the `username` / `password` `OPTION_*` cyclopts options on `main` / `server` stay optional when stored credentials exist, since `main` already prompts via `_prompt_credentials` when they are unset), so `sxm player` / `sxm server` run with no auth flags after one `sxm login`. `spawn_sxm_worker` forwards `username` / `password` positionally, so a passwordless `main` must resolve credentials once and pass them through unchanged.
- **Docs** — `docs/usage.md` (new `login`/`logout`, credential precedence), `docs/player/usage.md` (no password needed), `docs/api.md` (new public pieces), `README.md` auth paragraph. Note the `/login` route quirk and that this is an undocumented internal API that could change.
- Cleanup session support is **not** in scope; the API exposes `GET /dmp/v1/connected-devices` and `POST /dmp/v1/sessions/revoke` (body shape unconfirmed) if a future `sxm logout --revoke` is wanted. Never call `/session/v1/sessions/revoke/all` — it kills the user's browser session too.

## Tests

All runs go through `./.bin/test.sh`, plus `ruff check .`, `ruff format --check .`, `ty check --error-on-warning`.

- `tests/test_credentials.py` — path resolution (XDG set/unset/relative), atomic write, file mode, corrupt/missing file, round-trip. Tests follow the suite style: module-level `test_<what>[_<case>]` functions, annotated `-> None`, one-line docstrings, `typing` generics (`Optional`, `List`, `Dict`).
- `tests/test_linking.py` — fake transport: happy path (401 then 200), code expiry → regenerate, timeout, non-401 error surfaces.
- `tests/test_session_credentials.py` — refresh on expiry and on 401, rotated token persisted, refresh failure disables auth gracefully, device-grant refresh threshold logic, password path untouched.
- `tests/test_cli.py` — `sxm login` against a faked transport, `sxm logout`, credential precedence (flags/env beat stored file), existing password prompt tests still green.

## Phased Implementation

1. `credentials.py` + tests (storage, atomicity, mode).
2. `linking.py` + tests (flow, polling, regeneration).
3. `sxm login` / `sxm logout` CLI + tests.
4. `SXMSession` passwordless mode: refresh, rotation, retry-on-401, device-grant refresh + tests.
5. Player CLI credential resolution.
6. Docs + full lint/test pass.

## Risks / Open Questions

- **Unofficial API:** the Sonos linking endpoints are an internal SXM API; they can change without notice. Keep the flow isolated in `linking.py` so breakage is a contained fix, and surface a clear error.
- **Token scope:** the linked identity is a Sonos-platform token. Works for catalog, playback, and metadata today; if SXM later restricts profile/account endpoints by platform, note it.
- **Link-code TTL value** is not published; the regeneration loop makes the exact number irrelevant, but measure it during implementation to pick a sane poll timeout.
- **Refresh rotation race** across processes sharing a credential file (decided above: settle with a lock or re-read-and-reuse strategy).
- **`sessions/create` session accumulation:** every linked session appears in `dmp/v1/connected-devices`; repeated testing leaves entries. Not user-visible in normal use (one link per install), but worth noting in docs if a user wants to revoke.
