"""Console script for sxm."""

import json
import logging
import sys
from enum import Enum
from typing import List, NoReturn, Optional, Set, Tuple, Union

import click
import typer
from rich.console import Console
from rich.table import Table
from typer.core import TyperGroup

from sxm import QualitySize, SXMClient, XMChannel
from sxm.api import (
    channel_payload,
    channels_payload,
    now_playing_payload,
)

app = typer.Typer()


class OutputChoice(str, Enum):
    """Format command results are printed in."""

    AUTO = "auto"
    RICH = "rich"
    JSON = "json"


# commands that print the lineup or one channel resolve their own
# credentials, so their options prompt when missing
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
# the `channels` group's own options sit in front of its subcommands, so
# they cannot prompt (a prompt would fire even for `channels
# now-playing`, which carries its own credentials); the group resolves
# missing values itself instead
OPTION_USERNAME_OPTIONAL = typer.Option(
    None, "--username", "-U", help="SXM username", envvar="SXM_USERNAME"
)
OPTION_PASSWORD_OPTIONAL = typer.Option(
    None,
    "--password",
    "-P",
    help="SXM password",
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


def _resolve_credentials(
    username: Optional[str], password: Optional[str]
) -> Tuple[str, str]:
    """Prompts for whichever credential the options left unset"""

    if username is None:
        username = typer.prompt("Username")
    if password is None:
        password = typer.prompt("Password", hide_input=True)
    return username, password


def _group_options(group: click.Group) -> Tuple[Set[str], Set[str]]:
    """
    Splits a group's own options into value-taking names and flags

    Covers every spelling click accepts: the primary and secondary
    names of each option (`--username` and `-U`), with or without an
    `=`-joined value
    """

    value_takers: Set[str] = set()
    flags: Set[str] = set()
    for param in group.params:
        if isinstance(param, click.Option):
            opts = list(param.opts) + list(param.secondary_opts)
            if param.is_flag:
                flags.update(opts)
            else:
                value_takers.update(opts)
    return value_takers, flags


def _first_positional_token(group: click.Group, args: List[str]) -> Optional[str]:
    """
    Finds the first bare token of a group invocation

    Skips the group's own value-taking options (`-U name`, `--quality X`),
    `--x=y` spellings, flags and anything after a `--` separator, so the
    first token left over is either a subcommand name, a channel id or
    nothing at all.
    """

    value_takers, flags = _group_options(group)

    index = 0
    while index < len(args):
        item = args[index]
        if item == "--":
            following = args[index + 1 :]
            return following[0] if following else None
        if item.startswith("--") and "=" in item:
            index += 1
        elif item in value_takers:
            index += 2
        elif item in flags or (item.startswith("-") and item != "-"):
            # a flag, or an option this group does not declare; both are
            # a single token, and anything that could swallow a channel
            # id belongs to a subcommand past the one being looked for
            index += 1
        else:
            return item
    return None


def _hoist_group_options(group: click.Group, args: List[str]) -> List[str]:
    """
    Moves the group's own options in front of the first positional

    click stops parsing a group's options at the first positional and
    hands the rest to subcommand resolution, so `sxm channels octane
    --output json` would die on `--output` before the group ever runs.
    Reordering the tokens keeps every spelling working without changing
    what click sees.
    """

    value_takers, flags = _group_options(group)
    hoisted: List[str] = []
    rest: List[str] = []

    index = 0
    while index < len(args):
        item = args[index]
        if item == "--":
            rest.extend(args[index:])
            break
        if not item.startswith("-") or item == "-":
            rest.append(item)
            index += 1
            continue

        name = item.split("=", 1)[0]
        if name in value_takers:
            if "=" in item:
                hoisted.append(item)
                index += 1
            elif index + 1 < len(args):
                hoisted.extend((item, args[index + 1]))
                index += 2
            else:
                hoisted.append(item)
                index += 1
        elif name in flags:
            hoisted.append(item)
            index += 1
        else:
            # a subcommand's option or an unknown flag: leave it in
            # place for subcommand resolution or click's error
            rest.append(item)
            index += 1

    if not hoisted:
        return args
    return hoisted + rest


class ChannelsGroup(TyperGroup):
    """
    Dispatches `sxm channels` between its subcommands and bare channel ids

    `sxm channels` prints the lineup, `sxm channels {id}` prints one
    channel and `sxm channels now-playing {id}` runs a subcommand — but
    click parses the group's arguments before it can tell those apart.
    When the first positional token names a subcommand, the channel id
    argument is set aside for that parse so it does not eat the
    subcommand's name.
    """

    def parse_args(self, ctx: click.Context, args: List[str]) -> List[str]:
        first = _first_positional_token(self, args)
        if first in self.commands:
            arguments = [
                param for param in self.params if not isinstance(param, click.Argument)
            ]
            original = self.params
            self.params = arguments
            try:
                return super().parse_args(ctx, args)
            finally:
                self.params = original
        return super().parse_args(ctx, _hoist_group_options(self, args))


channels_app = typer.Typer(cls=ChannelsGroup)


@channels_app.callback(invoke_without_command=True)
def channels(
    ctx: typer.Context,
    channel_id: Optional[str] = typer.Argument(
        None, help="SXM channel to show; without one, lists the whole lineup"
    ),
    username: Optional[str] = OPTION_USERNAME_OPTIONAL,
    password: Optional[str] = OPTION_PASSWORD_OPTIONAL,
    verbose: bool = OPTION_VERBOSE,
    quiet: bool = OPTION_QUIET,
    quality: QualitySize = OPTION_QUALITY,
    output: OutputChoice = OPTION_OUTPUT,
) -> None:
    """Lists the SXM channel lineup, or shows one channel"""

    # a subcommand carries its own options and logging setup; the group
    # only runs itself for the lineup and single-channel views
    if ctx.invoked_subcommand is not None:
        return

    _setup_logging(verbose, quiet)
    username, password = _resolve_credentials(username, password)
    sxm = SXMClient(username, password, quality=quality, channel_cache=True)

    if channel_id is not None:
        channel = sxm.get_channel(channel_id)
        if channel is None:
            _fail(f"No channel found for '{channel_id}'", output)

        payload = channel_payload(channel)
        if _wants_json(output):
            _emit_json(payload)
        else:
            console = Console(highlight=False)
            table = Table("Field", "Value")
            for key, entry in payload.items():
                shown = json.dumps(entry) if isinstance(entry, (dict, list)) else entry
                table.add_row(key, str(shown))
            console.print(table)
        return

    raw_channels = sxm.get_channels(xtra_channels=True)
    if _wants_json(output):
        _emit_json(channels_payload(raw_channels))
        return

    console = Console(highlight=False)
    table = Table("ID", "Num", "Name")
    for raw_channel in raw_channels:
        channel = XMChannel.from_dict(raw_channel)
        table.add_row(channel.id, str(channel.channel_number), channel.name)
    console.print(table)


@channels_app.command("now-playing")
def now_playing(
    channel_id: str = ARGUMENT_CHANNEL,
    username: str = OPTION_USERNAME,
    password: str = OPTION_PASSWORD,
    verbose: bool = OPTION_VERBOSE,
    quiet: bool = OPTION_QUIET,
    quality: QualitySize = OPTION_QUALITY,
    output: OutputChoice = OPTION_OUTPUT,
) -> None:
    """Gets the currently playing song on a SXM channel."""

    _setup_logging(verbose, quiet)
    sxm = SXMClient(username, password, quality=quality, channel_cache=True)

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
        payload = now_playing_payload(channel, data)
    except (KeyError, ValueError):
        _fail("Error parsing SXM live channel response", output)
    if payload is None:
        _fail(f"Could not get latest cut for '{channel_id}'", output)

    if _wants_json(output):
        _emit_json(payload)
        return

    console = Console(highlight=False)
    console.print(f"[bold]Currently playing on {payload['channel_id']}[/bold]")
    console.print(f"  [bold]Title:[/bold] {payload['title']}")
    if payload["artist"] is not None:
        console.print(f"  [bold]Artist:[/bold] {payload['artist']}")
    if payload["album"] is not None:
        console.print(f"  [bold]Album:[/bold] {payload['album']}")


app.add_typer(channels_app, name="channels")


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
