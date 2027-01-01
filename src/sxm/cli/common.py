"""Shared print helpers for the sxm CLI command groups."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from rich.console import Console
from rich.table import Table
from rich.text import Text

_stdout_console: Console | None = None
_stderr_console: Console | None = None


def stdout_console() -> Console:
    """Return the process's single stdout Console, creating it lazily."""
    global _stdout_console  # noqa: PLW0603
    if _stdout_console is None:
        _stdout_console = Console(highlight=False)
    return _stdout_console


def stderr_console() -> Console:
    """Return the process's single stderr Console, creating it lazily."""
    global _stderr_console  # noqa: PLW0603
    if _stderr_console is None:
        _stderr_console = Console(stderr=True, highlight=False)
    return _stderr_console


def markdown_text(message: str, *, style: str) -> Text:
    """Render `message` as `Text`, turning `[label](url)` links into hyperlinks."""
    text = Text(style=style)
    rest = message
    while True:
        label_start = rest.find("[")
        if label_start < 0:
            break
        close = rest.find("](", label_start)
        end = rest.find(")", close + 2) if close >= 0 else -1
        if close < 0 or end < 0:
            break
        text.append(rest[:label_start])
        text.append(
            rest[label_start + 1 : close],
            style=f"link {rest[close + 2 : end]}",
        )
        rest = rest[end + 1 :]
    text.append(rest)
    return text


def print_record(payload: dict[str, Any]) -> None:
    """Print a payload as a Field/Value table."""
    console = stdout_console()
    table = Table("Field", "Value")
    for key, entry in payload.items():
        shown = json.dumps(entry) if isinstance(entry, (dict, list)) else entry
        table.add_row(key, str(shown))
    console.print(table)


def format_duration(duration_ms: int | None) -> str:
    """Format a millisecond duration as `minutes:seconds`."""
    if duration_ms is None:
        return ""
    seconds = duration_ms // 1000
    return f"{seconds // 60}:{seconds % 60:02d}"


def format_aired(aired_at_ms: int | None) -> str:
    """Format an epoch-millisecond air time as a UTC date."""
    if aired_at_ms is None:
        return ""
    aired = datetime.fromtimestamp(aired_at_ms / 1000, tz=UTC)
    return aired.strftime("%Y-%m-%d")


def print_show_table(payloads: list[dict[str, Any]]) -> None:
    """Print show payloads as a table."""
    console = stdout_console()
    table = Table("ID", "Title", "Channel")
    for payload in payloads:
        table.add_row(payload["guid"], payload["title"], payload.get("channel") or "")
    console.print(table)


def print_episode_table(payloads: list[dict[str, Any]]) -> None:
    """Print episode payloads as a table."""
    console = stdout_console()
    table = Table("ID", "Title", "Show", "Duration", "Aired")
    for payload in payloads:
        table.add_row(
            payload["guid"],
            payload["title"],
            payload.get("show") or "",
            format_duration(payload.get("duration_ms")),
            format_aired(payload.get("aired_at_ms")),
        )
    console.print(table)
