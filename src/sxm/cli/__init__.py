"""Console script for sxm."""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import pathlib
import sys
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Any, NoReturn, override

if TYPE_CHECKING:
    from collections.abc import Callable

from cyclopts import App, Parameter
from pydantic import BaseModel, ConfigDict

from sxm import QualitySize, SXMClient, XMChannel
from sxm.api.storage import configure_profile
from sxm.cli import common
from sxm.cli.options import (
    OPTION_LOG_FILE,
    OPTION_LOG_FILE_HANDLER,
    OPTION_LOG_FILE_VERBOSE,
    OPTION_LOG_HANDLER,
    LogFileHandlerChoice,
    LogHandlerChoice,
    _resolve_log_destinations,
    _resolve_log_levels,
)
from sxm.player.logging_utils import configure_root_logger
from sxm.player.utils import path_uri

try:
    from sxm.player.command import PlayerApp
except ImportError:  # player extra not installed (sxm server still works)
    from typing import Any as _Any

    PlayerApp = _Any  # type: ignore[assignment,misc]


ERROR_CSV_LINEUP_ONLY = "csv output is only available for the channel lineup"


class RootApp(App):
    """
    The root `sxm` app, stripping group options before subcommands.

    Cyclopts resolves commands from the token stream before binding
    parameters, so a `GroupApp` registered as a subcommand never sees
    its own leading options. Strip them here, at the root, where the
    full token list is still available.
    """

    @override
    def __call__(self, tokens=None, **kwargs):  # noqa: ANN001, ANN003, ANN204
        """Dispatch via the meta app, which binds the universal options."""
        if tokens is None:
            tokens = sys.argv[1:]
        elif isinstance(tokens, str):
            tokens = tokens.split()
        else:
            tokens = list(tokens)
        if self._meta_parent is None and not getattr(self, "_meta_active", False):
            # the meta default binds --output/--cache-dir from anywhere in
            # the token stream into CONTEXT, then re-dispatches; the meta
            # app itself (whose _meta_parent is this app) skips this
            return self.meta(_hoist_global_options(self, tokens), **kwargs)
        # the meta app's command table lives on its parent
        commands = (
            self._meta_parent._commands  # noqa: SLF001
            if self._meta_parent is not None
            else self._commands
        )
        if tokens and isinstance(commands.get(tokens[0]), GroupApp):
            group = commands[tokens[0]]
            tokens = [*tokens[:1], *group._strip_group_options(tokens[1:])]  # noqa: SLF001  # type: ignore[ty:missing-attribute]
        if (
            tokens
            and len(tokens) > 1
            and isinstance(commands.get(tokens[0]), PlayerApp)
        ):
            # PlayerApp.__call__ never runs via parent dispatch either;
            # prepare the player-class options here so help shows them
            player = commands[tokens[0]]
            prepare = getattr(player, "_prepare", None)
            if prepare is not None:
                try:
                    prepare(tokens[1:])
                except Exception as err:
                    handle = getattr(player, "_handle_parse_error", None)
                    if handle is not None:
                        handle(err, tokens[1:])  # exits like a usage error
                    raise
        return super().__call__(tokens, **kwargs)


app = RootApp(name="sxm")


class OutputChoice(StrEnum):
    """Format command results are printed in."""

    AUTO = "auto"
    RICH = "rich"
    JSON = "json"


class ChannelsOutputChoice(StrEnum):
    """Format `sxm channels` results are printed in."""

    AUTO = "auto"
    RICH = "rich"
    JSON = "json"
    CSV = "csv"


class DownloadFormat(StrEnum):
    """Container an episode download is saved in."""

    M4A = "m4a"
    MP3 = "mp3"
    AAC = "aac"


class Context(BaseModel):
    """
    Process-wide options for the `sxm` command.

    Set once by the root default command and read by every subcommand,
    so universally used options live on `sxm` itself rather than on
    each command group.
    """

    model_config = ConfigDict(extra="ignore")

    output: OutputChoice | ChannelsOutputChoice = ChannelsOutputChoice.AUTO
    cache_dir: pathlib.Path | None = None
    profile: str = "default"
    quality: QualitySize = QualitySize.LARGE_256k
    verbose: bool = False
    quiet: bool = False
    # only read by `sxm server` / `sxm player`, but defined here so any
    # command can use them
    log_file: pathlib.Path | None = None
    log_handler: LogHandlerChoice = LogHandlerChoice.AUTO
    log_file_handler: LogFileHandlerChoice = LogFileHandlerChoice.JSON
    log_file_verbose: bool | None = None


