"""Jinja macros for the docs pages, loaded by zensical.extensions.macros."""

import csv
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from zensical.env import Env

DATA_DIR = Path(__file__).parent / "_data"

# the option defaults are pinned to the code by tests/test_cli.py
CLI_DEFAULTS: dict[str, Any] = json.loads((DATA_DIR / "cli.json").read_text())


def define_env(env: Env) -> None:
    """Expose variables and macros to docs pages."""
    with (DATA_DIR / "channels.csv").open(newline="") as f:
        channels = list(csv.DictReader(f))

    env.variables["cli"] = CLI_DEFAULTS
    # stream playlists rotate; the channel count reflects the CSV snapshot
    env.variables["channel_count"] = len(channels)

    @env.macro
    def stream_url(
        channel: str, host: str | None = None, port: int | None = None
    ) -> str:
        """Return the HLS playlist URL for a channel id, name, number, or GUID."""
        host = CLI_DEFAULTS["host"] if host is None else host
        port = CLI_DEFAULTS["server_port"] if port is None else port
        return f"http://{host}:{port}/api/channels/{channel}/live.m3u8"

    @env.macro
    def channel_table(channel_type: str) -> str:
        """Return one type's channels as a Markdown table, by channel number."""
        rows = sorted(
            (row for row in channels if row["type"] == channel_type),
            key=lambda row: int(row["channel_number"]),
        )
        lines = ["| Number | Name | ID |", "| ------ | ---- | -- |"]
        for row in rows:
            # a pipe in a name would end its cell early
            name = row["name"].replace("|", "\\|")
            cell = f"{row['channel_number']} | {name} | `{row['channel_id']}`"
            lines.append(f"| {cell} |")
        return "\n".join(lines)
