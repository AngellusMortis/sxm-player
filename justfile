# Zed activates one workspace project's venv for the whole multi-root
# workspace, so VIRTUAL_ENV can point at ../sxm-client when running recipes
# here. uv ignores a mismatched VIRTUAL_ENV anyway (with a warning); clearing
# it keeps recipes on the project environment regardless of the ambient shell.
export VIRTUAL_ENV := ""

# Install the project and all dependency groups into .venv (creates .venv if
# needed). A sibling ../sxm-client checkout is layered on top as an editable
# install, so local client changes are picked up without cutting a release.
# The lint/test recipes run uv with --no-sync to keep that overlay in place,
# so re-run this recipe after pulling new dependencies.
install:
    #!/usr/bin/env bash
    set -euo pipefail
    uv sync --all-groups
    if [ -f ../sxm-client/pyproject.toml ]; then
        # --no-deps keeps the environment on the locked versions: the
        # client's runtime deps already ride along in this lock via the sxm
        # release. --python targets the interpreter uv just synced, wherever
        # UV_PROJECT_ENVIRONMENT put it (devcontainer: /app, host: .venv)
        PYBIN="$(uv run --no-sync python -c 'import sys; print(sys.executable)')"
        uv pip install --python "$PYBIN" --no-deps -e ../sxm-client
        echo "installed ../sxm-client as an editable overlay"
    else
        echo "no ../sxm-client checkout; using the sxm release from the lockfile"
    fi

# Lint the devcontainer Dockerfile with Docker's build checks (no image is built)
docker-lint:
    docker buildx build --check --file .devcontainer/Dockerfile .

# Lint and autoformat the code, then type check (mutates files).
# Run `just install` first: --no-sync preserves a local editable sxm overlay.
lint: docker-lint
    uv run --no-sync ruff check --fix .
    uv run --no-sync ruff format .
    uv run --no-sync ty check --error-on-warning

# Report problems without modifying anything (used by CI).
# Run `just install` first: --no-sync preserves a local editable sxm overlay.
lint-check: docker-lint
    uv run --no-sync ruff check .
    uv run --no-sync ruff format --check .
    uv run --no-sync ty check --error-on-warning

# Run the test suite (extra args pass through: `just test -k foo`).
# Coverage always rides along via the pytest addopts in pyproject.toml.
# A full run (no extra args) erases the coverage data first so --cov-append
# starts from a clean slate; targeted runs keep appending so partial coverage
# accumulates across them.
# Requires `just install` first; --no-sync preserves a local sxm overlay.
# pytest-rich's live display replaces pytest's terminal summary, which hides
# pytest-cov's report on a terminal — the data file is still written, so the
# recipe prints it with coverage-rich instead, even when tests fail.
# coverage-rich 0.2.0's CLI never registers a report command (only
# `config show`), so the recipe calls its report function directly; this
# also skips the CLI's typer deprecation warning.
test *ARGS:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ -z "{{ ARGS }}" ]; then
        uv run --no-sync coverage erase
    fi
    status=0
    uv run --no-sync pytest {{ ARGS }} || status=$?
    uv run --no-sync python -c "from coverage_rich.report import report; report()"
    exit $status

# Build the sdist and wheel into dist/
build *ARGS:
    uv build {{ ARGS }}

# Run the sxm-player proxy server; prompts for credentials unless
# SXM_USERNAME/SXM_PASSWORD are set (extra args pass through:
# `just player --port 8888`)
player *ARGS:
    uv run --no-sync sxm-player {{ ARGS }}

# Record a channel through the running proxy (`just player`) keeping
# the source AAC audio: hls splices the segmented playlist into
# streams/<channel>.m4a and aac copies the continuous ADTS stream to
# streams/<channel>.aac; CHANNEL is the channel's id, name, number, or
# GUID; extra args pass through to ffmpeg (`just ffmpeg nitro -t 30`,
# `just ffmpeg octane aac -t 30`)
ffmpeg CHANNEL="octane" FORMAT="hls" *ARGS:
    #!/usr/bin/env bash
    set -euo pipefail
    case "{{ FORMAT }}" in
        hls) src_ext="m3u8"; out_ext="m4a"; opts="-c:a copy -bsf:a aac_adtstoasc" ;;
        aac) src_ext="aac"; out_ext="aac"; opts="-c:a copy" ;;
        *) echo "unknown FORMAT '{{ FORMAT }}' (expected 'hls' or 'aac')" >&2; exit 1 ;;
    esac
    mkdir -p streams
    ffmpeg -nostdin -y -i http://127.0.0.1:9999/{{ CHANNEL }}.$src_ext $opts streams/{{ CHANNEL }}.$out_ext {{ ARGS }}

# Serve the docs site with live reload (extra args pass through: `just docs --port 8000`)
# zensical and the API-reference toolchain need py3.11+, so they run in an
# isolated uvx environment instead of the frozen py3.9 dev toolchain;
# mkdocstrings reads the sources from the repo root (paths option), not a wheel
docs *ARGS:
    uvx --python 3.13 --from zensical --with mkdocstrings --with mkdocstrings-python zensical serve {{ ARGS }}

# Build the docs site with zensical (extra args pass through: `just docs-build --strict`)
docs-build *ARGS:
    uvx --python 3.13 --from zensical --with mkdocstrings --with mkdocstrings-python zensical build --clean {{ ARGS }}

# Recreate the lockfiles (uv.lock + pylock.toml); pass --upgrade to bump versions
lock *ARGS:
    uv lock {{ ARGS }}
    uv export --all-groups --format pylock.toml --output-file pylock.toml
