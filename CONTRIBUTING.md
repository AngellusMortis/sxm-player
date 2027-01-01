# Contributing

Bug reports, fixes, features and docs are all welcome. Report a bug or propose a feature in the [issue tracker](https://github.com/AngellusMortis/sxm-player/issues).

## Set Up

You need [uv](https://docs.astral.sh/uv/) and [just](https://just.systems/). The dev tools run on Python 3.15 (`.python-version`), and uv downloads it when it is missing. `ffmpeg` is only needed for the `just ffmpeg` record check and the test fixtures.

Fork the repo, clone your fork and install it:

```shell
git clone git@github.com:your_name_here/sxm-player.git
cd sxm-player
just install
```

`just install` creates `.venv` and installs the project with every dependency group. The other recipes do not sync the environment, so run it again after pulling a dependency change.

## Develop

| Recipe                        | Does                                                                                       |
| ----------------------------- | ------------------------------------------------------------------------------------------ |
| `just lint`                   | Fixes and formats the code with ruff and the Markdown with rumdl, then type checks with ty |
| `just lint-check`             | Runs the same checks without changing a file                                               |
| `just test`                   | Runs the test suite                                                                        |
| `just test tests/test_cli.py` | Runs one test file                                                                         |
| `just player`                 | Runs `sxm player` from the checkout, with any options you add                              |
| `just server`                 | Runs `sxm server` from the checkout, with any options you add                              |
| `just docs`                   | Serves the docs site with live reload                                                      |
| `just docs-build --strict`    | Builds the docs site into `site/`, as CI does                                              |
| `just docs-links`             | Checks the internal links of the built site, as CI does                                    |

`just --list` prints every recipe.

CI runs the lint checks (`ruff check`, `ruff format --check`, `rumdl check` and `ty check --error-on-warning`), the test suite and a package build on every pull request.

## Tests

Every test run goes through `./.bin/test.sh`, and `just test` passes its arguments to it. New harness behavior goes in that script.

- The suite runs with network access blocked, and a test that takes longer than 10 seconds fails.
- The live tests are the exception. They log in to SXM, and they run only when stored credentials exist (from `sxm auth login`). `just test --no-sxm-creds` skips them.
- `just test --e2e` adds the live end-to-end pipeline tests, which take about 15 seconds each.
- pytest's own options go after `--`: `just test -- -k lineup`.

The suite has one style:

- A test is a module-level function, `test_<what>[_<case>]`, with annotated parameters, `-> None` and a one-line `"""Test <what>."""` docstring. There are no test classes.
- A fixture is a `<name>_fixture` function registered with `@pytest.fixture(name="<name>")`.
- Helpers and fixtures are annotated too. Annotations use the `typing` generics (`Optional`, `List`, `Dict`).

ruff checks the annotations, and `tests/test_style.py` checks the rest.

## Docs

The docs site is built from the Markdown under `docs/` with zensical (`zensical.toml`). `just lint` formats the Markdown with rumdl: one line per paragraph and per list item, Title Case headings, `_emphasis_` and aligned tables.

- The API reference pages render the docstrings of the public names, so a docstring there is reference text.
- `CONTRIBUTING.md`, `AUTHORS.md` and `HISTORY.md` are included into the site from the repo root, so a link in them is an absolute URL. `just docs-links` finds a relative one in the built site.
- `docs/channels.md` builds its tables from `docs/_data/channels.csv`. `just docs-channels` regenerates that file from the lineup and needs stored credentials (from `sxm auth login`). Update the snapshot date on the page in the same change.
- The proxy option defaults on the usage page come from `docs/_data/cli.json`, and the player class example on the player usage page is `docs/_examples/my_player.py`. Tests hold both to the code.

## Pull Requests

A pull request needs:

- **Tests** for the change, with `just lint-check` and `just test` passing.
- **Docs in the same change.** Update the page under `docs/` that covers the command, option or behavior, and:
    - for an HTTP route, the OpenAPI schema in `src/sxm/api/openapi.py` and the route tables in `docs/usage.md` and `docs/http-server.md`. Tests fail when the routes, the schema and the two tables disagree.
    - for a worker or player class, its page under `docs/player/architecture/`.
- **The CLI and the HTTP API in sync.** `sxm channels`, `sxm shows` and `sxm episodes` build their JSON with the same helpers as the `/api/` routes (`src/sxm/api/payloads.py`), so a payload change lands in both.
- **[Conventional Commits](https://www.conventionalcommits.org) messages**: `feat:`, `fix:`, `docs:`, `chore:` and so on.
- **Code that works on Python 3.12 and above.**

## Releasing

For maintainers. The version comes from git tags through hatch-vcs: there is no `__version__` to bump, and the new version is whatever `vX.Y.Z` you tag.

Releases are cut by the [Cut Release workflow](https://github.com/AngellusMortis/sxm-player/actions/workflows/release.yml) (GitHub → Actions → Cut Release → Run workflow):

1. Leave the `version` input empty to bump per the conventional commits since the latest tag (`feat` → minor, `BREAKING CHANGE` → major, otherwise patch), or enter an explicit `X.Y.Z` to override the bump.

2. The workflow generates the changelog section for the new version with [git-cliff](https://git-cliff.org) (pinned to v2.14.2), commits it to `HISTORY.md` on `master`, tags that exact commit, and creates the GitHub release with the generated section as its body.

3. The release fires the [PyPI publish workflow](https://github.com/AngellusMortis/sxm-player/blob/master/.github/workflows/pypi.yml), which builds the package and publishes it to PyPI. The same commit also carries the new version's built docs site in `docs/_versions/<X.Y.x>/` (overwriting the existing minor on a patch release, creating a new folder for a new minor/major), so the docs deploy with the next master push: `docs.yml` assembles the committed versions plus a fresh dev build and publishes them to GitHub Pages.

Manual tagging remains a fallback: push the changelog entry by hand, then `git tag vX.Y.Z && git push --tags` and publish a GitHub release for the tag (the release body does not matter to the automation).

The workflow uses [trusted publishing](https://docs.pypi.org/trusted-publishers/) (OIDC), so no PyPI API token is involved. It depends on a trusted publisher registered on PyPI (owner `AngellusMortis`, repository `sxm-player`, workflow `pypi.yml`, environment `pypi`) and a matching `pypi` environment in the repo settings. If the workflow fails with a trusted publishing error, check that both sides still agree on those four values.