# commands read the context set by the root default before dispatching
CONTEXT = Context()


OPTION_VERBOSE = Annotated[
    bool, Parameter(alias="-v", env_var="SXM_DEBUG", help="Enable debug logging")
]
OPTION_QUIET = Annotated[
    bool,
    Parameter(
        alias="-q",
        env_var="SXM_QUIET",
        help="Reduce logging verbosity (ERROR level)",
    ),
]


def _by_value(type_: type, tokens: list) -> object:  # type: ignore[ty:missing-type-argument]
    # Cyclopts matches Enum members by name (`large-256k`); the CLI takes
    # the member value (`LARGE`), as click did
    return type_(tokens[0].value)


OPTION_QUALITY = Annotated[
    QualitySize,
    Parameter(
        env_var="SXM_QUALITY",
        help="Sets stream quality.",
        converter=_by_value,
        choices=[member.value for member in QualitySize],
        show_default=lambda value: value.value,
    ),
]
OPTION_OUTPUT = Annotated[
    OutputChoice,
    Parameter(
        alias="-o",
        env_var="SXM_OUTPUT",
        help=(
            "Command output format: rich, json, or auto "
            "(rich when attached to a terminal, json otherwise)"
        ),
    ),
]
# only the lineup has a csv form, so the `channels` group takes its own
# choices and Cyclopts rejects csv on every other command
OPTION_CHANNELS_OUTPUT = Annotated[
    ChannelsOutputChoice,
    Parameter(
        alias="-o",
        env_var="SXM_OUTPUT",
        help=(
            "Command output format: rich, json, or auto (rich when attached to a "
            "terminal, json otherwise); csv prints the lineup as CSV"
        ),
    ),
]


# like the other path options, resolve --cache-dir to an absolute path
# at parse time so the storage root never depends on the working directory
def _resolve_path(type_: type, tokens: list) -> object:  # type: ignore[ty:missing-type-argument]
    return type_(tokens[0].value).resolve() if tokens else None


OPTION_CACHE_DIR = Annotated[
    pathlib.Path | None,
    Parameter(
        env_var="SXM_CACHE_DIR",
        help=(
            "Storage root for the channel lineup cache (and secrets); "
            "defaults to the platform cache directory under sxm-player"
        ),
        converter=_resolve_path,
    ),
]


def _validate_profile_token(type_: type, tokens: list) -> object:  # noqa: ARG001  # type: ignore[ty:missing-type-argument]
    """Validate the --profile value; the converter protocol requires type_."""
    from sxm.api.storage.paths import validate_profile  # noqa: PLC0415

    return validate_profile(tokens[0].value) if tokens else "default"


OPTION_PROFILE = Annotated[
    str,
    Parameter(
        alias="-P",
        env_var="SXM_PROFILE",
        help=(
            "Auth profile name; isolates the stored credentials from other "
            "profiles (e.g. E2E tests). Defaults to the `default` profile"
        ),
        converter=_validate_profile_token,
    ),
]


OPTION_DOWNLOAD_FORMAT = Annotated[
    DownloadFormat | None,
    Parameter(
        alias="--format",
        converter=_by_value,
        choices=[member.value for member in DownloadFormat],
        help=(
            "Audio format to save: m4a, mp3 or aac (defaults to m4a; "
            "m4a and mp3 need the PyAV library)"
        ),
    ),
]


def _setup_logging(*, verbose: bool, quiet: bool) -> None:
    if verbose:
        logging.basicConfig(level=logging.DEBUG)
    elif quiet:
        logging.basicConfig(level=logging.ERROR)
    else:
        logging.basicConfig(level=logging.INFO)
        # httpx logs every request at INFO, which drowns out useful output
        logging.getLogger("httpx").setLevel(logging.WARNING)


def _wants_json(output: OutputChoice | ChannelsOutputChoice) -> bool:
    # auto follows the terminal: rich for humans, json for pipes and scripts
    if output == OutputChoice.AUTO:
        return not sys.stdout.isatty()
    return output == OutputChoice.JSON


# Global options bound by the meta launcher, wherever they appear.
# (flag, takes_value) — hoisted ahead of the subcommand token so the
# meta default can bind them; the subcommand re-parses without them.
_GLOBAL_OPTIONS: tuple[tuple[str, bool], ...] = (
    ("--output", True),
    ("-o", True),
    ("--cache-dir", True),
    ("--profile", True),
    ("-P", True),
    ("--quality", True),
    ("--verbose", False),
    ("-v", False),
    ("--quiet", False),
    ("-q", False),
    ("--log-file", True),
    ("-l", True),
    ("--log-handler", True),
    ("--log-file-handler", True),
    ("--log-file-verbose", False),
    ("--no-log-file-verbose", False),
    ("--no-verbose", False),
    ("--no-quiet", False),
)
_GLOBAL_BY_FLAG = dict(_GLOBAL_OPTIONS)


