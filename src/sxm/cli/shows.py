"""sxm shows commands."""

from __future__ import annotations

from pathlib import Path  # noqa: TC003
from typing import Annotated

from cyclopts import Parameter

from sxm import QualitySize, SXMClient
from sxm.api import (
    filter_items_by_channel,
    show_detail_payload,
    show_payload,
)
from sxm.cli import (
    CONTEXT,
    OPTION_QUALITY,
    OPTION_QUIET,
    OPTION_VERBOSE,
    GroupApp,
    OutputChoice,
    _emit_json,
    _fail,
    _require_login,
    _resolve_channel_filter,
    _setup_logging,
    _wants_json,
)
from sxm.cli.common import print_episode_table, print_record, print_show_table

shows_app = GroupApp(name="shows")

OPTION_SHOWS_SHOW_ID = Annotated[
    str | None,
    Parameter(help="SXM show to show; use `sxm shows search` to find one"),
]
OPTION_SHOWS_CHANNEL_ID = Annotated[
    str | None,
    Parameter(help="List one channel's shows (name, id, number, or GUID)"),
]
OPTION_SHOWS_SEARCH_QUERY = Annotated[str, Parameter(help="Search query")]
OPTION_SHOWS_SEARCH_CHANNEL_ID = Annotated[
    str | None,
    Parameter(help="Only list shows for this channel (name, id, number, or GUID)"),
]


@shows_app.default
def shows(
    show_id: OPTION_SHOWS_SHOW_ID = None,
    *,
    channel_id: OPTION_SHOWS_CHANNEL_ID = None,
    verbose: OPTION_VERBOSE = False,
    quiet: OPTION_QUIET = False,
    quality: OPTION_QUALITY = QualitySize.LARGE_256k,
    output: Annotated[OutputChoice, Parameter(alias="-o")] = OutputChoice.AUTO,
    cache_dir: Annotated[Path | None, Parameter()] = None,
) -> None:
    """Show one show, or lists one channel's shows."""
    _setup_logging(verbose=verbose, quiet=quiet)
    CONTEXT.output = output
    CONTEXT.cache_dir = cache_dir
    if show_id is None and channel_id is None:
        _fail(
            "Provide a show id, `--channel-id <channel>`, or use "
            "`sxm shows search <query>` to find one",
            CONTEXT.output,
        )

    _require_login(CONTEXT.output)
    sxm = SXMClient(quality=quality, channel_cache=True)

    if show_id is None:
        channel = _resolve_channel_filter(sxm, channel_id, CONTEXT.output)
        if channel is None:
            _fail(f"No channel found for '{channel_id}'", CONTEXT.output)
        items = sxm.get_channel_shows(channel)
        if items is None:
            _fail(f"Could not get shows for channel '{channel_id}'", CONTEXT.output)
        payloads = [show_payload(item) for item in items]
        if _wants_json(CONTEXT.output):
            _emit_json(payloads)
            return
        print_show_table(payloads)
        return

    entity = sxm.get_show(show_id)
    if entity is None:
        _fail(f"No show found for '{show_id}'", CONTEXT.output)
    episodes = sxm.get_show_episodes(show_id)
    if episodes is None:
        _fail(f"Could not get episodes for show '{show_id}'", CONTEXT.output)

    payload = show_detail_payload(entity, episodes)
    if _wants_json(CONTEXT.output):
        _emit_json(payload)
        return

    print_record({key: value for key, value in payload.items() if key != "episodes"})
    print_episode_table(payload["episodes"])


@shows_app.command(name="search")
def shows_search(
    query: OPTION_SHOWS_SEARCH_QUERY,
    *,
    channel_id: OPTION_SHOWS_SEARCH_CHANNEL_ID = None,
    verbose: OPTION_VERBOSE = False,
    quiet: OPTION_QUIET = False,
    quality: OPTION_QUALITY = QualitySize.LARGE_256k,
    output: Annotated[OutputChoice, Parameter(alias="-o")] = OutputChoice.AUTO,
    cache_dir: Annotated[Path | None, Parameter()] = None,
) -> None:
    """Search SXM's on-demand catalog for shows."""
    _setup_logging(verbose=verbose, quiet=quiet)
    CONTEXT.output = output
    CONTEXT.cache_dir = cache_dir
    _require_login(CONTEXT.output)
    sxm = SXMClient(quality=quality, channel_cache=True)
    channel = _resolve_channel_filter(sxm, channel_id, CONTEXT.output)

    items = sxm.search_shows(query)
    if items is None:
        _fail("Could not search SXM for shows", CONTEXT.output)
    if channel is not None:
        items = filter_items_by_channel(items, channel)

    payloads = [show_payload(item) for item in items]
    if _wants_json(CONTEXT.output):
        _emit_json(payloads)
        return

    print_show_table(payloads)
