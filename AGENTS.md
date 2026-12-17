# sxm-client

Personal SiriusXM internet-radio client library (`sxm`), published to PyPI.
Designed for personal use only (see README.md).

## Commands

- `just install` / `just lint` (ruff fix + format, then ty + Dockerfile build checks) /
  `just lint-check` /
  `just test` (runs the pytest suite) / `just build` (sdist + wheel) /
  `just docs` (serve docs with live reload) / `just docs-build` (build docs site) /
  `just lock` (recreate `uv.lock` + `pylock.toml`).
- Before finishing a change, `ruff check .`, `ruff format --check .`, `ty check`
  and `just docker-lint` must all pass, and `just test` must pass.
- Do not commit or push unless asked.

## Layout

- `src/sxm/`: package. `client.py` the SXM API clients (sync `SXMClient` and
  `SXMClientAsync`), built on `session.py` (HTTP session, login, clock sync),
  `catalog.py` (channel catalog), `playback.py`, `linear.py` and `xtra.py`
  (stream playback), and `now_playing.py` (live metadata); `http.py` the HLS
  proxy server; `models.py` pydantic models; `utils.py` shared helpers;
  `cli.py` typer CLI and `__main__.py` builds it (`sxm` entry point).
- `tests/`: pytest suite + sample SXM API JSON fixtures (fixtures live in
  `tests/conftest.py`).
- `docs/`: markdown docs built with zensical (`zensical.toml`) and published to
  GitHub Pages by `.github/workflows/docs.yml`. The API reference renders via
  mkdocstrings. Zensical needs py3.11+, so it runs in an isolated uvx py3.13
  environment, outside the frozen py3.9 toolchain. Root
  README/CONTRIBUTING/HISTORY/AUTHORS.md are pulled in with snippet includes.

## Conventions

- Packages and Python support are frozen (`requires-python >=3.7`, py3.9-era pins
  in `uv.lock`/`pylock.toml`). Do not upgrade them; a later pass modernizes
  dependencies. Never run `uv lock --upgrade` until the freeze lifts.
- Dependency management is `uv`: `uv.lock` is the primary lockfile (committed),
  `pylock.toml` is the exported PEP 751 lockfile (committed). Refresh via
  `just lock`, which regenerates both without bumping pins.
- Dev tooling runs on Python 3.9 (see `.python-version`); the package itself
  still supports >=3.7.
- Lint is `ruff` (select ALL + a documented ignore list for the legacy code), format
  is `ruff format`, 88 columns. Type check is `ty`, with `import-not-found`
  ignored until the deps are modernized; remaining suppressions use coded
  `# type: ignore[ty:...]` comments with a reason. Warning-severity ty
  diagnostics fail the check (`ty check --error-on-warning`), including
  unused suppressions (`unused-type-ignore-comment`).
- Commits follow [Conventional Commits](https://www.conventionalcommits.org):
  `feat:`, `fix:`, `docs:`, `chore:`, etc.
- Packaging is hatch/hatchling (PEP 621 `[project]` metadata); the version
  comes from git tags via `hatch-vcs` — release by tagging `vX.Y.Z`. There is
  no `__version__` in the package.
- Root documentation is markdown (README/CONTRIBUTING/HISTORY/AUTHORS.md).
