"""Module entrypoint for sxm."""

from dotenv import load_dotenv

from sxm.cli import main as cli_main


def main():
    """Wrapper around the typer entrypoint"""
    load_dotenv()

    cli_main()


if __name__ == "__main__":
    main()
