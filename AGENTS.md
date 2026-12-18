# sxm

Python library and CLI for the SiriusXM internet radio service, published to
PyPI as `sxm`, with the supervised player application (`sxm player` /
`sxm server`, `player` extra) merged in from the former sxm-player package.
Designed for personal use only (see README.md).

## Commands

- `just install` / `just lint` (ruff fix + format, then ty) /
  `just lint-check` / `just test` (delegates to `./.bin/test.sh`) /
  `just build` (sdist + wheel) /
  `just player` (run the player app) / `just server` (run the HTTP
  server) / `just ffmpeg` (record a
  channel via the running proxy) / `just docs` (serve docs with live reload) /
  `just docs-build` (build docs site) / `just lock` (recreate `uv.lock` +
  `pylock.toml`).
- The other recipes run `uv run --no-sync`, so re-run `just install` after
  pulling dependency changes.
- ALL test runs — local, agent, and CI — go through `./.bin/test.sh` (the
  `just test` recipe just forwards to it). Global switches (`--ci`,
  `--no-sxm-creds`, `--e2e` (opts in live E2E pipeline tests)), path args,
  and raw pytest args after `--` are accepted; run `./.bin/test.sh --help`
  for the usage. If you need new test-harness behavior, add it to the script
  rather than writing a bespoke pytest invocation, and call out the script
  change in your reply.
- Before finishing a change, `ruff check .`, `ruff format --check .`,
  `ty check --error-on-warning` and the test suite (via `./.bin/test.sh`)
  must all pass.
- `just docker-lint` runs ONLY when a change affects the container
  (`.devcontainer/Dockerfile`, system requirements, Python dependency
  changes). Code-only changes never need it.
- Do not commit or push unless asked.

## Layout

- `src/sxm/`: client package. `cli.py` is the base `sxm` typer CLI
  (`channels` command group: lineup, single channel, `now-playing`; it
  registers `player`/`server` from `sxm.player.cli` when the player extra is
  installed). `models.py` pydantic models; `utils.py`; `__main__.py` builds the
  CLI.
- `src/sxm/api/`: SXM API machinery — `client.py` (sync/async clients),
  `session.py`, `playback.py`, `now_playing.py`, `xtra.py`, `payloads.py`
  (shared CLI/HTTP JSON builders), `routing.py` (route decorator, trailing-slash
  middleware, `BaseRequestHandler`), `http.py` (proxy handler/server),
  `openapi.py` (hand-maintained OpenAPI 3.0 schema + Swagger UI page,
  served at `/api/docs/openapi.json` and `/api/docs/`).
- `src/sxm/player/`: the player app. `cli.py` is the `sxm player`/`sxm server`
  commands and `__main__.py` the `python -m sxm.player` alias; `command.py`
  custom click command; `runner.py` spawns and supervises worker processes;
  `queue.py` event queue + signal handling; `handlers.py` music event
  handlers; `models.py` pydantic models; `utils.py`; `debug/` debug
  player/worker.
- `src/sxm/player/players/`: audio player implementations (`base.py`, `cli.py`).
- `src/sxm/player/workers/`: multiprocessing workers (`hls`, `archiver`,
  `processor`, `server`, `status`).
- `tests/`: client pytest suite + sample SXM API JSON fixtures (fixtures live
  in `tests/conftest.py`); `tests/player/` is the player suite.
- `docs/`: markdown docs built with zensical (`zensical.toml`) and published
  to GitHub Pages by `.github/workflows/docs.yml`. `docs/` covers the client
  (including `docs/http-server.md`, the proxy's internals), `docs/player/`
  the player app, and `docs/player/architecture/` a page per worker/player
  class; the API references render via
  mkdocstrings. Zensical needs py3.11+, so it runs in an isolated uvx
  py3.13 environment, outside the frozen py3.9 toolchain. Root
  README/CONTRIBUTING/HISTORY/AUTHORS.md are pulled in with snippet includes.

## Conventions

- NEVER read `.json` or any other sample/fixture file directly into context
  (no `read_file` on them, no dumping them into output). If you need their
  contents, use `terminal` to extract only the specific pieces you need.

- Packages and Python support are frozen (`requires-python >=3.7`, py3.9-era
  pins in `uv.lock`/`pylock.toml`). Do not upgrade them; a later pass
  modernizes dependencies. Never run `uv lock --upgrade` until the freeze
  lifts.
- Dependency management is `uv`: `uv.lock` is the primary lockfile (committed),
  `pylock.toml` is the exported PEP 751 lockfile (committed). Refresh via
  `just lock`, which regenerates both without bumping pins.
- Dev tooling runs on Python 3.9 (see `.python-version`); the package itself
  still supports >=3.7.
- Lint is `ruff` (select ALL + a documented ignore list for the legacy code),
  format is `ruff format`, 88 columns. Type check is `ty`, with
  `import-not-found` ignored until the deps are modernized; remaining
  suppressions use coded `# type: ignore[ty:...]` comments with a reason.
  Warning-severity ty diagnostics fail the check (`ty check
--error-on-warning`), including unused suppressions
  (`unused-type-ignore-comment`).
- Commits follow [Conventional Commits](https://www.conventionalcommits.org):
  `feat:`, `fix:`, `docs:`, `chore:`, etc.
- The CLI and HTTP API stay in sync: `sxm channels`, `sxm channels {id}` and
  `sxm channels now-playing {id}` serve the same JSON as their
  `/api/channels/…` counterparts, built from the shared `sxm.api.payloads`
  helpers (all mapped to pydantic models). The `/key/{key_id}/` route is the
  one exception — it stays unprefixed because generated playlists embed
  absolute `/key/<id>` URIs.
- The endpoint catalog lives in two synced places besides the route table
  itself: the OpenAPI schema in `sxm.api.openapi` (served at
  `/api/docs/openapi.json`) and the route table in `docs/usage.md`. The
  schema documents exactly the `/api/` endpoints minus `/api/docs/`
  itself — the `/key/{key_id}/` route is deliberately absent; docs cover it
  as prose instead. A test in `tests/test_http.py` pins the schema to the
  handler's route table, so any route change must update the schema and
  `docs/usage.md` with it.
- Every worker class and player class gets a docs page under
  `docs/player/architecture/` (overview plus a mermaid flow diagram of its
  inputs/outputs, cross-linked to the pages it interacts with), and the HTTP
  server's routes/streaming behavior is documented in
  `docs/http-server.md`. Changes to a worker/player's behavior, events, or
  file/stream handling must update its page in the same change.
- Packaging is hatch/hatchling (PEP 621 `[project]` metadata); the version
  comes from git tags via `hatch-vcs` — release by tagging `vX.Y.Z`. There is
  no `__version__` in the package.
- Root documentation is markdown (README/CONTRIBUTING/HISTORY/AUTHORS.md).
