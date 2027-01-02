#!/usr/bin/env bash
# Shared test harness for sxm. ALL test runs (local, agent, CI) go
# through this script. New harness behavior belongs here, never in a
# bespoke pytest invocation.
#
# Usage:
#   ./.bin/test.sh                          # full suite (erases coverage first)
#   ./.bin/test.sh --ci                     # CI mode: verbose, no rich, forces CI=true
#   ./.bin/test.sh --verbose                # verbose plain output (-v, no rich)
#   ./.bin/test.sh --no-sxm-creds           # hide SXM credentials from live tests
#   ./.bin/test.sh --no-rich                # plain pytest output (no rich reporter)
#   ./.bin/test.sh --e2e                     # opt in to live E2E pipeline tests
#                                           #   (needs SXM creds; skips without)
#   ./.bin/test.sh --python 3.12             # run on another supported version
#                                           #   (re-syncs .venv on it first)
#   ./.bin/test.sh --coverage-markdown       # branch coverage as markdown
#                                           #   (--cov-branch +
#                                           #   --cov-report=markdown:coverage.md)
#   ./.bin/test.sh ./tests/test_cli.py       # targeted pytest paths
#   ./.bin/test.sh -- --no-cov ./tests/test_cli.py   # raw pytest args after `--`
#
# Contract: exporting SXM_NO_CREDS=1 makes _find_credentials() in
# tests/player/test_metronome_baseline.py return None before it checks the
# stored credentials, so live (credential-gated) tests skip instead
# of picking up local credentials.
#
# Auth isolation contract: every test run must NEVER touch the default
# profile's auth store. The autouse _hermetic_storage fixture pins
# SXM_PROFILE=test and tmp storage roots for all non-live tests; live
# tests read credentials only from the isolated `e2e` profile store via
# the profile-scoped backend (see plans/auth-profiles.md).
#
# * --e2e exports SXM_E2E=1, which opts in to the live E2E pipeline tests
#   in tests/player/test_e2e_pipeline.py (they take ~15s each and hit the
#   real SXM API). Credentials are still required; without them the tests
#   skip.
#
# Notes:
# * pytest runs with `uv run --no-sync`, so it requires `just install` first
#   and keeps the synced environment intact. `--python X` re-syncs `.venv`
#   on X first (the only way to switch interpreters: `--no-sync` ignores
#   `.python-version`), so it is the supported way to run the suite on
#   every supported version.
# * --rich lives here instead of pyproject addopts: pytest-rich's reporter
#   and traceback renderer are on for local runs by default, and drop off
#   for --no-rich, --verbose, and --ci (its traceback rendering has crashed
#   on failures before, and verbose/plain output is easier to debug from).
# * --ci runs the suite verbosely (-v) with plain output so the GitHub log
#   lists every test as it runs; it does NOT add --rich.
# * --ci does NOT strip credentials (CI may inject them as secrets later);
#   pair it with --no-sxm-creds for a credential-free CI run.
# * --coverage-markdown adds --cov-branch and a markdown report
#   (coverage.md); CI passes it only on the default (3.15) Python job so
#   the step summary carries one canonical report.
# * A full run (no path args, nothing after `--`) erases coverage data first
#   so --cov-append in the pytest addopts starts clean; targeted runs keep
#   appending so partial coverage accumulates across them.
# * pytest-rich hides pytest-cov's terminal report, so the coverage-rich
#   report is printed after pytest finishes — even on failure, preserving
#   the pytest exit status.
# * Before `--`, only the flags above and positional pytest paths are
#   accepted. Other pytest options (e.g. `-k foo`) must go after `--`.

set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo"

usage() {
    # print the leading comment block (everything between the shebang and
    # the first executable line) as the help text
    awk 'NR == 1 { next } /^#/ { sub(/^# ?/, ""); print; next }
         /^$/ { print; next } { exit }' "${BASH_SOURCE[0]}"
}

CI_MODE=0
STRIP_CREDS=0
E2E=0
RICH=1
VERBOSE=0
PYTHON_VERSION=""
COVERAGE_MARKDOWN=0
paths=()
pytest_args=()

while [ $# -gt 0 ]; do
    case "$1" in
        --ci)
            CI_MODE=1
            # CI wants maximal debuggability from the log: every test
            # named, plain tracebacks, no rich rendering
            VERBOSE=1
            RICH=0
            ;;
        --verbose)
            # verbose debugging output; rich's compact reporter hides
            # per-test detail, so it comes off with it
            VERBOSE=1
            RICH=0
            ;;
        --no-sxm-creds) STRIP_CREDS=1 ;;
        --e2e) E2E=1 ;;
        --no-rich) RICH=0 ;;
        --coverage-markdown) COVERAGE_MARKDOWN=1 ;;
        --python)
            shift
            PYTHON_VERSION="$1"
            ;;
        -h | --help)
            usage
            exit 0
            ;;
        --)
            shift
            pytest_args=("$@")
            break
            ;;
        -*)
            echo "unknown flag: $1 (pytest options must go after --)" >&2
            usage >&2
            exit 2
            ;;
        *) paths+=("$1") ;;
    esac
    shift
done

if [ -n "$PYTHON_VERSION" ]; then
    # switch .venv to this interpreter; pytest below still uses --no-sync
    uv sync --all-groups --python "$PYTHON_VERSION"
fi

if [ "$CI_MODE" -eq 1 ]; then
    export CI=true
fi

if [ "$STRIP_CREDS" -eq 1 ]; then
    export SXM_NO_CREDS=1
fi

if [ "$E2E" -eq 1 ]; then
    export SXM_E2E=1
fi

args=()
if [ "$RICH" -eq 1 ]; then
    args+=(--rich)
fi
if [ "$VERBOSE" -eq 1 ]; then
    args+=(-v)
fi
if [ "$COVERAGE_MARKDOWN" -eq 1 ]; then
    args+=(--cov-branch --cov-report=markdown:coverage.md)
fi
if [ "${#paths[@]}" -gt 0 ]; then
    args+=("${paths[@]}")
fi
if [ "${#pytest_args[@]}" -gt 0 ]; then
    args+=("${pytest_args[@]}")
fi

# Full-suite runs start coverage from scratch so --cov-append does not mix
# in data from earlier targeted runs.
if [ "${#paths[@]}" -eq 0 ] && [ "${#pytest_args[@]}" -eq 0 ]; then
    uv run --no-sync coverage erase
fi

status=0
uv run --no-sync pytest "${args[@]}" || status=$?

# Skipped when the run disabled coverage and wrote no data file (--no-cov);
# without this guard a stale .coverage from an earlier run would print a
# misleading report.
no_cov=0
for arg in "${pytest_args[@]}"; do
    if [ "$arg" = "--no-cov" ]; then
        no_cov=1
    fi
done
if [ "$no_cov" -eq 0 ] && [ -e .coverage ]; then
    # coverage-rich 0.2.0's CLI never registers a report command (only
    # `config show`), so call its report function directly; this also skips
    # the CLI's typer deprecation warning.
    uv run --no-sync python -c "from coverage_rich.report import report; report()"
fi

exit $status
