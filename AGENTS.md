# sxm

Python library and CLI for the SiriusXM internet radio service, published to PyPI as `sxm`, with the supervised player application (`sxm player` / `sxm server`, `player` extra) merged in from the former sxm-player package. Designed for personal use only (see README.md).

## Commands

- `just install` / `just lint` (ruff fix + format, rumdl fix for the Markdown, then ty) / `just lint-check` / `just test` (delegates to `./.bin/test.sh`) / `just build` (sdist + wheel) / `just player` (run the player app) / `just server` (run the HTTP server) / `just ffmpeg` (record a channel via the running proxy) / `just docs` (serve docs with live reload) / `just docs-build` (build docs site) / `just docs-links` (check the built site's internal links with `.bin/check-site-links`; run `just docs-build` first) / `just docs-channels` (regenerate `docs/_data/channels.csv` from the lineup; needs SXM credentials) / `just lock` (recreate `uv.lock` + `pylock.toml`).
- The other recipes run `uv run --no-sync`, so re-run `just install` after pulling dependency changes.
- ALL test runs — local, agent, and CI — go through `./.bin/test.sh` (the `just test` recipe just forwards to it). Global switches (`--ci`, `--no-sxm-creds` (skips the live tests, which otherwise log in to SXM with the credentials in the environment or the repo's `.env`), `--e2e` (opts in live E2E pipeline tests)), path args, and raw pytest args after `--` are accepted; run `./.bin/test.sh --help` for the usage. If you need new test-harness behavior, add it to the script rather than writing a bespoke pytest invocation, and call out the script change in your reply.
- Before finishing a change, `ruff check .`, `ruff format --check .`, `rumdl check .`, `ty check --error-on-warning` and the test suite (via `./.bin/test.sh`) must all pass.
- Do not commit or push unless asked.

## Layout

- `src/sxm/`: client package. `cli.py` is the base `sxm` typer CLI (command groups `channels`: lineup, single channel, `now-playing`; `shows`: single show, `search`; `episodes`: single episode, `search`, `download`; it registers `player`/`server` from `sxm.player.cli` when the player extra is installed). `models.py` pydantic models; `utils.py`; `__main__.py` builds the CLI.
- `src/sxm/api/`: SXM API machinery — `client.py` (sync/async clients), `session.py` (login, authorized requests, clock sync), `catalog.py` (channel lineup), `cache.py` (on-disk lineup cache), `playback.py`, `linear.py` and `xtra.py` (tuning and playlists for live and XTRA channels), `now_playing.py`, `shows.py` and `episode.py` (on-demand search, browse and playback), `hls.py` (playlist parsing, AES-128 decryption), `audio.py` (bitrates, size estimates, download names), `payloads.py` (shared CLI/HTTP JSON builders), `routing.py` (route decorator, trailing-slash middleware, `BaseRequestHandler`), `openapi.py` (hand-maintained OpenAPI 3.0 schema + Swagger UI page, served at `/api/docs/openapi.json` and `/api/docs/`).
- `src/sxm/api/http/`: the proxy. `__init__.py` assembles the app (`make_apis`, `make_http_dispatcher`, `make_http_application`, `run_http_server`); one request handler per module (`channels.py`, `shows.py`, `episodes.py`, `key.py`, `docs.py`); `streaming.py` shared audio-stream helpers.
- `src/sxm/player/`: the player app. `cli.py` is the `sxm player`/`sxm server` commands and `__main__.py` the `python -m sxm.player` alias; `command.py` custom click command; `runner.py` spawns and supervises worker processes; `event_queue.py` event queue; `signals.py` signal handling; `handlers.py` music event handlers; `models.py` pydantic models; `utils.py`; `av.py` (`AvRecorder`, the PyAV demux/mux loop behind the recorders); `debug/` debug player/worker.
- `src/sxm/player/players/`: audio player implementations (`base.py`, `cli.py`).
- `src/sxm/player/workers/`: multiprocessing workers (`hls`, `archiver`, `processor`, `server`, `status`, and `cli` for `CLIPlayerWorker`) on the base classes in `base.py`.
- `tests/`: client pytest suite + sample SXM API JSON fixtures (fixtures live in `tests/conftest.py`); `tests/player/` is the player suite; `tests/test_style.py` checks the suite's own style.
- `docs/`: markdown docs built with zensical (`zensical.toml`) and published to GitHub Pages by `.github/workflows/docs.yml`. `docs/` covers the client (including `docs/http-server.md`, the proxy's internals), `docs/player/` the player app, and `docs/player/architecture/` a page per worker/player class; the API references render via mkdocstrings. `docs/channels.md` renders its tables from `docs/_data/channels.csv` through the `channel_table` macro in `docs/macros.py`; regenerating the CSV means updating the snapshot date on the page in the same change. `docs/usage.md` takes the proxy option defaults from `docs/_data/cli.json`, and `docs/player/usage.md` includes its player class example from `docs/_examples/my_player.py`; tests compare both with the code. Zensical needs py3.12+, so it runs in an isolated uvx py3.13 environment. Root CONTRIBUTING/HISTORY/AUTHORS.md are pulled in with snippet includes.

## Agent scratch space

- `.scratch/` at the repo root is the only place for throwaway agent
  experiments (uv probes, ad-hoc scripts, temp files). It is gitignored.
  Clean it before starting a new task or thread, and at the end of a
  task: `rm -rf .scratch/*`.
- Never put scratch files in `.cache/` or `site/`: zensical owns them
  (`.cache/mkdocstrings.json` cache, `site/` build output).
- The uv global cache is `~/.cache/uv` and the uv tool dir is
  `~/.local/share/uv`; both are in `agent.sandbox_permissions.write_paths`
  in the global and project Zed settings, so `uv run`/`uvx` may write
  there without approval prompts. Do not redirect them into the repo.

## Conventions

- NEVER read `.json` or any other sample/fixture file directly into context (no `read_file` on them, no dumping them into output). If you need their contents, use `terminal` to extract only the specific pieces you need.
- Packages and Python support are frozen (`requires-python >=3.12`). Do not upgrade them; a later pass modernizes dependencies. Never run `uv lock --upgrade` until the freeze lifts.
- Dependency management is `uv`: `uv.lock` is the primary lockfile (committed), `pylock.toml` is the exported PEP 751 lockfile (committed). Refresh via `just lock`, which regenerates both without bumping pins.
- Dev tooling runs on Python 3.15 (see `.python-version`); the package itself still supports >=3.12.
- Lint is `ruff` (select ALL + a documented ignore list for the legacy code), format is `ruff format`, 88 columns. Type check is `ty`, with `import-not-found` ignored until the deps are modernized; remaining suppressions use coded `# type: ignore[ty:...]` comments with a reason. Warning-severity ty diagnostics fail the check (`ty check --error-on-warning`), including unused suppressions (`unused-type-ignore-comment`).
- Tests have one style: a module-level `test_<what>[_<case>]` function with annotated parameters, `-> None` and a one-line `"""Test <what>."""` docstring, and no test classes; a fixture is a `<name>_fixture` function registered with `name="<name>"`; helpers and fixtures are annotated, with the `typing` generics (`Optional`, `List`, `Dict`). ruff's annotation rules are on under `tests/` (off for `src/` until the dep update), and `tests/test_style.py` checks the rest.
- Markdown is formatted and linted by `rumdl` (settings in `pyproject.toml`), which `just lint` applies: one line per paragraph and per list item, Title Case headings, `_emphasis_`, aligned tables and 4-space nested lists. It covers every Markdown file but `HISTORY.md` and `LICENSE.md`, and it checks the relative links and anchors between them.
- Commits follow [Conventional Commits](https://www.conventionalcommits.org): `feat:`, `fix:`, `docs:`, `chore:`, etc.
- The CLI and HTTP API stay in sync: `sxm channels`, `sxm channels {id}` and `sxm channels now-playing {id}` serve the same JSON as their `/api/channels/…` counterparts, built from the shared `sxm.api.payloads` helpers (all mapped to pydantic models). The `/key/{key_id}/` route is the one exception — it stays unprefixed because generated playlists embed absolute `/key/<id>` URIs.
- The endpoint catalog lives in three synced places besides the route table itself: the OpenAPI schema in `sxm.api.openapi` (served at `/api/docs/openapi.json`) and the route tables in `docs/usage.md` and `docs/http-server.md`. The schema and the `docs/usage.md` table document exactly the `/api/` endpoints minus `/api/docs/` itself — the `/key/{key_id}/` route is deliberately absent; `docs/usage.md` covers it as prose instead. The `docs/http-server.md` table lists every route, the key, docs and root redirect routes included. Tests in `tests/test_http.py` pin the schema to the handlers' route tables and both docs tables to them, so any route change must update the schema and both tables with it.
- Every worker class and player class gets a docs page under `docs/player/architecture/` (overview plus a mermaid flow diagram of its inputs/outputs, cross-linked to the pages it interacts with), and the HTTP server's routes/streaming behavior is documented in `docs/http-server.md`. Changes to a worker/player's behavior, events, or file/stream handling must update its page in the same change.
- Packaging is hatch/hatchling (PEP 621 `[project]` metadata); the version comes from git tags via `hatch-vcs` — release by tagging `vX.Y.Z`. There is no `__version__` in the package.
- Root documentation is markdown (README/CONTRIBUTING/HISTORY/AUTHORS.md).
