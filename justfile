# Zed activates one workspace project's venv for the whole multi-root
# workspace, so VIRTUAL_ENV can point at a sibling project when running
# recipes here. uv ignores a mismatched VIRTUAL_ENV anyway (with a warning);
# clearing it keeps recipes on the project environment regardless of the
# ambient shell.
export VIRTUAL_ENV := ""

# Install the project and all dependency groups into .venv (creates .venv if
# needed). The lint/test recipes run uv with --no-sync to keep the environment
# exactly as this recipe synced it, so re-run this recipe after pulling new
# dependencies.
install:
    #!/usr/bin/env bash
    set -euo pipefail
    uv sync --all-groups

# Lint and autoformat the code and the Markdown, then type check (mutates files).
# Run `just install` first: --no-sync keeps the synced environment intact.
lint:
    uv run --no-sync ruff check --fix .
    # ruff format targets the package floor (py312) via --target-version, not
    # the lint target (py315): py315 would rewrite parenthesized `except`
    # tuples to the 3.14-only unparenthesized form, breaking the floor.
    uv run --no-sync ruff format --target-version py312 .
    uv run --no-sync rumdl check --fix .
    uv run --no-sync ty check --error-on-warning

# Report problems without modifying anything (used by CI).
# Run `just install` first: --no-sync keeps the synced environment intact.
lint-check:
    uv run --no-sync ruff check .
    uv run --no-sync ruff format --target-version py312 --check .
    uv run --no-sync rumdl check .
    uv run --no-sync ty check --error-on-warning

# Run the test suite via the shared test harness (.bin/test.sh); all test
# invocations — local, agent, and CI — go through that script, and new
# harness behavior belongs in the script, not in bespoke pytest calls.
# Extra args pass through: `just test ./tests/test_cli.py`, raw pytest args
# after a `--`: `just test -- --no-cov ./tests/test_cli.py`.
# Requires `just install` first; --no-sync inside the script keeps the
# synced environment intact.
test *ARGS:
    ./.bin/test.sh {{ ARGS }}

# Build the sdist and wheel into dist/
build *ARGS:
    uv build {{ ARGS }}

# Run the sxm player app (needs `sxm auth login` first; extra args pass through:
# `just player --port 8888`)
player *ARGS:
    uv run --no-sync sxm player {{ ARGS }}

# Run the sxm HTTP server without the player (needs `sxm auth login` first; extra args pass through:
# `just server --port 9999`)
server *ARGS:
    uv run --no-sync sxm server {{ ARGS }}

# Run the Discord bot player (needs `sxm auth login` first and a bot token in
# SXM_DISCORD_TOKEN, e.g. via the repo's gitignored `.env`; extra args pass
# through: `just discord --port 8888`)
discord *ARGS:
    uv run --no-sync sxm player --player-class DiscordPlayer {{ ARGS }}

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
    ffmpeg -nostdin -y -i http://127.0.0.1:9999/api/channels/{{ CHANNEL }}/live.$src_ext $opts streams/{{ CHANNEL }}.$out_ext {{ ARGS }}

# Serve the docs site with live reload (extra args pass through: `just docs --port 8000`)
# Run `just install` first: the docs group (zensical + mkdocstrings) is
# synced into .venv; mkdocstrings reads the sources from src/ (paths
# option in zensical.toml), not a wheel
docs *ARGS:
    uv run --no-sync zensical serve {{ ARGS }}

# Build the docs site with zensical (extra args pass through: `just docs-build --strict`)
docs-build *ARGS:
    uv run --no-sync zensical build --clean {{ ARGS }}

# Check the internal links of the built docs site (run `just docs-build` first)
docs-links:
    uv run --script .bin/check-site-links

# Regenerate the channel table data (docs/_data/channels.csv) from the lineup.
# Needs stored credentials (from `sxm auth login`): stdin is closed, so
# missing credentials fail instead of prompting into the file. The lineup is cached
# for a day; point XDG_CACHE_HOME at an empty folder to force a fresh pull.
# Update the snapshot date in docs/channels.md in the same change.
docs-channels:
    uv run --no-sync sxm channels --output csv < /dev/null > docs/_data/channels.csv

# Assemble the versioned docs site (see .bin/publish-docs): `dev` builds
# master and assembles the committed versions from docs/_versions/ into
# site/; a vX.Y.Z tag writes that version's built site into
# docs/_versions/<X.Y.x>/ (what the release workflow runs before
# committing). Requires `just install` first.
docs-publish *ARGS:
    ./.bin/publish-docs {{ ARGS }}

# Recreate the lockfiles (uv.lock + pylock.toml); pass --upgrade to bump versions
lock *ARGS:
    uv lock {{ ARGS }}
    uv export --all-groups --format pylock.toml --output-file pylock.toml
