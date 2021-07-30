# Install the project and all extras into .venv (creates .venv if needed)
install:
    uv sync --all-extras

# Lint and autoformat the code, then type check (mutates files)
lint:
    uv run ruff check --fix .
    uv run ruff format .
    uv run ty check

# Report problems without modifying anything (used by CI)
lint-check:
    uv run ruff check .
    uv run ruff format --check .
    uv run ty check

# Run the test suite (extra args pass through: `just test -k foo`)
test *ARGS:
    uv run pytest {{ ARGS }}

# Build the sdist and wheel into dist/
build *ARGS:
    uv build {{ ARGS }}

# Recreate the lockfiles (uv.lock + pylock.toml); pass --upgrade to bump versions
lock *ARGS:
    uv lock {{ ARGS }}
    uv export --all-extras --format pylock.toml --output-file pylock.toml
