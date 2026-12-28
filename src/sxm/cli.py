"""Console script for sxm."""

from __future__ import annotations

import csv
import io
import json
import logging
import pathlib
import shutil
import subprocess
import sys
import textwrap
import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, NoReturn, Self

import click
import typer
from rich.console import Console
from rich.progress import (
    BarColumn,
    Progress,
    ProgressColumn,
    Task,
    TaskID,
    TimeElapsedColumn,
)
from rich.table import Table
from rich.text import Text
from typer.core import TyperGroup
from typing_extensions import override  # noqa: UP035  # typing.override is 3.12+, floor is 3.11

from sxm import QualitySize, SXMClient, XMChannel
from sxm.api import (
    StreamSegment,
    channel_payload,
    channels_payload,
    decrypt_segment,
    episode_filename,
    episode_payload,
    filter_items_by_channel,
    m4a_file_command,
    mp3_bitrate,
    mp3_file_command,
    now_playing_payload,
    parse_stream_playlist,
    show_detail_payload,
    show_payload,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import TracebackType

ERROR_CSV_LINEUP_ONLY = "csv output is only available for the channel lineup"

app = typer.Typer()


class OutputChoice(StrEnum):
    """Format command results are printed in."""

    AUTO = "auto"
    RICH = "rich"
    JSON = "json"


class ChannelsOutputChoice(StrEnum):
    """Format `sxm channels` results are printed in."""

    AUTO = "auto"
    RICH = "rich"
    JSON = "json"
    CSV = "csv"


class DownloadFormat(StrEnum):
    """Container an episode download is saved in."""

    M4A = "m4a"
    MP3 = "mp3"
    AAC = "aac"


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
    False,  # noqa: FBT003  # typer.Option default
    "--verbose",
    "-v",
    help="Enable debug logging",
    envvar="SXM_DEBUG",
)
OPTION_QUIET = typer.Option(
    False,  # noqa: FBT003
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
# only the lineup has a csv form, so the `channels` group takes its own
# choices and click rejects csv on every other command
OPTION_CHANNELS_OUTPUT = typer.Option(
    ChannelsOutputChoice.AUTO,
    "--output",
    "-o",
    help=(
        "Command output format: rich, json, or auto (rich when attached to a "
        "terminal, json otherwise); csv prints the lineup as CSV"
    ),
    envvar="SXM_OUTPUT",
)
ARGUMENT_CHANNEL = typer.Argument(..., help="SXM channel to check")
OPTION_DOWNLOAD_FORMAT = typer.Option(
    None,
    "--format",
    help=(
        "Audio format to save: m4a, mp3 or aac (defaults to m4a, or aac when "
        "ffmpeg is not installed; m4a and mp3 require ffmpeg)"
    ),
)


def _setup_logging(*, verbose: bool, quiet: bool) -> None:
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


def _emit_json(payload: dict[str, Any] | list[Any]) -> None:
    typer.echo(json.dumps(payload, indent=2))


def _emit_lineup_csv(raw_channels: list[dict[str, Any]]) -> None:
    """Print the lineup as CSV, one channel per row in lineup order."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(("channel_number", "name", "channel_id", "type"))
    for raw_channel in raw_channels:
        channel = XMChannel.from_dict(raw_channel)
        if channel.is_xtra:
            channel_type = "xtra"
        elif channel.ip_only:
            channel_type = "streaming"
        else:
            channel_type = "satellite"
        writer.writerow(
            (channel.channel_number, channel.name, channel.id, channel_type)
        )
    typer.echo(buffer.getvalue(), nl=False)


def _fail(message: str, output: OutputChoice) -> NoReturn:
    if _wants_json(output):
        _emit_json({"error": message})
    else:
        typer.secho(message, fg=typer.colors.RED, err=True)
    raise typer.Exit(code=1)


def _resolve_channel_filter(
    sxm: SXMClient, channel_id: str | None, output: OutputChoice
) -> XMChannel | None:
    """Resolve the optional `--channel-id` filter to an XMChannel."""
    if channel_id is None:
        return None
    channel = sxm.get_channel(channel_id)
    if channel is None:
        _fail(f"No channel found for '{channel_id}'", output)
    return channel


def _resolve_credentials(username: str | None, password: str | None) -> tuple[str, str]:
    """
    Prompt for whichever credential the options left unset.

    Prompts go to stderr so a `--output json` run piped to `jq` still
    parses cleanly when credentials are prompted for.
    """
    if username is None:
        username = typer.prompt("Username", err=True)
    if password is None:
        password = typer.prompt("Password", hide_input=True, err=True)
    return username, password


def _group_options(group: click.Group) -> tuple[set[str], set[str]]:
    """
    Split a group's own options into value-taking names and flags.

    Covers every spelling click accepts: the primary and secondary
    names of each option (`--username` and `-U`), with or without an
    `=`-joined value
    """
    value_takers: set[str] = set()

    flags: set[str] = set()
    for param in group.params:
        if isinstance(param, click.Option):
            opts = list(param.opts) + list(param.secondary_opts)
            if param.is_flag:
                flags.update(opts)
            else:
                value_takers.update(opts)
    return value_takers, flags


def _first_positional_token(group: click.Group, args: list[str]) -> str | None:
    """
    Find the first bare token of a group invocation.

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


def _hoist_group_options(group: click.Group, args: list[str]) -> list[str]:
    """
    Move the group's own options in front of the first positional.

    click stops parsing a group's options at the first positional and
    hands the rest to subcommand resolution, so `sxm channels octane
    --output json` would die on `--output` before the group ever runs.
    Reordering the tokens keeps every spelling working without changing
    what click sees.
    """
    value_takers, flags = _group_options(group)

    hoisted: list[str] = []
    rest: list[str] = []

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
    Dispatches `sxm channels` between its subcommands and bare channel ids.

    `sxm channels` prints the lineup, `sxm channels {id}` prints one
    channel and `sxm channels now-playing {id}` runs a subcommand — but
    click parses the group's arguments before it can tell those apart.
    When the first positional token names a subcommand, the channel id
    argument is set aside for that parse so it does not eat the
    subcommand's name.
    """

    @override
    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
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
    channel_id: str | None = typer.Argument(
        None, help="SXM channel to show; without one, lists the whole lineup"
    ),
    channel_type: str | None = typer.Option(
        None,
        "--channel-type",
        help=(
            "Filter the lineup by catalog type or genre filter id "
            "(e.g. music, music--rock, in-library)"
        ),
    ),
    sort: str | None = typer.Option(
        None,
        "--sort",
        help="Sort order for the lineup (e.g. ALPHABETICAL_ASC, RECENTLY_PLAYED)",
    ),
    username: str | None = OPTION_USERNAME_OPTIONAL,
    password: str | None = OPTION_PASSWORD_OPTIONAL,
    *,
    verbose: bool = OPTION_VERBOSE,
    quiet: bool = OPTION_QUIET,
    quality: QualitySize = OPTION_QUALITY,
    output: ChannelsOutputChoice = OPTION_CHANNELS_OUTPUT,
) -> None:
    """List the SXM channel lineup, or shows one channel."""
    # a subcommand carries its own options and logging setup; the group
    # only runs itself for the lineup and single-channel views
    if ctx.invoked_subcommand is not None:
        return

    _setup_logging(verbose=verbose, quiet=quiet)
    as_csv = output == ChannelsOutputChoice.CSV
    # errors and the single-channel view only come as rich or json
    plain_output = OutputChoice.RICH if as_csv else OutputChoice(output.value)
    if as_csv and channel_id is not None:
        _fail(ERROR_CSV_LINEUP_ONLY, plain_output)

    username, password = _resolve_credentials(username, password)
    sxm = SXMClient(username, password, quality=quality, channel_cache=True)

    if channel_id is not None:
        channel = sxm.get_channel(channel_id)
        if channel is None:
            _fail(f"No channel found for '{channel_id}'", plain_output)

        payload = channel_payload(channel)
        if _wants_json(plain_output):
            _emit_json(payload)
        else:
            console = Console(highlight=False)
            table = Table("Field", "Value")
            for key, entry in payload.items():
                shown = json.dumps(entry) if isinstance(entry, (dict, list)) else entry
                table.add_row(key, str(shown))
            console.print(table)
        return

    raw_channels = sxm.get_channels(
        xtra_channels=True, channel_type=channel_type, sort=sort
    )
    if as_csv:
        _emit_lineup_csv(raw_channels)
        return
    if _wants_json(plain_output):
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
    *,
    verbose: bool = OPTION_VERBOSE,
    quiet: bool = OPTION_QUIET,
    quality: QualitySize = OPTION_QUALITY,
    output: OutputChoice = OPTION_OUTPUT,
) -> None:
    """Get the currently playing song on a SXM channel."""
    _setup_logging(verbose=verbose, quiet=quiet)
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


def _print_record(payload: dict[str, Any]) -> None:
    """Print a payload as a Field/Value table."""
    console = Console(highlight=False)
    table = Table("Field", "Value")
    for key, entry in payload.items():
        shown = json.dumps(entry) if isinstance(entry, (dict, list)) else entry
        table.add_row(key, str(shown))
    console.print(table)


def _format_duration(duration_ms: int | None) -> str:
    """Format a millisecond duration as `minutes:seconds`."""
    if duration_ms is None:
        return ""
    seconds = duration_ms // 1000
    return f"{seconds // 60}:{seconds % 60:02d}"


def _format_aired(aired_at_ms: int | None) -> str:
    """Format an epoch-millisecond air time as a UTC date."""
    if aired_at_ms is None:
        return ""
    aired = datetime.fromtimestamp(aired_at_ms / 1000, tz=UTC)
    return aired.strftime("%Y-%m-%d")


def _print_show_table(payloads: list[dict[str, Any]]) -> None:
    """Print show payloads as a table."""
    console = Console(highlight=False)
    table = Table("ID", "Title", "Channel")
    for payload in payloads:
        table.add_row(payload["guid"], payload["title"], payload.get("channel") or "")
    console.print(table)


def _print_episode_table(payloads: list[dict[str, Any]]) -> None:
    """Print episode payloads as a table."""
    console = Console(highlight=False)
    table = Table("ID", "Title", "Show", "Duration", "Aired")
    for payload in payloads:
        table.add_row(
            payload["guid"],
            payload["title"],
            payload.get("show") or "",
            _format_duration(payload.get("duration_ms")),
            _format_aired(payload.get("aired_at_ms")),
        )
    console.print(table)


shows_app = typer.Typer(cls=ChannelsGroup)


@shows_app.callback(invoke_without_command=True)
def shows(
    ctx: typer.Context,
    show_id: str | None = typer.Argument(
        None, help="SXM show to show; use `sxm shows search` to find one"
    ),
    channel_id: str | None = typer.Option(
        None,
        "--channel-id",
        help="List one channel's shows (name, id, number, or GUID)",
    ),
    username: str | None = OPTION_USERNAME_OPTIONAL,
    password: str | None = OPTION_PASSWORD_OPTIONAL,
    *,
    verbose: bool = OPTION_VERBOSE,
    quiet: bool = OPTION_QUIET,
    quality: QualitySize = OPTION_QUALITY,
    output: OutputChoice = OPTION_OUTPUT,
) -> None:
    """Show one show, or lists one channel's shows."""
    if ctx.invoked_subcommand is not None:
        return

    _setup_logging(verbose=verbose, quiet=quiet)
    if show_id is None and channel_id is None:
        _fail(
            "Provide a show id, `--channel-id <channel>`, or use "
            "`sxm shows search <query>` to find one",
            output,
        )

    username, password = _resolve_credentials(username, password)
    sxm = SXMClient(username, password, quality=quality, channel_cache=True)

    if show_id is None:
        channel = _resolve_channel_filter(sxm, channel_id, output)
        if channel is None:
            _fail(f"No channel found for '{channel_id}'", output)
        items = sxm.get_channel_shows(channel)
        if items is None:
            _fail(f"Could not get shows for channel '{channel_id}'", output)
        payloads = [show_payload(item) for item in items]
        if _wants_json(output):
            _emit_json(payloads)
            return
        _print_show_table(payloads)
        return

    entity = sxm.get_show(show_id)
    if entity is None:
        _fail(f"No show found for '{show_id}'", output)
    episodes = sxm.get_show_episodes(show_id)
    if episodes is None:
        _fail(f"Could not get episodes for show '{show_id}'", output)

    payload = show_detail_payload(entity, episodes)
    if _wants_json(output):
        _emit_json(payload)
        return

    _print_record({key: value for key, value in payload.items() if key != "episodes"})
    _print_episode_table(payload["episodes"])


@shows_app.command("search")
def shows_search(
    query: str = typer.Argument(..., help="Search query"),
    channel_id: str | None = typer.Option(
        None,
        "--channel-id",
        help="Only list shows for this channel (name, id, number, or GUID)",
    ),
    username: str = OPTION_USERNAME,
    password: str = OPTION_PASSWORD,
    *,
    verbose: bool = OPTION_VERBOSE,
    quiet: bool = OPTION_QUIET,
    quality: QualitySize = OPTION_QUALITY,
    output: OutputChoice = OPTION_OUTPUT,
) -> None:
    """Search SXM's on-demand catalog for shows."""
    _setup_logging(verbose=verbose, quiet=quiet)
    sxm = SXMClient(username, password, quality=quality, channel_cache=True)
    channel = _resolve_channel_filter(sxm, channel_id, output)

    items = sxm.search_shows(query)
    if items is None:
        _fail("Could not search SXM for shows", output)
    if channel is not None:
        items = filter_items_by_channel(items, channel)

    payloads = [show_payload(item) for item in items]
    if _wants_json(output):
        _emit_json(payloads)
        return

    _print_show_table(payloads)


episodes_app = typer.Typer(cls=ChannelsGroup)


@episodes_app.callback(invoke_without_command=True)
def episodes(
    ctx: typer.Context,
    episode_id: str | None = typer.Argument(None, help="SXM episode to show"),
    show: str | None = typer.Option(None, "--show", help="Lists one show's episodes"),
    channel_id: str | None = typer.Option(
        None,
        "--channel-id",
        help=(
            "Only list episodes for this channel (with `--show`), or "
            "list the channel's episodes on its own"
        ),
    ),
    username: str | None = OPTION_USERNAME_OPTIONAL,
    password: str | None = OPTION_PASSWORD_OPTIONAL,
    *,
    verbose: bool = OPTION_VERBOSE,
    quiet: bool = OPTION_QUIET,
    quality: QualitySize = OPTION_QUALITY,
    output: OutputChoice = OPTION_OUTPUT,
) -> None:
    """Show one on-demand episode, or lists a show's or channel's episodes."""
    if ctx.invoked_subcommand is not None:
        return

    _setup_logging(verbose=verbose, quiet=quiet)
    if episode_id is None and show is None and channel_id is None:
        _fail(
            "Provide an episode id, `--show <show_id>`, `--channel-id <channel>` "
            "or use `sxm episodes search <query>`",
            output,
        )

    username, password = _resolve_credentials(username, password)
    sxm = SXMClient(username, password, quality=quality, channel_cache=True)

    if episode_id is not None:
        data = sxm.get_episode(episode_id)
        if data is None:
            _fail(f"No episode found for '{episode_id}'", output)
        payload = episode_payload(data)
        if _wants_json(output):
            _emit_json(payload)
        else:
            _print_record(payload)
        return

    if show is None:
        channel = _resolve_channel_filter(sxm, channel_id, output)
        if channel is None:
            _fail(f"No channel found for '{channel_id}'", output)
        items = sxm.get_channel_episodes(channel)
        if items is None:
            _fail(f"Could not get episodes for channel '{channel_id}'", output)
        payloads = [episode_payload(item) for item in items]
        if _wants_json(output):
            _emit_json(payloads)
            return
        _print_episode_table(payloads)
        return

    channel = _resolve_channel_filter(sxm, channel_id, output)
    items = sxm.get_show_episodes(show)
    if items is None:
        _fail(f"Could not get episodes for show '{show}'", output)
    if channel is not None:
        items = filter_items_by_channel(items, channel)
    payloads = [episode_payload(item) for item in items]
    if _wants_json(output):
        _emit_json(payloads)
        return
    _print_episode_table(payloads)


@episodes_app.command("search")
def episodes_search(
    query: str = typer.Argument(..., help="Search query"),
    channel_id: str | None = typer.Option(
        None,
        "--channel-id",
        help="Only list episodes for this channel (name, id, number, or GUID)",
    ),
    username: str = OPTION_USERNAME,
    password: str = OPTION_PASSWORD,
    *,
    verbose: bool = OPTION_VERBOSE,
    quiet: bool = OPTION_QUIET,
    quality: QualitySize = OPTION_QUALITY,
    output: OutputChoice = OPTION_OUTPUT,
) -> None:
    """Search SXM's on-demand catalog for episodes."""
    _setup_logging(verbose=verbose, quiet=quiet)
    sxm = SXMClient(username, password, quality=quality, channel_cache=True)
    channel = _resolve_channel_filter(sxm, channel_id, output)

    items = sxm.search_episodes(query)
    if items is None:
        _fail("Could not search SXM for episodes", output)
    if channel is not None:
        items = filter_items_by_channel(items, channel)
    payloads = [episode_payload(item) for item in items]
    if _wants_json(output):
        _emit_json(payloads)
        return
    _print_episode_table(payloads)


class _EpisodeDownloadError(Exception):
    """Raised when an episode's audio cannot be fully downloaded."""


def _warn_download(message: str) -> None:
    """Print a loud warning to stderr without polluting piped output."""
    border = "!" * 78
    body = "\n".join(f"!! {line}" for line in textwrap.wrap(message, 74))
    typer.secho(
        f"\n{border}\n{body}\n{border}",
        fg=typer.colors.BRIGHT_RED,
        bold=True,
        err=True,
    )


def _warn_download_extension(path: pathlib.Path, audio_format: DownloadFormat) -> None:
    """Warns loudly when an explicit path's extension fights the chosen format."""
    ext = path.suffix.lower()
    if not ext or ext == f".{audio_format.value}":
        return
    _warn_download(
        f'--output-file "{path}" ends in "{ext}", but the download is '
        f'"{audio_format.value}"; the file will still contain '
        f"{audio_format.value.upper()} audio, so players may not recognise it "
        "from its name."
    )


def _remove_partial_download(path: pathlib.Path) -> None:
    """Delete a partially written download so no truncated file lingers."""
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as ex:
        logging.getLogger(__name__).warning(
            "Could not remove partial download %s: %s", path, ex
        )


def _format_seconds(seconds: float | None) -> str:
    """Format an audio time in seconds as `m:ss` or `h:mm:ss`."""
    if seconds is None or seconds < 0:
        return "--:--"
    total = int(seconds)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


# one kibibyte: the divisor between binary rate units
_BYTES_PER_KIB = 1024

_RATE_UNITS = ("B", "KiB", "MiB", "GiB", "TiB")


def _format_rate(bytes_per_second: float) -> str:
    """Format a transfer rate in binary units, e.g. `1.5 MiB/s`."""
    value = max(bytes_per_second, 0.0)
    unit = _RATE_UNITS[0]
    for unit in _RATE_UNITS:
        if value < _BYTES_PER_KIB or unit == _RATE_UNITS[-1]:
            break
        value /= _BYTES_PER_KIB
    if unit == "B":
        return f"{value:.0f} B/s"
    return f"{value:.1f} {unit}/s"


class _AudioTimeColumn(ProgressColumn):
    """Progress column showing elapsed and total audio time."""

    @override
    def render(self, task: Task) -> Text:
        completed = _format_seconds(task.completed)
        if task.total is None:
            return Text(completed)
        return Text(f"{completed} / {_format_seconds(task.total)}")


class _DownloadSpeedColumn(ProgressColumn):
    """Progress column showing the average download speed."""

    def __init__(self, progress: _DownloadProgress) -> None:
        super().__init__()
        self._progress = progress

    @override
    def render(self, task: Task) -> Text:
        return Text(self._progress.speed_text())


class _DownloadProgress:
    """
    Rich progress bar for one episode download.

    Tracks seconds of audio and bytes written; the bar is only rendered
    when enabled, so piped or JSON output is left untouched.
    """

    def __init__(self, *, enabled: bool, total: float | None, description: str) -> None:
        self._enabled = enabled
        self._total = total
        self._description = description
        self._progress: Progress | None = None
        self._task_id: TaskID | None = None
        self._completed = 0.0
        self._bytes = 0
        self._started_at: float | None = None

    def __enter__(self) -> Self:
        if self._enabled:
            console = Console(stderr=True, highlight=False)
            console.print(self._description)
            self._started_at = time.monotonic()
            self._progress = Progress(
                BarColumn(),
                _AudioTimeColumn(),
                _DownloadSpeedColumn(self),
                TimeElapsedColumn(),
                console=console,
                transient=True,
            )
            self._progress.__enter__()
            self._task_id = self._progress.add_task("", total=self._total)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._progress is not None:
            self._progress.__exit__(exc_type, exc, tb)

    def advance(self, amount: float) -> None:
        """Move the bar forward by a number of audio seconds."""
        self.set_completed(self._completed + amount)

    def add_bytes(self, count: int) -> None:
        """Count written bytes toward the displayed download speed."""
        if not self._enabled:
            return
        self._bytes += count

    def speed_text(self) -> str:
        """Average download speed since the bar opened, e.g. `2.1 MiB/s`."""
        if not self._enabled or self._started_at is None or self._bytes <= 0:
            return "-- B/s"
        elapsed = time.monotonic() - self._started_at
        if elapsed <= 0:
            return "-- B/s"
        return _format_rate(self._bytes / elapsed)

    def set_completed(self, value: float) -> None:
        """Set elapsed audio seconds, clamped to the total and monotonic."""
        if not self._enabled:
            return
        value = max(value, self._completed)
        if self._total is not None and value > self._total:
            value = self._total
        self._completed = value
        if self._progress is not None and self._task_id is not None:
            self._progress.update(self._task_id, completed=value)

    def finish(self) -> None:
        """Jumps the bar to the known total once the download completes."""
        if self._total is not None:
            self.set_completed(self._total)


def _parse_ffmpeg_progress_line(line: str) -> float | None:
    """
    Parse one `ffmpeg -progress` line into elapsed audio seconds.

    Both `out_time_us` and `out_time_ms` are microseconds (despite the
    latter's name), and `out_time` is an `HH:MM:SS.ffffff` clock.
    """
    stripped = line.strip()

    if stripped.startswith(("out_time_us=", "out_time_ms=")):
        raw = stripped.split("=", 1)[1].strip()
        try:
            microseconds = int(raw)
        except ValueError:
            return None
        if microseconds < 0:
            return None
        return microseconds / 1_000_000
    if stripped.startswith("out_time="):
        raw = stripped.split("=", 1)[1].strip()
        try:
            hours, minutes, seconds = raw.split(":")
            return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
        except ValueError:
            return None
    return None


def _episode_audio_seconds(
    segments: list[StreamSegment], duration_ms: int | None
) -> float | None:
    """
    Total audio seconds of an episode's segments.

    Sums the playlist's `#EXTINF` durations when every segment has one,
    falling back to the episode payload's `duration_ms`; returns None when
    neither is available.
    """
    durations = [segment.duration for segment in segments]

    if durations and all(d is not None and d > 0 for d in durations):
        return sum(d for d in durations if d is not None)
    if duration_ms is not None and duration_ms > 0:
        return duration_ms / 1000
    return None


def _download_segment(
    sxm: SXMClient, episode_id: str, segment: StreamSegment, fallback: float
) -> tuple[bytes, float]:
    """Fetch and decrypts one episode segment with its audio seconds."""
    if segment.key_id is None:
        msg = f"segment '{segment.uri}' has no playback key"
        raise _EpisodeDownloadError(msg)
    data = sxm.get_episode_segment(episode_id, segment.uri)
    if data is None:
        msg = f"could not fetch segment '{segment.uri}'"
        raise _EpisodeDownloadError(msg)
    key = sxm.get_playback_key(segment.key_id)
    if key is None:
        msg = "could not fetch the playback key"
        raise _EpisodeDownloadError(msg)
    try:
        audio = decrypt_segment(segment, data, key)
    except ValueError:
        msg = f"segment '{segment.uri}' could not be decrypted"
        raise _EpisodeDownloadError(msg) from None
    seconds = fallback
    if segment.duration is not None and segment.duration > 0:
        seconds = segment.duration
    return audio, seconds


# segments fetched ahead of the writer so downloads overlap network latency
DOWNLOAD_PREFETCH = 4


def _iter_download_audio(
    sxm: SXMClient,
    episode_id: str,
    segments: list[StreamSegment],
    total_seconds: float | None = None,
) -> Iterator[tuple[bytes, float]]:
    """
    Yield an episode's decrypted audio with its duration in seconds.

    Each item is the raw ADTS audio of one segment plus that segment's
    audio length: its `#EXTINF` duration when the playlist has one, else an
    even share of `total_seconds` (zero when the total is unknown).

    Segments are fetched up to `DOWNLOAD_PREFETCH` at a time in worker
    threads, which then share the sync client's event loop and HTTP
    connections, while results are still yielded in playlist order.
    """
    if not segments:
        return
    fallback = total_seconds / len(segments) if total_seconds is not None else 0.0
    source = iter(segments)
    with ThreadPoolExecutor(max_workers=DOWNLOAD_PREFETCH) as executor:
        pending: deque[Future[tuple[bytes, float]]] = deque()

        def submit_next() -> None:
            segment = next(source, None)
            if segment is not None:
                pending.append(
                    executor.submit(
                        _download_segment, sxm, episode_id, segment, fallback
                    )
                )

        for _ in range(DOWNLOAD_PREFETCH):
            submit_next()
        while pending:
            audio, seconds = pending.popleft().result()
            submit_next()
            yield audio, seconds


def _write_audio_file(  # noqa: C901, PLR0912, PLR0915
    path: pathlib.Path,
    command: list[str] | None,
    audio_chunks: Iterator[tuple[bytes, float]],
    progress: _DownloadProgress | None = None,
) -> None:
    """
    Write an episode's decrypted audio to `path`.

    With `command` the audio is piped through ffmpeg (a lossless M4A remux
    or an MP3 transcode); without it the raw ADTS AAC is written directly.
    With `progress` the bar advances per AAC segment, or follows ffmpeg's
    own `-progress` output for the transcoded formats, and the download
    speed reflects the bytes written.
    """
    path.parent.mkdir(parents=True, exist_ok=True)

    if command is None:
        with path.open("wb") as handle:
            for chunk, seconds in audio_chunks:
                handle.write(chunk)
                if progress is not None:
                    progress.add_bytes(len(chunk))
                    progress.advance(seconds)
        return

    if progress is not None:
        process = subprocess.Popen(  # noqa: S603
            command,
            stdin=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
    else:
        process = subprocess.Popen(  # noqa: S603
            command, stdin=subprocess.PIPE, stderr=subprocess.PIPE
        )
    stderr_chunks: list[bytes] = []

    def drain_stderr() -> None:
        stderr = process.stderr
        if stderr is not None:
            stderr_chunks.append(stderr.read())

    drainer = threading.Thread(target=drain_stderr, daemon=True)
    drainer.start()

    holder = {"seconds": 0.0}
    holder_lock = threading.Lock()
    progress_reader: threading.Thread | None = None
    if progress is not None and process.stdout is not None:
        stdout = process.stdout

        def drain_progress() -> None:
            for raw_line in stdout:
                line = raw_line.decode("utf-8", "replace")
                seconds = _parse_ffmpeg_progress_line(line)
                if seconds is None:
                    continue
                with holder_lock:
                    holder["seconds"] = max(holder["seconds"], seconds)

        progress_reader = threading.Thread(target=drain_progress, daemon=True)
        progress_reader.start()

    def sync_progress() -> None:
        if progress is None:
            return
        with holder_lock:
            seconds = holder["seconds"]
        if seconds > 0:
            progress.set_completed(seconds)

    stdin = process.stdin
    if stdin is None:
        msg = "ffmpeg did not open a stdin pipe"
        raise _EpisodeDownloadError(msg)
    try:
        try:
            for chunk, _segment_seconds in audio_chunks:
                stdin.write(chunk)
                if progress is not None:
                    progress.add_bytes(len(chunk))
                sync_progress()
        except BrokenPipeError:
            # ffmpeg exited early; the return code below reports why
            pass
        finally:
            stdin.close()
        while process.poll() is None:
            sync_progress()
            time.sleep(0.05)
        returncode = process.wait()
    except BaseException:
        process.kill()
        process.wait()
        raise
    drainer.join(timeout=5)
    if progress_reader is not None:
        progress_reader.join(timeout=5)
    if returncode != 0:
        detail = b"".join(stderr_chunks).decode("utf-8", "replace").strip()
        msg = f"ffmpeg could not write {path}: {detail or f'exit code {returncode}'}"
        raise _EpisodeDownloadError(msg)
    if not path.exists():
        msg = f"ffmpeg did not create {path}"
        raise _EpisodeDownloadError(msg)
    if progress is not None:
        progress.finish()


@episodes_app.command("download")
def episodes_download(
    episode_id: str = typer.Argument(..., help="SXM episode to download"),
    audio_format: DownloadFormat | None = OPTION_DOWNLOAD_FORMAT,
    output_file: str | None = typer.Option(
        None,
        "--output-file",
        help="Write to this path (default: a filename from the episode title)",
    ),
    username: str = OPTION_USERNAME,
    password: str = OPTION_PASSWORD,
    *,
    verbose: bool = OPTION_VERBOSE,
    quiet: bool = OPTION_QUIET,
    quality: QualitySize = OPTION_QUALITY,
    output: OutputChoice = OPTION_OUTPUT,
) -> None:
    """
    Download an on-demand episode as an M4A, MP3 or AAC file.

    M4A (the default when ffmpeg is installed) and MP3 need ffmpeg; AAC is
    the raw stream and the default when ffmpeg is missing.
    """
    _setup_logging(verbose=verbose, quiet=quiet)

    ffmpeg = shutil.which("ffmpeg")
    if audio_format is None:
        audio_format = DownloadFormat.M4A if ffmpeg is not None else DownloadFormat.AAC
    if audio_format is not DownloadFormat.AAC and ffmpeg is None:
        _fail(
            f"{audio_format.value.upper()} download requires ffmpeg, "
            "which is not installed",
            output,
        )

    sxm = SXMClient(username, password, quality=quality, channel_cache=True)
    data = sxm.get_episode(episode_id)
    if data is None:
        _fail(f"No episode found for '{episode_id}'", output)
    info = episode_payload(data)

    ext = f".{audio_format.value}"
    path = (
        pathlib.Path(output_file)
        if output_file is not None
        else pathlib.Path(episode_filename(info, episode_id, ext))
    )
    if output_file is not None:
        _warn_download_extension(path, audio_format)

    # the download lands in a hidden .part file and is renamed onto the final
    # name only once it completes, so a truncated file never carries the
    # final extension
    part_path = path.parent / f".{path.name}.part"
    progress_enabled = not _wants_json(output)
    if audio_format is DownloadFormat.AAC:
        command: list[str] | None = None
    elif audio_format is DownloadFormat.MP3:
        command = mp3_file_command(
            mp3_bitrate(quality), str(part_path), progress=progress_enabled
        )
    else:
        command = m4a_file_command(str(part_path), progress=progress_enabled)

    playlist = sxm.get_episode_playlist(episode_id)
    if playlist is None:
        _fail(f"Could not get playback playlist for episode '{episode_id}'", output)
    try:
        segments = parse_stream_playlist(playlist)
    except ValueError:
        _fail(f"Playlist for episode '{episode_id}' is malformed", output)
    if not segments:
        _fail(f"Episode '{episode_id}' has no playable segments", output)

    total_seconds = _episode_audio_seconds(segments, info.get("duration_ms"))
    progress = _DownloadProgress(
        enabled=progress_enabled,
        total=total_seconds,
        description=f"Downloading {path.name}",
    )
    try:
        with progress:
            _write_audio_file(
                part_path,
                command,
                _iter_download_audio(sxm, episode_id, segments, total_seconds),
                progress if progress_enabled else None,
            )
    except _EpisodeDownloadError as ex:
        _remove_partial_download(part_path)
        _fail(str(ex), output)
    except BaseException:
        _remove_partial_download(part_path)
        raise
    part_path.replace(path)

    saved_format = audio_format.value
    if _wants_json(output):
        _emit_json(
            {"path": str(path), "format": saved_format, "bytes": path.stat().st_size}
        )
        return
    typer.echo(str(path))


app.add_typer(shows_app, name="shows")
app.add_typer(episodes_app, name="episodes")


def main(args: list[str] | None = None) -> None:
    """
    Entrypoint for the SXM CLI; `args` defaults to sys.argv[1:], so callers.

    (the sxm.player module alias) can dispatch into a subcommand directly.
    """
    app(args=args)


def _player_unavailable() -> None:
    """Stands in for the player commands without the player extra installed."""
    typer.secho(
        "the player and server commands need the 'player' extra: "
        "pip install 'sxm[player]'",
        fg=typer.colors.RED,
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
