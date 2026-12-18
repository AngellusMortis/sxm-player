# Installation

`sxm` runs on Python 3.7 or newer, on Linux, macOS, or inside a container
(e.g. Docker). Windows is not supported.

## Stable release

Install from [PyPI](https://pypi.org/project/sxm/) with `pip`:

```bash
pip install sxm
```

The player application — the supervised `sxm player` and `sxm server`
commands — needs the `player` extra:

```bash
pip install 'sxm[player]'
```

To use the `sxm` command line application without installing it into a
specific project, use `uv tool` or `pipx`:

```bash
uv tool install 'sxm[player]'
```

The core package needs no external binaries. `ffmpeg` is only required by
the `player` extra, for playing and archiving streams; the proxy (HLS
playlists, the continuous AAC stream, metadata) works without it. The one
exception on the proxy is `/api/channels/<channel>/live.mp3` and
`live.m4a` (and the episode `stream.m4a`/`stream.mp3` routes), which need
`ffmpeg` on the server for the MP3 transcode and the M4A remux — without
it those routes answer `404` (see [Streams](usage.md#streams)). The plain
`live.aac` stream works without `ffmpeg`.

Releases are built and uploaded to PyPI automatically by the
[release workflow](https://github.com/AngellusMortis/sxm-player/actions/workflows/release.yml)
whenever a GitHub release is published; see
[Contributing](contributing.md) for the release process.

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

Builds from a git checkout derive their version from git tags via
[hatch-vcs](https://github.com/ofek/hatch-vcs); release versions come from
tagging `vX.Y.Z` in the repository.
