"""Module entrypoint for sxm.player; an alias of the `sxm player` command."""

from __future__ import annotations

import sys

from sxm.cli import main


def start() -> None:
    """Runs the `sxm player` command with this module's argv."""

    main(args=["player", *sys.argv[1:]])


if __name__ == "__main__":
    start()
