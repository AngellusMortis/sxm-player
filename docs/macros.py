"""Jinja macros for the docs pages, loaded by zensical.extensions.macros."""

import csv
from pathlib import Path

DATA_DIR = Path(__file__).parent / "_data"


def define_env(env) -> None:
    """Expose variables and macros to docs pages."""
    with (DATA_DIR / "channels.csv").open(newline="") as f:
        channels = list(csv.DictReader(f))

    # stream playlists rotate; the channel count reflects the CSV snapshot
    env.variables["channel_count"] = len(channels)

    @env.macro
    def stream_url(channel, host="127.0.0.1", port=9999) -> str:
        """Return the HLS playlist URL for a channel id, name, number, or GUID."""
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
            lines.append(f"| {row['channel_number']} | {name} | `{row['channel_id']}` |")
        return "\n".join(lines)
