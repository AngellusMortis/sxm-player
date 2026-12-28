"""CLI commands for the SQLite song database (`sxm db`)."""

from __future__ import annotations

import json
import sys
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any

import cyclopts
from cyclopts import App, CycloptsPanel, Parameter
from rich.console import Console
from rich.table import Table

from sxm.player.db import merge_db, rebase_db_paths, reset_db, search_db


# same path resolution as the `sxm player` CLI: a bare relative path
# breaks downstream consumers, so resolve at parse time
def _resolve_path(type_: type[Path], tokens: list[Any]) -> Path | None:
    return type_(tokens[0].value).resolve() if tokens else None


OPTION_OUTPUT_FOLDER = Annotated[
    Path | None,
    Parameter(
        alias="-o",
        env_var="SXM_OUTPUT_FOLDER",
        help="output folder whose processed/songs.db is the current database",
        converter=_resolve_path,
    ),
]


class KindChoice(StrEnum):
    """Which tables `sxm db search` queries."""

    ALL = "all"
    SONG = "song"
    EPISODE = "episode"


class FormatChoice(StrEnum):
    """Format `sxm db search` results are printed in."""

    RICH = "rich"
    JSON = "json"


OPTION_FORMAT = Annotated[
    FormatChoice,
    Parameter(
        help="Output format: rich or json (json when piped unless pinned)",
    ),
]


db_app = App(name="db")


def _report_usage_error(err: cyclopts.CycloptsError) -> None:
    """Print a usage error and exit 2, like Cyclopts' own error handling."""
    err.console = cyclopts.App().error_console
    err.console.print(CycloptsPanel(err))
    raise SystemExit(2) from err


def _processed_folder(output_folder: Path | None) -> str:
    if output_folder is None:
        msg = "--output-folder is required"
        raise cyclopts.CycloptsError(msg)
    return str(output_folder / "processed")


def _require_database(processed_folder: str) -> None:
    if not (Path(processed_folder) / "songs.db").exists():
        msg = f"no song database at {Path(processed_folder) / 'songs.db'}"
        raise cyclopts.CycloptsError(msg)


@db_app.command()
def search(
    query: Annotated[
        str, Parameter(help="Text to match against title, artist, album, show, or guid")
    ],
    *,
    output_folder: OPTION_OUTPUT_FOLDER = None,
    channel: Annotated[str | None, Parameter(help="Only search this channel")] = None,
    kind: Annotated[
        KindChoice, Parameter(help="Search songs, episodes, or both")
    ] = KindChoice.ALL,
    limit: Annotated[int, Parameter(help="Maximum number of results")] = 20,
    format: OPTION_FORMAT = FormatChoice.RICH,  # noqa: A002
) -> int:
    """Search the song database for a song or show."""
    try:
        processed_folder = _processed_folder(output_folder)
        _require_database(processed_folder)
    except cyclopts.CycloptsError as err:
        _report_usage_error(err)
        return 0  # unreachable: _report_usage_error raises SystemExit

    results = search_db(
        processed_folder, query, channel=channel, kind=kind.value, limit=limit
    )

    if format == FormatChoice.JSON or not sys.stdout.isatty():
        print(  # noqa: T201
            json.dumps(
                [
                    {
                        **result,
                        "air_time": result["air_time"].isoformat()
                        if isinstance(result["air_time"], datetime)
                        else result["air_time"],
                    }
                    for result in results
                ],
                indent=2,
            )
        )
        return 0

    console = Console(highlight=False)
    table = Table("Kind", "Title", "Artist / Show", "Channel", "Aired", "File")
    for result in results:
        table.add_row(
            result["kind"],
            result["title"],
            result.get("artist") or result.get("show") or "",
            result["channel"],
            result["air_time"].isoformat(sep=" ")
            if isinstance(result["air_time"], datetime)
            else str(result["air_time"]),
            result["file_path"] + ("" if result["exists"] else " (missing)"),
        )
    console.print(table)
    return 0


@db_app.command()
def reset(
    *,
    output_folder: OPTION_OUTPUT_FOLDER = None,
) -> int:
    """Drop the song database and recreate an empty schema."""
    try:
        reset_db(_processed_folder(output_folder))
    except cyclopts.CycloptsError as err:
        _report_usage_error(err)
        return 0  # unreachable: _report_usage_error raises SystemExit
    return 0


@db_app.command()
def rebase(
    old_root: Annotated[
        str, Parameter(help="Folder a previous run stored its files in")
    ],
    *,
    output_folder: OPTION_OUTPUT_FOLDER = None,
) -> int:
    """Rebase stored file paths onto the current song database."""
    try:
        rebased = rebase_db_paths(_processed_folder(output_folder), old_root)
    except cyclopts.CycloptsError as err:
        _report_usage_error(err)
        return 0  # unreachable: _report_usage_error raises SystemExit
    print(f"rebased {rebased} song database file paths")  # noqa: T201
    return 0


@db_app.command()
def merge(
    source: Annotated[
        Path,
        Parameter(
            help="Path to another songs.db to merge into the current one",
            converter=_resolve_path,
        ),
    ],
    *,
    output_folder: OPTION_OUTPUT_FOLDER = None,
) -> int:
    """Merge another songs.db into the current one, moving its files too."""
    if not source.exists():
        msg = f"no song database at {source}"
        _report_usage_error(cyclopts.CycloptsError(msg))
    try:
        result = merge_db(_processed_folder(output_folder), source)
    except cyclopts.CycloptsError as err:
        _report_usage_error(err)
        return 0  # unreachable: _report_usage_error raises SystemExit
    print(  # noqa: T201
        f"merged {result.moved} rows, skipped {result.duplicates} "
        f"duplicates, dropped {result.dropped} missing files"
    )
    return 0
