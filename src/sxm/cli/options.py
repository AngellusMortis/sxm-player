"""Option constants shared by the `sxm player` and `sxm server` commands."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Annotated

import cyclopts
from cyclopts import Parameter

from sxm import QualitySize


class LogHandlerChoice(StrEnum):
    """Console log format the root logger emits."""

    AUTO = "auto"
    RICH = "rich"
    JSON = "json"
    PLAIN = "plain"


class LogFileHandlerChoice(StrEnum):
    """Format the --log-file destination writes; rich is console-only."""

    PLAIN = "plain"
    JSON = "json"


OPTION_PORT = Annotated[
    int,
    Parameter(
        alias="-p",
        env_var="SXM_PORT",
        help=(
            "Port to run SXM server on; 0 auto-selects a free port so "
            "multiple sxm instances can coexist"
        ),
    ),
]
OPTION_PLAYER_PORT = Annotated[
    int,
    Parameter(
        alias="-p",
        env_var="SXM_PORT",
        help=(
            "Port to run SXM server on; the default (0) auto-selects a free "
            "port, so instances never collide"
        ),
    ),
]
OPTION_HOST = Annotated[
    str,
    Parameter(alias="-h", env_var="SXM_HOST", help="IP to bind SXM server to"),
]
OPTION_VERBOSE = Annotated[
    bool, Parameter(alias="-v", env_var="SXM_DEBUG", help="Enable debug logging")
]
OPTION_QUIET = Annotated[
    bool,
    Parameter(
        alias="-q",
        env_var="SXM_QUIET",
        help="Suppress console logging; records still go to --log-file if set",
    ),
]
OPTION_QUALITY = Annotated[
    QualitySize,
    Parameter(
        env_var="SXM_QUALITY",
        help="Sets stream quality.",
        converter=lambda type_, tokens: type_(tokens[0].value),
        choices=[member.value for member in QualitySize],
        show_default=lambda value: value.value,
    ),
]
OPTION_PRECACHE = Annotated[
    bool,
    Parameter(
        negative_alias="-n",
        env_var="SXM_PRECACHE",
        help="Turn off precaching AAC chunks",
    ),
]


def _resolve_path(type_: type, tokens: list) -> object:  # type: ignore[ty:missing-type-argument]
    return type_(tokens[0].value).resolve() if tokens else None


OPTION_CACHE_DIR = Annotated[
    Path | None,
    Parameter(
        env_var="SXM_CACHE_DIR",
        help=(
            "Storage root for the channel lineup cache (and secrets); "
            "defaults to the platform cache directory under sxm-player"
        ),
        converter=_resolve_path,
    ),
]


def _resolve_log_file(type_: type, tokens: list) -> object:  # type: ignore[ty:missing-type-argument]
    """Map --log-file: unset -> None, `none` -> "", else the path."""
    if not tokens:
        return None
    value = tokens[0].value
    if value.lower() == "none":
        return ""
    return type_(value).resolve()


OPTION_LOG_FILE = Annotated[
    Path | None,
    Parameter(
        alias="-l",
        converter=_resolve_log_file,
        help=(
            "Log file written alongside the console log; format via "
            "--log-file-handler (json by default). Defaults to "
            "SXM_DATA_DIR/files/logs/ and is named after the command: "
            "player.log for `sxm player`, server.log for `sxm server`. "
            "Pass `none` to turn the log file off. A file left by an "
            "earlier run is renamed NAME.previous.EXT, and the file is "
            "rotated daily to NAME.1.EXT through NAME.5.EXT"
        ),
    ),
]
OPTION_LOG_HANDLER = Annotated[
    LogHandlerChoice,
    Parameter(
        env_var="SXM_LOG_HANDLER",
        help=(
            "Console log format: rich when attached to a terminal, JSON otherwise, "
            "or one of rich, json, plain"
        ),
    ),
]
OPTION_LOG_FILE_HANDLER = Annotated[
    LogFileHandlerChoice,
    Parameter(
        env_var="SXM_LOG_FILE_HANDLER",
        help=(
            "Format the --log-file destination writes: json or plain. Under "
            "--quiet, a plain or json --log-handler is applied to the file unless "
            "this option overrides it"
        ),
    ),
]
OPTION_LOG_FILE_VERBOSE = Annotated[
    bool | None,
    Parameter(
        env_var="SXM_LOG_FILE_VERBOSE",
        help=(
            "Force the --log-file destination's level: debug with "
            "--log-file-verbose, info with --no-log-file-verbose. Without it the "
            "file follows --verbose"
        ),
    ),
]


def _resolve_log_destinations(
    log_file: Path | None,
    *,
    quiet: bool,
    log_handler: LogHandlerChoice,
    log_file_handler: LogFileHandlerChoice,
) -> tuple[LogHandlerChoice | None, LogFileHandlerChoice]:
    """
    Map the raw logging flags to the effective (console, file) formats.

    The console is suppressed by --quiet, otherwise it uses --log-handler.
    The file destination exists only with --log-file and uses
    --log-file-handler. Under --quiet, --log-handler names the only
    remaining readable destination, so plain/json carries over to the file
    unless --log-file-handler overrides it; rich is console-only and is an
    error there. Because json is --log-file-handler's own default, an
    explicit `--log-file-handler json` under --quiet is indistinguishable
    from leaving it unset; the override only wins for `plain`.
    """
    if not quiet:
        return log_handler, log_file_handler

    if log_file is None:
        return None, log_file_handler

    if log_file_handler is not LogFileHandlerChoice.JSON:
        return None, log_file_handler

    if log_handler is LogHandlerChoice.RICH:
        msg = (
            "rich is a console-only format and --quiet suppresses the console; "
            "pick the file's format with --log-file-handler"
        )
        raise cyclopts.CycloptsError(msg)
    if log_handler is LogHandlerChoice.PLAIN:
        return None, LogFileHandlerChoice.PLAIN
    return None, LogFileHandlerChoice.JSON


def _resolve_log_levels(
    *, verbose: bool, log_file_verbose: bool | None
) -> tuple[bool, bool]:
    """
    Return (console_verbose, file_verbose); the file follows --verbose.

    unless --log-file-verbose/--no-log-file-verbose overrides it.
    """
    file_verbose = verbose if log_file_verbose is None else log_file_verbose

    return verbose, file_verbose


def resolve_log_file(
    log_file: Path | str | None, *, command: str = "player"
) -> Path | None:
    """Resolve the effective log file: unset -> storage default, `none` -> off."""
    from sxm.api.storage.paths import default_log_file  # noqa: PLC0415

    if log_file is None:
        return default_log_file(command)
    if isinstance(log_file, str):
        return None
    return log_file
