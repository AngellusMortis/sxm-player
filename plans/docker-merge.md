# Merging `sxm-docker` into `sxm-player`

Move the `sxm-docker` repo (a 923-byte `Dockerfile` + `start.sh`, 2021) into this package as one global image, `angellusmortis/sxm`, built with the conventions from `ark-operator` and `automatron-mcp/mcp`.

## Baseline

`sxm-docker` is a `python:3.9.6-slim-buster` image that `pip install`s three separate distributions (`sxm==0.2.8`, `sxm-player==0.2.5`, `sxm-discord==0.2.5`) and runs `start.sh`, which picks a mode from env vars: `SXM_DISCORD_TOKEN` → `sxm_discord.DiscordPlayer`, `SXM_ARCHIVE` → `CLIPlayer` + `SXM_OUTPUT_FOLDER=/output`, else the bare `sxm-player` proxy on port 9999. Two workflows publish `angellusmortis/sxm-player` (stable) and `:unstable` (git HEAD).

## The Gap

The world moved on: one distribution (`sxm-player`, PyPI), PyAV instead of ffmpeg, `sxm server`/`sxm player` split, `sxm player` as the supervised entry point, and CI/Buildx conventions (pinned base tags, `uv sync --frozen`, multi-stage `dev`/`prod`, QEMU multi-arch, GHCR + provenance attestation). The old image installs three packages, needs ffmpeg for the proxy, and runs the proxy from a shell script.

## Goals

1. One image: `angellusmortis/sxm` (GHCR mirror `ghcr.io/angellusmortis/sxm`), no `sxm-player`/`sxm-discord` images.
2. Modern build: pinned `python:3.15.x-slim-trixie`, `uv sync --frozen --no-dev --no-editable`, non-root user, `HEALTHCHECK`, multi-arch `linux/amd64,linux/arm64`, `uv` from `ghcr.io/astral-sh/uv:0.14.0`.
3. One entrypoint: `sxm player` (supervised) with env-driven mode selection (Discord token → `DiscordPlayer`; `SXM_ARCHIVE` → `CLIPlayer`; else `sxm server`), no ffmpeg binary, `VOLUME ["/var/lib/sxm-player", "/var/cache/sxm-player"]` — the storage roots (`SXM_DATA_DIR` / `SXM_CACHE_DIR`), see below.
4. CI: build on every push/PR (load only), publish on `v*.*.*` tags only, with `docker/metadata-action` + Buildx cache + provenance attestation.
5. `sxm-docker` repo archived after the merge.

## Non-Goals

- A separate `unstable` image — `:latest` tracks `master`, semver tags track releases, matching `automatron-mcp`'s single-image model.
- Supporting `sxm`/`sxm-player`/`sxm-discord` 0.2.x pins or ffmpeg in the image.
- Docker Compose for the bot — `docs/docker.md` shows `docker run` only.

## Phased Implementation

### Phase 1 — Dockerfile (Ark-Operator + Automatron-Mcp Conventions)

1. `Dockerfile` at repo root, `# syntax=docker/dockerfile:1`:
    - `base`: `python:3.15.3-slim-trixie`, `PYTHONDONTWRITEBYTECODE=1`, `UV_PROJECT_ENVIRONMENT=/opt/venv`, `UV_PYTHON_DOWNLOADS=never`, `UV_NO_CACHE=1`, uv from `ghcr.io/astral-sh/uv:0.14.0`, `git` via apt cache mount (hatch-vcs needs it), non-root user `sxm` (uid 1000).
    - `dev` stage: `uv sync --frozen --all-groups --no-editable` from `pyproject.toml`/`uv.lock`/`README.md` only (no source), source bind-mounted at runtime, `USER sxm`.
    - `prod` stage: `uv sync --frozen --no-dev --all-groups --no-editable` + copy `src/sxm`, `USER sxm`, `VOLUME ["/var/lib/sxm-player", "/var/cache/sxm-player"]`, `EXPOSE 9999/tcp`, `ENTRYPOINT ["/entrypoint"]`, `HEALTHCHECK` on `http://localhost:9999/` (curl, `--start-period`). Note: `--no-dev` drops the default groups, so `--all-groups` is what installs the opt-in `redis` and `kubernetes` groups (otherwise the Redis/Valkey and Kubernetes backends are unusable);
    - `.dockerignore`: everything except `.git`, `.dockerignore`, `.python-version`, `Dockerfile`, `pyproject.toml`, `uv.lock`, `pylock.toml`, `README.md`, `src`, `docs`, `tests`.
