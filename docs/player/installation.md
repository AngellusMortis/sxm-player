# Installation

`sxm` runs on Python 3.7 or newer, on Linux, macOS, or inside a container
(e.g. Docker). Windows is not supported.

## Requirements

Beyond Python, the player has two non-Python requirements:

- A SiriusXM account with access to online streaming (not just a car-radio
  account)
- [ffmpeg](https://ffmpeg.org/download.html) for decoding and playing the HLS
  streams from SXM

## Stable release

Install from [PyPI](https://pypi.org/project/sxm/) with `pip` — the player
application ships as the `player` extra:

```bash
pip install 'sxm[player]'
```

To use the `sxm` command line application without installing it into a
specific project, use `uv tool` or `pipx`:

```bash
uv tool install 'sxm[player]'
```

Releases are built and uploaded to PyPI automatically by the
[release workflow](https://github.com/AngellusMortis/sxm-player/actions/workflows/release.yml)
whenever a GitHub release is published; see
[Contributing](../contributing.md) for the release process.

## From sources

The sources for `sxm` can be downloaded from the
[GitHub repo](https://github.com/AngellusMortis/sxm-player).

Clone the public repository:

```bash
git clone https://github.com/AngellusMortis/sxm-player.git
cd sxm-player
```

Then install the package from the checkout:

```bash
pip install '.[player]'
```

Or, for a development setup with the test and lint tooling included:

```bash
uv sync --all-groups
```

For day-to-day development the repository's `just` recipes wrap that tooling
(`just install`, `just lint`, `just test`). The lint and test recipes run
`uv` with `--no-sync` to keep the synced environment intact, so re-run
`just install` after pulling dependency changes.

Builds from a git checkout derive their version from git tags via
[hatch-vcs](https://github.com/ofek/hatch-vcs); release versions come from
tagging `vX.Y.Z` in the repository (see [Contributing](../contributing.md)).
