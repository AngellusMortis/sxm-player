"""Module entrypoint for sxm."""

import typer
from dotenv import load_dotenv

from sxm.cli import main as cli_main


def main():
    """Wrapper around typer entrypoint"""
    load_dotenv()

    typer.run(cli_main)


if __name__ == "__main__":
    main()