2. `.docker/entrypoint.sh` (replaces `start.sh`): `set -euo pipefail`, `SXM_HOST=0.0.0.0` default; first, set the storage roots only when unset (never override a user-provided value): `SXM_DATA_DIR=${SXM_DATA_DIR:-/var/lib/sxm-player}` and `SXM_CACHE_DIR=${SXM_CACHE_DIR:-/var/cache/sxm-player}` (exported). Then `SXM_DISCORD_TOKEN` → `exec sxm player DiscordPlayer --token "$SXM_DISCORD_TOKEN"`; `SXM_ARCHIVE` → `exec sxm player CLIPlayer --channel-id "$SXM_ARCHIVE"` (no `--output-folder`: the player defaults to `SXM_DATA_DIR/files`, and the flag halts the run after migrating); else `exec sxm server`. `exec` so signals reach Python.

### Phase 2 — CI

1. `.github/workflows/container.yml` (modelled on `automatron-mcp`'s `container-mcp.yml` + `ark-operator`'s `release.yml`):
    - `on: push` (paths: `Dockerfile`, `.docker/**`, `pyproject.toml`, `uv.lock`, `src/**`), `pull_request`, `tags: ['v*.*.*']`, `workflow_dispatch`.
    - `fetch-depth: 0` (hatch-vcs), QEMU + Buildx, `docker/metadata-action` for tags/labels (`latest` on `master`, semver on tags), GHCR login, `docker/build-push-action@v7` with `platforms: linux/amd64,linux/arm64`, `cache-from/to: type=gha`, `push` only on tags, `target: prod`.
    - Second job on tags: `actions/attest-build-provenance` for the digest.
2. Delete `docker-stable.yml`/`docker-unstable.yml` from `sxm-docker`.

### Phase 3 — Docs & Retirement

1. `docs/docker.md`: install/pull, the three modes (proxy, archiver, Discord bot) with `docker run` examples, env var table (`SXM_USERNAME`, `SXM_PASSWORD`, `SXM_HOST`, `SXM_PORT`, `SXM_ARCHIVE`, `SXM_DISCORD_TOKEN`, `SXM_DATA_DIR`, `SXM_CACHE_DIR`, `SXM_STORAGE_BACKEND`), and both volumes documented: `/var/lib/sxm-player` (data: `files/archive|streams|processed` plus `secrets/`; mount as `-v sxm-data:/var/lib/sxm-player`) and `/var/cache/sxm-player` (cache: `channels/*.json`; mount as `-v sxm-cache:/var/cache/sxm-player`), noting the entrypoint defaults the env vars to these paths only when unset. Note `archive`/`streams` always use the filesystem backend (ignoring `SXM_STORAGE_BACKEND`); only `processed` respects it. Link from `README.md` and `docs/index.md`.
2. `HISTORY.md`: entry for the merge.
3. Archive the `sxm-docker` GitHub repo.

## Tests

- `docker build --target dev` and `docker build --target prod` in CI (load only on PRs).
- Smoke test in `container.yml`: run the image with `SXM_USERNAME`/`SXM_PASSWORD` unset and assert it exits non-zero on the credential prompt, and with `SXM_HOST` set it binds 9999 — or, if smoke tests prove flaky in CI, a local-only `just docker` recipe.
- Existing suite unchanged: `./.bin/test.sh`, `ruff`, `rumdl`, `ty`.
