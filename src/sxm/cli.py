"""Console script for sxm."""

import json
import logging
import sys
from enum import Enum
from typing import List, NoReturn, Optional, Union

import typer
from rich.console import Console
from rich.table import Table

from sxm import (
    QualitySize,
    SXMClient,
    XMLiveChannel,
    XMSong,
)

app = typer.Typer()


class OutputChoice(str, Enum):
    """Format command results are printed in."""

    AUTO = "auto"
    RICH = "rich"
    JSON = "json"


OPTION_USERNAME = typer.Option(
    ..., "--username", "-U", help="SXM username", prompt=True, envvar="SXM_USERNAME"
)
OPTION_PASSWORD = typer.Option(
    ...,
    "--password",
    "-P",
    help="SXM password",
    prompt=True,
    hide_input=True,
    envvar="SXM_PASSWORD",
)
OPTION_VERBOSE = typer.Option(
    False, "--verbose", "-v", help="Enable debug logging", envvar="SXM_DEBUG"
)
OPTION_QUIET = typer.Option(
    False,
    "--quiet",
    "-q",
    help="Reduce logging verbosity (ERROR level)",
    envvar="SXM_QUIET",
)
OPTION_QUALITY = typer.Option(
    QualitySize.LARGE_256k,
    "--quality",
    help="Sets stream quality.",
    envvar="SXM_QUALITY",
)
OPTION_OUTPUT = typer.Option(
    OutputChoice.AUTO,
    "--output",
    "-o",
    help=(
        "Command output format: rich, json, or auto "
        "(rich when attached to a terminal, json otherwise)"
    ),
    envvar="SXM_OUTPUT",
)
ARGUMENT_CHANNEL = typer.Argument(..., help="SXM channel to check")


def _setup_logging(verbose: bool, quiet: bool) -> None:
    if verbose:
        logging.basicConfig(level=logging.DEBUG)
    elif quiet:
        logging.basicConfig(level=logging.ERROR)
    else:
        logging.basicConfig(level=logging.INFO)
        # httpx logs every request at INFO, which drowns out useful output
        logging.getLogger("httpx").setLevel(logging.WARNING)


def _wants_json(output: OutputChoice) -> bool:
    # auto follows the terminal: rich for humans, json for pipes and scripts
    if output == OutputChoice.AUTO:
        return not sys.stdout.isatty()
    return output == OutputChoice.JSON


def _emit_json(payload: Union[dict, list]) -> None:
    typer.echo(json.dumps(payload, indent=2))


def _fail(message: str, output: OutputChoice) -> NoReturn:
    if _wants_json(output):
        _emit_json({"error": message})
    else:
        typer.echo(message, err=True)
    raise typer.Exit(code=1)


@app.command()
def list_channels(
    username: str = OPTION_USERNAME,
    password: str = OPTION_PASSWORD,
    verbose: bool = OPTION_VERBOSE,
    quiet: bool = OPTION_QUIET,
    quality: QualitySize = OPTION_QUALITY,
    output: OutputChoice = OPTION_OUTPUT,
) -> int:
    """Lists all available SXM channels."""

    _setup_logging(verbose, quiet)
    sxm = SXMClient(username, password, quality=quality)
    lineup = list(sxm.channels.values())

    if _wants_json(output):
        _emit_json(
            [
                {
                    "id": channel.id,
                    "number": channel.channel_number,
                    "name": channel.name,
                }
                for channel in lineup
            ]
        )
        return 0

    console = Console(highlight=False)
    table = Table("ID", "Num", "Name")
    for channel in lineup:
        table.add_row(channel.id, str(channel.channel_number), channel.name)
    console.print(table)
    return 0


@app.command()
def now_playing(
    channel_id: str = ARGUMENT_CHANNEL,
    username: str = OPTION_USERNAME,
    password: str = OPTION_PASSWORD,
    verbose: bool = OPTION_VERBOSE,
    quiet: bool = OPTION_QUIET,
    quality: QualitySize = OPTION_QUALITY,
    output: OutputChoice = OPTION_OUTPUT,
) -> int:
    """Gets the currently playing song on a SXM channel."""

    _setup_logging(verbose, quiet)
    sxm = SXMClient(username, password, quality=quality)

    channel = sxm.get_channel(channel_id)
    if channel is None:
        _fail(f"No channel found for '{channel_id}'", output)
    if channel.is_xtra:
        _fail(
            f"'{channel_id}' is an XTRA channel (curated clips streamed "
            "on demand), so it has no live now-playing data",
            output,
        )

    data = sxm.get_now_playing(channel)
    if data is None:
        _fail(f"Could not get live channel data for '{channel_id}'", output)
    try:
        live = XMLiveChannel.from_dict(data)
    except (KeyError, ValueError):
        _fail("Error parsing SXM live channel response", output)

    cut = live.get_latest_cut()
    if cut is None:
        _fail(f"Could not get latest cut for '{channel_id}'", output)

    title = cut.cut.title
    artist = cut.cut.artists[0].name if cut.cut.artists else None
    album = None
    if isinstance(cut.cut, XMSong) and cut.cut.album is not None:
        album = cut.cut.album.title

    if _wants_json(output):
        _emit_json(
            {
                "channel": channel.id,
                "title": title,
                "artist": artist,
                "album": album,
            }
        )
        return 0

    console = Console(highlight=False)
    console.print(f"[bold]Currently playing on {channel.id}[/bold]")
    console.print(f"  [bold]Title:[/bold] {title}")
    if artist is not None:
        console.print(f"  [bold]Artist:[/bold] {artist}")
    if album is not None:
        console.print(f"  [bold]Album:[/bold] {album}")
    return 0


def main(args: Optional[List[str]] = None) -> None:
    """
    Entrypoint for the SXM CLI; `args` defaults to sys.argv[1:], so callers
    (the sxm.player module alias) can dispatch into a subcommand directly.
    """

    app(args=args)


def _player_unavailable() -> None:
    """Stands in for the player commands without the player extra installed."""

    typer.echo(
        "the player and server commands need the 'player' extra: "
        "pip install 'sxm[player]'",
        err=True,
    )
    raise typer.Exit(code=1)


# the player commands live in sxm.player, whose dependencies ship as the
# 'player' extra; without them the `sxm` CLI still works and the commands
# explain how to enable them
try:
    from sxm.player.cli import main as player_main
    from sxm.player.cli import server as server_main
    from sxm.player.command import ConfigCommandClass
except ImportError:
    app.command(name="player")(_player_unavailable)
    app.command(name="server")(_player_unavailable)
else:
    app.command(
        name="player",
        cls=ConfigCommandClass,
        context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    )(player_main)
    app.command()(server_main)


if __name__ == "__main__":
    main()
