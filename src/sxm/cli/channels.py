"""sxm channels commands."""

from __future__ import annotations

import json
from pathlib import Path  # noqa: TC003
from typing import Annotated

from cyclopts import Parameter
from rich.table import Table

from sxm import QualitySize, SXMClient, XMChannel
from sxm.api import channel_payload, channels_payload, now_playing_payload
from sxm.api.storage import configure as configure_storage
from sxm.cli import (
    CONTEXT,
    ERROR_CSV_LINEUP_ONLY,
    OPTION_QUALITY,
    OPTION_QUIET,
    OPTION_VERBOSE,
    ChannelsOutputChoice,
    GroupApp,
    OutputChoice,
    _emit_json,
    _emit_lineup_csv,
    _error,
    _fail,
    _require_login,
    _setup_logging,
    _wants_json,
)
from sxm.cli.common import stdout_console

channels_app = GroupApp(name="channels")

OPTION_CHANNELS_CHANNEL_ID = Annotated[
    str | None,
    Parameter(
        name="CHANNEL-ID",
        help="SXM channel to show; without one, lists the whole lineup",
    ),
]
OPTION_CHANNELS_CHANNEL_TYPE = Annotated[
    str | None,
    Parameter(
        help=(
            "Filter the lineup by catalog type or genre filter id "
            "(e.g. music, music--rock, in-library)"
        )
    ),
]
OPTION_CHANNELS_SORT = Annotated[
    str | None,
    Parameter(
        help="Sort order for the lineup (e.g. ALPHABETICAL_ASC, RECENTLY_PLAYED)"
    ),
]


@channels_app.default
def channels(
    channel_id: OPTION_CHANNELS_CHANNEL_ID = None,
    *,
    channel_type: OPTION_CHANNELS_CHANNEL_TYPE = None,
    sort: OPTION_CHANNELS_SORT = None,
    verbose: OPTION_VERBOSE = False,
    quiet: OPTION_QUIET = False,
    quality: OPTION_QUALITY = QualitySize.LARGE_256k,
    output: Annotated[  # noqa: ARG001
        ChannelsOutputChoice, Parameter(alias="-o", parse=False)
    ] = ChannelsOutputChoice.AUTO,
    cache_dir: Annotated[Path | None, Parameter(parse=False)] = None,  # noqa: ARG001
) -> None:
    """List the SXM channel lineup, or shows one channel."""
    _setup_logging(verbose=verbose, quiet=quiet)
    as_csv = CONTEXT.output == ChannelsOutputChoice.CSV
    # errors and the single-channel view only come as rich or json
    plain_output = OutputChoice.RICH if as_csv else OutputChoice(CONTEXT.output.value)
    if as_csv and channel_id is not None:
        _fail(ERROR_CSV_LINEUP_ONLY, plain_output)

    configure_storage(CONTEXT.cache_dir)
    _require_login(plain_output)
    sxm = SXMClient(quality=quality, channel_cache=True)

    if channel_id is not None:
        channel = sxm.get_channel(channel_id)
        if channel is None:
            _fail(f"No channel found for '{channel_id}'", plain_output)

        payload = channel_payload(channel)
        if _wants_json(plain_output):
            _emit_json(payload)
        else:
            console = stdout_console()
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

    console = stdout_console()
    table = Table("ID", "Num", "Name")
    for raw_channel in raw_channels:
        channel = XMChannel.from_dict(raw_channel)
        table.add_row(channel.id, str(channel.channel_number), channel.name)
    console.print(table)


OPTION_NOW_PLAYING_CHANNEL_ID = Annotated[str, Parameter(help="SXM channel to check")]


@channels_app.command(name="now-playing")
def now_playing(
    channel_id: OPTION_NOW_PLAYING_CHANNEL_ID,
    *,
    verbose: OPTION_VERBOSE = False,
    quiet: OPTION_QUIET = False,
    quality: OPTION_QUALITY = QualitySize.LARGE_256k,
    output: Annotated[
        ChannelsOutputChoice, Parameter(alias="-o")
    ] = ChannelsOutputChoice.AUTO,
    cache_dir: Annotated[Path | None, Parameter()] = None,
) -> None:
    """Get the currently playing song on a SXM channel."""
    _setup_logging(verbose=verbose, quiet=quiet)
    if output == ChannelsOutputChoice.CSV:
        _error("csv output is only available for the channel lineup")
        raise SystemExit(2)
    CONTEXT.output = output
    CONTEXT.cache_dir = cache_dir
    configure_storage(CONTEXT.cache_dir)
    _require_login(CONTEXT.output)
    sxm = SXMClient(quality=quality, channel_cache=True)

    channel = sxm.get_channel(channel_id)
    if channel is None:
        _fail(f"No channel found for '{channel_id}'", CONTEXT.output)
    if channel.is_xtra:
        _fail(
            f"'{channel_id}' is an XTRA channel (curated clips streamed "
            "on demand), so it has no live now-playing data",
            CONTEXT.output,
        )

    data = sxm.get_now_playing(channel)
    if data is None:
        _fail(f"Could not get live channel data for '{channel_id}'", CONTEXT.output)
    try:
        payload = now_playing_payload(channel, data)
    except (KeyError, ValueError):
        _fail("Error parsing SXM live channel response", CONTEXT.output)
    if payload is None:
        _fail(f"Could not get latest cut for '{channel_id}'", CONTEXT.output)

    if _wants_json(CONTEXT.output):
        _emit_json(payload)
        return

    console = stdout_console()
    console.print(f"[bold]Currently playing on {payload['channel_id']}[/bold]")
    console.print(f"  [bold]Title:[/bold] {payload['title']}")
    if payload["artist"] is not None:
        console.print(f"  [bold]Artist:[/bold] {payload['artist']}")
    if payload["album"] is not None:
        console.print(f"  [bold]Album:[/bold] {payload['album']}")
