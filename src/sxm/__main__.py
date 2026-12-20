"""Module entrypoint for sxm."""

from dotenv import find_dotenv, load_dotenv

from sxm.cli import main as cli_main


def main():
    """Wrapper around the typer entrypoint"""
    # a `.env` in the working directory wins over one beside the install
    load_dotenv(find_dotenv(usecwd=True) or find_dotenv())

    cli_main()


if __name__ == "__main__":
    main()
