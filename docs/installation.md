# Installation

`sxm` runs on Python 3.11 or newer, on Linux, macOS, or inside a container (e.g. Docker). Windows is not supported.

## Requirements

- A SiriusXM account with access to online streaming, not only a car-radio account.
- [ffmpeg](https://ffmpeg.org/download.html) on the `PATH`, for the features in this table. Everything else works without it.

| Feature                                                          | Without `ffmpeg`                                                |
| ---------------------------------------------------------------- | --------------------------------------------------------------- |
| `sxm player`                                                     | Nothing is recorded, archived or spliced                        |
| The `live.m4a`, `live.mp3`, `stream.m4a` and `stream.mp3` routes | The route answers `404`                                         |
| `sxm episodes download` as `m4a` or `mp3`                        | The download fails, and a download with no `--format` saves AAC |

## Install

Install from [PyPI](https://pypi.org/project/sxm/):

```bash
pip install sxm
```

That installs the Python clients, the proxy as a library, and the `sxm channels`, `sxm shows` and `sxm episodes` commands. `sxm server` and `sxm player` need the `player` extra:

```bash
pip install 'sxm[player]'
```

To get the `sxm` command without installing it into a project, use `uv tool` or `pipx`:

```bash
uv tool install 'sxm[player]'
```

## From Source

```bash
git clone https://github.com/AngellusMortis/sxm-player.git
cd sxm-player
pip install '.[player]'
```

For a development setup, see [Contributing](contributing.md).

Continue to [Usage](usage.md).
