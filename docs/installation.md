# Installation

`sxm` runs on Python 3.12 or newer, on Linux, macOS, or inside a container (e.g. Docker). Windows is not supported.

## Requirements

- A SiriusXM account with access to online streaming, not only a car-radio account.
- PyAV (`av`), which bundles libav* — no `ffmpeg` binary needed for the runtime. `ffmpeg` is only needed for the `just ffmpeg` record check and the test fixtures.

## Install

Install from [PyPI](https://pypi.org/project/sxm-player/):

```bash
pip install sxm-player
```

That installs the Python clients, the proxy as a library, the `sxm server` command, and the `sxm channels`, `sxm shows` and `sxm episodes` commands. `sxm player` and `sxm db` need the `player` extra:

```bash
pip install 'sxm-player[player]'
```

To get the `sxm` command without installing it into a project, use `uv tool` or `pipx`:

```bash
uv tool install 'sxm-player[player]'
```

## From Source

```bash
git clone https://github.com/AngellusMortis/sxm-player.git
cd sxm-player
pip install .
```

For a development setup, see [Contributing](contributing.md).

Continue to [Usage](usage.md).
