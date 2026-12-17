# Zed activates one workspace project's venv for the whole multi-root
# workspace, so VIRTUAL_ENV can point at ../sxm-player when running recipes
# here. uv ignores a mismatched VIRTUAL_ENV anyway (with a warning); clearing
# it keeps recipes on the project environment regardless of the ambient shell.
export VIRTUAL_ENV := ""

# Install the project and all dependency groups into .venv (creates .venv if needed)
install:
    uv sync --all-groups

# Lint the devcontainer Dockerfile with Docker's build checks (no image is built)
docker-lint:
    docker buildx build --check --file .devcontainer/Dockerfile .

# Lint and autoformat the code, then type check (mutates files)
lint: docker-lint
    uv run ruff check --fix .
    uv run ruff format .
    uv run ty check --error-on-warning

# Report problems without modifying anything (used by CI)
lint-check: docker-lint
    uv run ruff check .
    uv run ruff format --check .
    uv run ty check --error-on-warning

# Run the test suite (extra args pass through: `just test -k foo`).
# Coverage always rides along via the pytest addopts in pyproject.toml.
# A full run (no extra args) erases the coverage data first so --cov-append
# starts from a clean slate; targeted runs keep appending so partial coverage
# accumulates across them.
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
        uv run coverage erase
    fi
    status=0
    uv run pytest {{ ARGS }} || status=$?
    uv run python -c "from coverage_rich.report import report; report()"
    exit $status

# Build the sdist and wheel into dist/
build *ARGS:
    uv build {{ ARGS }}

# Run the HLS proxy server; prompts for credentials unless SXM_USERNAME/SXM_PASSWORD
# are set (extra args pass through: `just serve --port 8888 --quality MEDIUM`)
serve *ARGS:
    uv run sxm server {{ ARGS }}

# Record a channel through the running proxy (`just serve`) to
# output/<channel>.mp3; CHANNEL is the channel's id, name, number, or GUID;
# FORMAT is hls (segmented .m3u8 playlist) or aac (continuous ADTS stream);
# extra args pass through to ffmpeg (`just ffmpeg nitro -t 30`,
# `just ffmpeg octane aac -t 30`)
ffmpeg CHANNEL="octane" FORMAT="hls" *ARGS:
    #!/usr/bin/env bash
    set -euo pipefail
    case "{{ FORMAT }}" in
        hls) ext="m3u8" ;;
        aac) ext="aac" ;;
        *) echo "unknown FORMAT '{{ FORMAT }}' (expected 'hls' or 'aac')" >&2; exit 1 ;;
    esac
    mkdir -p output
    ffmpeg -y -i http://127.0.0.1:9999/{{ CHANNEL }}.$ext {{ ARGS }} -f mp2 output/{{ CHANNEL }}.mp3

# Serve the docs site with live reload (extra args pass through: `just docs --port 8000`)
# zensical and the API-reference toolchain need py3.11+, so they run in an
# isolated uvx environment instead of the frozen py3.9 dev toolchain;
# mkdocstrings reads the sources from src/ (paths option), not a built wheel
docs *ARGS:
    uvx --python 3.13 --from zensical --with mkdocstrings --with mkdocstrings-python --with pandas --with tabulate zensical serve {{ ARGS }}

# Build the docs site with zensical (extra args pass through: `just docs-build --strict`)
docs-build *ARGS:
    uvx --python 3.13 --from zensical --with mkdocstrings --with mkdocstrings-python --with pandas --with tabulate zensical build --clean {{ ARGS }}

# Recreate the lockfiles (uv.lock + pylock.toml); pass --upgrade to bump versions
lock *ARGS:
    uv lock {{ ARGS }}
    uv export --all-groups --format pylock.toml --output-file pylock.toml
