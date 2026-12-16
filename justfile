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

# Run the test suite (extra args pass through: `just test -k foo`)
test *ARGS:
    uv run pytest {{ ARGS }}

# Build the sdist and wheel into dist/
build *ARGS:
    uv build {{ ARGS }}

# Recreate the lockfiles (uv.lock + pylock.toml); pass --upgrade to bump versions
lock *ARGS:
    uv lock {{ ARGS }}
    uv export --all-groups --format pylock.toml --output-file pylock.toml
