# Installation

`sxm-player` runs on Python 3.7 or newer, on Linux, macOS, or inside a
container (e.g. Docker). Windows is not supported.

## Requirements

Beyond Python, `sxm-player` has two non-Python requirements:

- A SiriusXM account with access to online streaming (not just a car-radio
  account)
- [ffmpeg](https://ffmpeg.org/download.html) for decoding and playing the HLS
  streams from SXM

## Stable release

Install from [PyPI](https://pypi.org/project/sxm-player/) with `pip`:

```bash
pip install sxm-player
```

To use the `sxm-player` command line application without installing it into a
specific project, use `uv tool` or `pipx`:

```bash
uv tool install sxm-player
```

Releases are built and uploaded to PyPI automatically by the
[release workflow](https://github.com/AngellusMortis/sxm-player/actions/workflows/release.yml)
whenever a GitHub release is published; see
[Contributing](contributing.md) for the release process.

## From sources

The sources for `sxm-player` can be downloaded from the
[GitHub repo](https://github.com/AngellusMortis/sxm-player).

Clone the public repository:

```bash
git clone https://github.com/AngellusMortis/sxm-player.git
cd sxm-player
```

Then install the package from the checkout:

```bash
pip install .
```

Or, for a development setup with the test and lint tooling included:

```bash
uv sync --all-groups
```

For day-to-day development the repository's `just` recipes wrap that tooling
(`just install`, `just lint`, `just test`). If a sibling checkout of
[sxm-client](https://github.com/AngellusMortis/sxm-client) exists at
`../sxm-client`, `just install` additionally layers it on top as an editable
install in place of the released `sxm` package, so client changes are picked
up without cutting a release. The other recipes run `uv` with `--no-sync` to
keep that overlay in place, so re-run `just install` after pulling dependency
changes.

Builds from a git checkout derive their version from git tags via
[hatch-vcs](https://github.com/ofek/hatch-vcs); release versions come from
tagging `vX.Y.Z` in the repository (see [Contributing](contributing.md)).
