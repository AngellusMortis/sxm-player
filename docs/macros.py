"""Jinja macros for the docs pages, loaded by zensical.extensions.macros."""

import csv
from pathlib import Path

DATA_DIR = Path(__file__).parent / "_data"


def define_env(env):
    """Expose variables and macros to docs pages."""
    with (DATA_DIR / "channels.csv").open(newline="") as f:
        channels = list(csv.DictReader(f))

    # stream playlists rotate; the channel count reflects the CSV snapshot
    env.variables["channel_count"] = len(channels)

    @env.macro
    def stream_url(channel, host="127.0.0.1", port=9999):
        """Return the HLS playlist URL for a channel id, name, number, or GUID."""
        return f"http://{host}:{port}/api/channels/{channel}/live.m3u8"