def _hoist_global_options(root: RootApp, tokens: list[str]) -> list[str]:
    """
    Move global options ahead of the subcommand token.

    The meta launcher binds globals only before the subcommand; hoisting
    lets `sxm player --cache-dir X` bind like `sxm --cache-dir X player`.
    `=`-forms are left in place. Returns `tokens` unchanged when there
    is no subcommand or no global option after it.
    """
    commands = root._commands  # noqa: SLF001
    index = next((i for i, t in enumerate(tokens) if t in commands), None)
    if index is None:
        return tokens
    tail = tokens[index + 1 :]
    hoisted: list[str] = []
    kept: list[str] = []
    skip = False
    for token in tail:
        if skip:
            skip = False
            hoisted.append(token)
            continue
        if token in _GLOBAL_BY_FLAG:
            hoisted.append(token)
            if _GLOBAL_BY_FLAG[token]:
                skip = True
            continue
        kept.append(token)
    if not hoisted:
        return tokens
    return [*tokens[:index], *hoisted, tokens[index], *kept]


def _parse_via_subcommand(
    root: RootApp, tokens: tuple[str, ...]
) -> tuple[Any, Any, dict[str, Any]]:
    """
    Parse through the subcommand app when one is named.

    `root.parse_args` resolves the command but never runs the subcommand
    app's own `__call__`, so a `PlayerApp`'s two-pass parse (player-class
    options, config-file `Dict`) would be skipped. Parsing through the
    subcommand app (which runs `PlayerApp.__call__` first) keeps it;
    `parse_args` is a pure parse, so it never invokes the command twice.
    """
    if tokens:
        sub = root._commands.get(tokens[0])  # noqa: SLF001
        if sub is not None and not isinstance(sub, GroupApp):
            try:
                prepare = getattr(sub, "_prepare", None)
                if prepare is not None:
                    prepare(tokens[1:])
                return sub.parse_args(tokens[1:])  # type: ignore[ty:missing-union-attribute]
            except Exception as err:
                handle = getattr(sub, "_handle_parse_error", None)
                if handle is not None:
                    handle(err, tokens[1:])  # exits like a usage error
                raise
    return root.parse_args(tokens)


