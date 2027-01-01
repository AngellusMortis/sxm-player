"""Root-logger setup shared by the player and server CLIs."""

from __future__ import annotations

import logging
import logging.handlers
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast, override

if TYPE_CHECKING:
    from collections.abc import MutableMapping

import structlog
from rich.logging import RichHandler
from rich.text import Text

from sxm.cli.options import LogFileHandlerChoice, LogHandlerChoice


def keep_previous_log(log_file: Path) -> None:
    """Move the log file an earlier run left to `<base>.previous<.ext>`."""
    if log_file.is_file():
        Path(log_file).replace(_log_sibling(log_file, "previous"))


def rotate_log(log_file: Path) -> None:
    """
    Move the log file to `<base>.1<.ext>` and every older one up a number.

    The newest `LOG_ROTATE_KEEP` rotated files are kept. Processes writing
    through `configure_root_logger` reopen the log file on their next record.
    """
    for number in range(LOG_ROTATE_KEEP - 1, 0, -1):
        rotated = _log_sibling(log_file, str(number))
        if rotated.is_file():
            Path(rotated).replace(_log_sibling(log_file, str(number + 1)))
    if log_file.is_file():
        Path(log_file).replace(_log_sibling(log_file, "1"))


def configure_root_logger(
    level: str,
    log_file: Path | None = None,
    log_handler: LogHandlerChoice | None = LogHandlerChoice.AUTO,
    log_file_handler: LogFileHandlerChoice = LogFileHandlerChoice.JSON,
    file_level: str | None = None,
) -> None:
    """Configure the root logger."""
    root_logger = logging.getLogger()
    if len(root_logger.handlers) == 0:
        # the file handler's level defaults to the console's; --quiet or a
        # --log-file-verbose/--no-log-file-verbose split decouples them
        if file_level is None:
            file_level = level

        # the handler levels only gate what a handler accepts; the root
        # logger's own level must drop below WARNING too or INFO records
        # are dropped before reaching any handler. Only destinations that
        # actually exist contribute: a suppressed console must not let
        # INFO records through to a WARNING-only file (and vice versa)
        destination_levels = []
        if log_handler is not None:
            destination_levels.append(getattr(logging, level))
        if log_file is not None:
            destination_levels.append(getattr(logging, file_level))
        # a fully suppressed setup (--quiet with no --log-file) still sets a
        # level: the logging machinery's last-resort handler keeps WARNING+
        # reachable, and nothing below that is emitted anywhere
        root_logger.setLevel(
            min(destination_levels) if destination_levels else getattr(logging, level)
        )

        if log_file is not None:
            log_file.parent.mkdir(parents=True, exist_ok=True)
            # every worker process writes the file itself, so each one
            # has to notice when the runner rotates it
            fh = logging.handlers.WatchedFileHandler(log_file)
            fh.setLevel(file_level)
            if log_file_handler == LogFileHandlerChoice.JSON:
                fh.setFormatter(_json_formatter())
            else:
                fh.setFormatter(logging.Formatter(LOG_FORMAT))
            root_logger.addHandler(fh)

        # log_handler None means the console is suppressed (--quiet);
        # a str mixin keeps the enum member comparable with its plain
        # value, which is what click/click's choice validation checks the
        # option default against
        if log_handler == LogHandlerChoice.AUTO:
            console = _default_console_handler(level)
        elif log_handler == LogHandlerChoice.RICH:
            console = _rich_console_handler(level)
        elif log_handler == LogHandlerChoice.JSON:
            console = _json_console_handler(level)
        elif log_handler == LogHandlerChoice.PLAIN:
            console = _plain_console_handler(level)
        else:
            console = None
        if console is not None:
            root_logger.addHandler(console)

    for name, cap in unrelated_loggers.items():
        logging.getLogger(name).setLevel(cap)


unrelated_loggers = {
    "httpx": logging.WARNING,
    "httpcore": logging.INFO,
    "urllib3.connectionpool": logging.INFO,
}

LOG_FORMAT = (
    "%(asctime)s %(processName)s %(name)s[%(process)d] %(levelname)s %(message)s"
)

LOG_ROTATE_KEEP = 5


# column width for the rich console's worker name, matched to the widest
# built-in worker name so every line lines up; longer names push their own
# line wider instead of being truncated
RICH_WORKER_WIDTH = len("status_check")
# green/yellow/red/blue are taken by rich's time, warning, error and path
# styling, so the worker column gets cyan
RICH_WORKER_STYLE = "cyan"


class _WorkerRichHandler(RichHandler):
    """
    Rich console handler that renders the speaking process's name.

    Rich's line shows the caller's file:line but not which worker process
    logged, so the name is rendered as a padded, styled column ahead of the
    message — mirroring the identity the other formats carry.
    """

    @override
    def render_message(self, record: logging.LogRecord, message: str) -> Text:
        # cast: upstream annotates ConsoleRenderable, but RichHandler always
        # builds the message from a Text internally
        message_text = cast("Text", super().render_message(record, message))
        worker_text = Text.styled(
            # cast: typeshed marks processName optional, but logging always
            # populates it ("MainProcess" for the runner, per-worker otherwise)
            cast("str", record.processName).ljust(RICH_WORKER_WIDTH),
            RICH_WORKER_STYLE,
        )
        return Text.assemble(worker_text, " ", message_text)


def _add_process_metadata(
    _logger: object, _method_name: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """Structlog processor: stamps pid and worker name on stdlib records."""
    record = event_dict.get("_record")
    if record is not None:
        event_dict["process"] = record.process
        event_dict["worker"] = record.processName
    return event_dict


def _rich_console_handler(level: str) -> logging.Handler:
    handler = _WorkerRichHandler(
        log_time_format="%Y-%m-%d %H:%M:%S",
        rich_tracebacks=True,
    )
    handler.setLevel(level)
    return handler


def _json_formatter() -> logging.Formatter:
    """Render stdlib log records as one JSON object per line."""
    return structlog.stdlib.ProcessorFormatter(
        processor=structlog.processors.JSONRenderer(),
        foreign_pre_chain=[
            structlog.stdlib.add_log_level,
            structlog.stdlib.add_logger_name,
            structlog.processors.TimeStamper(fmt="iso"),
            _add_process_metadata,
            # without it the renderer writes the traceback object's repr
            structlog.processors.format_exc_info,
        ],
    )


def _json_console_handler(level: str) -> logging.Handler:
    handler = logging.StreamHandler()
    handler.setLevel(level)
    handler.setFormatter(_json_formatter())
    return handler


def _plain_console_handler(level: str) -> logging.Handler:
    handler = logging.StreamHandler()
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    return handler


def _default_console_handler(level: str) -> logging.Handler:
    # an attached terminal gets rich's human-friendly rendering; piped
    # output goes to JSON so log tools can consume the lines
    if sys.stderr.isatty():
        return _rich_console_handler(level)
    return _json_console_handler(level)


def _log_sibling(log_file: Path, label: str) -> Path:
    """Names a log file's sibling: `player.log` becomes `player.<label>.log`."""
    return log_file.with_name(f"{log_file.stem}.{label}{log_file.suffix}")
