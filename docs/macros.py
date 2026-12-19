"""Jinja macros for the docs pages, loaded by zensical.extensions.macros."""

import csv
import json
import os
import urllib.request
from pathlib import Path

CONTRIBUTORS_URL = (
    "https://api.github.com/repos/AngellusMortis/sxm-player/contributors?per_page=100"
)
DATA_DIR = Path(__file__).parent / "_data"


def _fetch_contributors():
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "sxm-docs",
    }
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(CONTRIBUTORS_URL, headers=headers)
    with urllib.request.urlopen(request, timeout=10) as response:
        payload = json.load(response)
    return [
        {"login": user["login"], "html_url": user["html_url"]}
        for user in payload
        if user.get("type") != "Bot" and not user["login"].endswith("[bot]")
    ]


def _load_contributors():
    # the build fetches the live list; offline builds fall back to the
    # committed snapshot in docs/_data
    try:
        contributors = _fetch_contributors()
    except (OSError, ValueError, KeyError, TypeError):
        contributors = None
    if not contributors:
        with (DATA_DIR / "github_contributors.json").open() as f:
            contributors = json.load(f)
    return contributors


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

    @env.macro
    def contributors():
        """Render the repository's GitHub contributors as Markdown links."""
        users = _load_contributors()
        if not users:
            return "No contributors yet. Why not be the first?"
        return "\n".join(
            f"* [{user['login']}]({user['html_url']})" for user in users
        )