def _root(root: RootApp) -> Callable[[], None]:  # type: ignore[valid-type]
    """Meta default binding the universal options into CONTEXT."""

    def launcher(
        *tokens: Annotated[str, Parameter(show=False, allow_leading_hyphen=True)],
        output: OPTION_CHANNELS_OUTPUT = ChannelsOutputChoice.AUTO,
        cache_dir: OPTION_CACHE_DIR = None,
        profile: OPTION_PROFILE = "default",
        quality: OPTION_QUALITY = QualitySize.LARGE_256k,
        verbose: OPTION_VERBOSE = False,
        quiet: OPTION_QUIET = False,
        log_file: OPTION_LOG_FILE = None,
        log_handler: OPTION_LOG_HANDLER = LogHandlerChoice.AUTO,
        log_file_handler: OPTION_LOG_FILE_HANDLER = LogFileHandlerChoice.JSON,
        log_file_verbose: OPTION_LOG_FILE_VERBOSE = None,
    ) -> None:
        """Bind the universal options into CONTEXT, then dispatch."""
        from sxm.cli.options import resolve_log_file  # noqa: PLC0415

        # the profile is process-global: set it before any command (or the
        # library code behind it) resolves the secrets backend. configure_profile
        # also exports SXM_PROFILE so spawned workers inherit the binding
        configure_profile(profile)
        # the unset log file's default name follows the command (`sxm
        # server` -> server.log, anything else -> player.log); hoisting
        # moved any global options ahead of this token already
        default_name = "server" if tokens[:1] == ("server",) else "player"
        log_file = resolve_log_file(log_file, command=default_name)  # type: ignore[arg-type]
        # configure the root logger here, before anything logs: the runner
        # and server log their own "File logging enabled" line right after
        # reconfiguring, and this makes the binding line land in the file
        # instead of being dropped before any handler exists. configure_root_logger
        # is idempotent, so the runner and server reconfiguring is harmless
        console_handler, file_handler_choice = _resolve_log_destinations(
            log_file,
            quiet=quiet,
            log_handler=log_handler,
            log_file_handler=log_file_handler,
        )
        console_verbose, file_verbose = _resolve_log_levels(
            verbose=verbose, log_file_verbose=log_file_verbose
        )
        configure_root_logger(
            "DEBUG" if console_verbose else "INFO",
            log_file,
            console_handler,
            file_handler_choice,
            "DEBUG" if file_verbose else "INFO",
        )
        # log the binding now that a handler exists, so the line lands in the
        # file instead of being dropped before any handler existed
        logging.getLogger(__name__).info(
            "Auth profile bound: %s (env SXM_PROFILE=%s)",
            profile,
            os.environ.get("SXM_PROFILE", "<unset>"),
        )
        if log_file is not None:
            logging.getLogger(__name__).info(
                "File logging enabled: %s (%s, %s)",
                path_uri(log_file),
                file_handler_choice.value,
                "DEBUG" if file_verbose else "INFO",
            )
        context = Context(
            output=output,
            cache_dir=cache_dir,
            profile=profile,
            quality=quality,
            verbose=verbose,
            quiet=quiet,
            log_file=log_file,
            log_handler=log_handler,
            log_file_handler=log_file_handler,
            log_file_verbose=log_file_verbose,
        )
        # keep the module singleton in sync for direct (non-meta) calls
        CONTEXT.output = context.output
        CONTEXT.cache_dir = context.cache_dir
        CONTEXT.profile = context.profile
        CONTEXT.quality = context.quality
        CONTEXT.verbose = context.verbose
        CONTEXT.quiet = context.quiet
        CONTEXT.log_file = context.log_file
        CONTEXT.log_handler = context.log_handler
        CONTEXT.log_file_handler = context.log_file_handler
        CONTEXT.log_file_verbose = context.log_file_verbose
        command, bound, ignored = _parse_via_subcommand(root, tokens)
        additional_kwargs = {}
        if "context" in ignored:
            additional_kwargs["context"] = context
        if (
            output == ChannelsOutputChoice.CSV
            and getattr(command, "__name__", "") != "channels"
        ):
            # only the lineup's default command has a ChannelsOutputChoice
            # slot; every other command's output slot is OutputChoice
            # only the lineup command declares ChannelsOutputChoice; every
            # other command's output slot is OutputChoice, which has no csv
            _error("csv output is only available for the channel lineup")
            raise SystemExit(2)
        command(*bound.args, **bound.kwargs, **additional_kwargs)

    return launcher


app.meta.default(_root(app))


def _emit_json(payload: dict[str, Any] | list[Any]) -> None:
    print(json.dumps(payload, indent=2))  # noqa: T201


def _emit_lineup_csv(raw_channels: list[dict[str, Any]]) -> None:
    """Print the lineup as CSV, one channel per row in lineup order."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(("channel_number", "name", "channel_id", "type"))
    for raw_channel in raw_channels:
        channel = XMChannel.from_dict(raw_channel)
        if channel.is_xtra:
            channel_type = "xtra"
        elif channel.ip_only:
            channel_type = "streaming"
        else:
            channel_type = "satellite"
        writer.writerow(
            (channel.channel_number, channel.name, channel.id, channel_type)
        )
    print(buffer.getvalue(), end="")  # noqa: T201


def _error(message: str) -> None:
    """Print an error message in red to stderr."""
    common.stderr_console().print(common.markdown_text(message, style="red"))


def _warning(message: str) -> None:
    """Print a warning message in yellow to stderr."""
    common.stderr_console().print(common.markdown_text(message, style="yellow"))


def _fail(message: str, output: OutputChoice | ChannelsOutputChoice) -> NoReturn:
    if _wants_json(output):
        _emit_json({"error": message})
    else:
        _error(message)
    raise SystemExit(1)


NOT_LOGGED_IN = (
    "Not logged in. Run 'sxm auth login' first. "
    "See the [Credentials](https://angellusmortis.github.io/sxm-player/stable/usage/#credentials) docs."  # noqa: E501
)


def _is_logged_in() -> bool:
    """Return whether stored credentials exist with a live refresh token."""
    import asyncio  # noqa: PLC0415

    from sxm.api.credentials import Credentials  # noqa: PLC0415

    creds = asyncio.run(Credentials.load())
    return bool(
        creds is not None
        and creds.refresh_token
        and not creds.is_expired("refresh_token_expires_at")
    )


def _verify_logged_in() -> bool:
    """Return whether stored credentials still refresh against SXM."""
    import asyncio  # noqa: PLC0415

    from sxm.api.credentials import Credentials  # noqa: PLC0415

    return asyncio.run(Credentials.verify())


def _require_login(output: OutputChoice | ChannelsOutputChoice) -> None:
    """Fail unless stored credentials still refresh against SXM."""
    if not _verify_logged_in():
        _fail(NOT_LOGGED_IN, output)


def _fail_already_logged_in() -> NoReturn:
    _error("Already logged in. Run 'sxm auth logout' or 'sxm auth export' first.")
    raise SystemExit(1)


def _fail_not_logged_in() -> NoReturn:
    _error(NOT_LOGGED_IN)
    raise SystemExit(1)


def _resolve_channel_filter(
    sxm: SXMClient, channel_id: str | None, output: OutputChoice | ChannelsOutputChoice
) -> XMChannel | None:
    """Resolve the optional `--channel-id` filter to an XMChannel."""
    if channel_id is None:
        return None
    channel = sxm.get_channel(channel_id)
    if channel is None:
        _fail(f"No channel found for '{channel_id}'", output)
    return channel


class GroupApp(App):
    """
    An App whose group options may precede a subcommand name.

    Cyclopts binds leading options to the default command, so
    `channels --verbose now-playing octane` would leave `octane` unused.
    Strip the group's own value-taking options (and bare flags) from
    in front of a subcommand token; the subcommand re-declares them.
    """

    @override
    def __call__(self, tokens=None, **kwargs):  # noqa: ANN001, ANN003, ANN204
        """Dispatch, stripping group options before subcommands."""
        # called directly (not via the root app); the root strips first
        if tokens is None:
            tokens = sys.argv[1:]
        elif isinstance(tokens, str):
            tokens = tokens.split()
        else:
            tokens = list(tokens)
        return super().__call__(self._strip_group_options(tokens), **kwargs)

    def _strip_group_options(self, tokens: list[str]) -> list[str]:
        for index, token in enumerate(tokens):
            if token in self._commands and token not in ("--help", "-h", "--version"):
                kept: list[str] = []
                skip = False
                for tok in tokens[:index]:
                    if skip:
                        skip = False
                        continue
                    if tok.startswith("-") and "=" not in tok:
                        skip = True  # drop the option and its value
                        continue
                    if tok.startswith("-"):
                        continue
                return kept + tokens[index:]
        return tokens


__all__ = [
    "_DownloadProgress",
    "_EpisodeDownloadError",
    "_download_segment",
    "_episode_audio_seconds",
    "_format_rate",
    "_format_seconds",
    "_iter_download_audio",
    "_remove_partial_download",
    "_write_audio_file",
    "app",
    "auth_app",
    "channels_app",
    "episodes_app",
    "episodes_download",
    "main",
    "shows_app",
]

from sxm.cli.auth import auth_app  # noqa: E402
from sxm.cli.channels import channels_app  # noqa: E402
from sxm.cli.episodes import (  # noqa: E402
    _download_segment,
    _DownloadProgress,
    _episode_audio_seconds,
    _EpisodeDownloadError,
    _format_rate,
    _format_seconds,
    _iter_download_audio,
    _remove_partial_download,
    _write_audio_file,
    episodes_app,
    episodes_download,
)
from sxm.cli.shows import shows_app  # noqa: E402

app.command(auth_app, name="auth")
app.command(channels_app, name="channels")
app.command(shows_app, name="shows")
app.command(episodes_app, name="episodes")


def main(args: list[str] | None = None) -> None:
    """
    Entrypoint for the SXM CLI; `args` defaults to sys.argv[1:], so callers.

    (the sxm.player module alias) can dispatch into a subcommand directly.
    """
    app(args)


def _player_unavailable() -> None:
    """Stands in for the player commands without the player extra installed."""
    _error(
        "the player commands need the 'player' extra: pip install 'sxm-player[player]'"
    )
    raise SystemExit(1)


from sxm.cli.server import server_app  # noqa: E402

app.command(server_app, name="server")

# the player commands live in sxm.player, whose dependencies ship as the
# 'player' extra; without them the `sxm` CLI still works and the commands
# explain how to enable them
try:
    from sxm.cli.db import db_app
    from sxm.cli.player import player_app
except ImportError:
    app.command(name="player")(_player_unavailable)
    app.command(name="db")(_player_unavailable)
else:
    app.command(player_app, name="player")
    app.command(db_app, name="db")


if __name__ == "__main__":
    main()
