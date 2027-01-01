"""CLI command for the sxm HLS proxy server (`sxm server`)."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, override

if TYPE_CHECKING:
    from collections.abc import Callable

from cyclopts import App, Parameter

from sxm import QualitySize
from sxm.api.http import run_http_server
from sxm.cli import CONTEXT, Context
from sxm.cli.options import (
    OPTION_CACHE_DIR,
    OPTION_HOST,
    OPTION_LOG_FILE,
    OPTION_LOG_FILE_HANDLER,
    OPTION_LOG_FILE_VERBOSE,
    OPTION_LOG_HANDLER,
    OPTION_PORT,
    OPTION_PRECACHE,
    OPTION_QUALITY,
    OPTION_QUIET,
    OPTION_VERBOSE,
    LogFileHandlerChoice,
    LogHandlerChoice,
    _resolve_log_destinations,
    _resolve_log_levels,
)
from sxm.player.logging_utils import configure_root_logger, keep_previous_log


class ServerApp(App):
    """Dispatch through the meta app, which binds the logging options."""

    @override
    def __call__(self, tokens=None, **kwargs):  # noqa: ANN001, ANN003, ANN204
        """Dispatch via the meta app."""
        if self._meta_parent is None and not getattr(self, "_meta_active", False):
            return self.meta(tokens, **kwargs)
        return super().__call__(tokens, **kwargs)


server_app = ServerApp(name="server")


def _server_meta(app: App) -> Callable[[], None]:  # type: ignore[valid-type]
    """Meta default re-dispatching; the root meta binds every option."""

    def launcher(
        *tokens: Annotated[str, Parameter(show=False, allow_leading_hyphen=True)],
        log_file: OPTION_LOG_FILE = None,
        log_handler: OPTION_LOG_HANDLER = LogHandlerChoice.AUTO,
        log_file_handler: OPTION_LOG_FILE_HANDLER = LogFileHandlerChoice.JSON,
        log_file_verbose: OPTION_LOG_FILE_VERBOSE = None,
        cache_dir: OPTION_CACHE_DIR = None,
        quality: OPTION_QUALITY = QualitySize.LARGE_256k,
        verbose: OPTION_VERBOSE = False,
        quiet: OPTION_QUIET = False,
    ) -> None:
        """Bind every global option into CONTEXT, then dispatch."""
        CONTEXT.log_file = log_file
        CONTEXT.log_handler = log_handler
        CONTEXT.log_file_handler = log_file_handler
        CONTEXT.log_file_verbose = log_file_verbose
        CONTEXT.cache_dir = cache_dir
        CONTEXT.quality = quality
        CONTEXT.verbose = verbose
        CONTEXT.quiet = quiet
        app.__dict__["_meta_active"] = True
        app.meta.__dict__["_meta_active"] = True
        try:
            app(tokens)
        finally:
            app.__dict__["_meta_active"] = False
            app.meta.__dict__["_meta_active"] = False

    return launcher


server_app.meta.default(_server_meta(server_app))


def _run_proxy(
    *,
    quality: QualitySize,
    port: int,
    host: str,
    precache: bool,
    cache_dir: Path | None = None,
) -> int:
    """Run the HLS proxy in-process: no runner, no worker processes."""
    from sxm.api.client import SXMClient  # noqa: PLC0415
    from sxm.api.credentials import Credentials  # noqa: PLC0415
    from sxm.api.storage import configure as configure_storage  # noqa: PLC0415

    creds = asyncio.run(Credentials.load())
    if (
        creds is None
        or not creds.refresh_token
        or creds.is_expired("refresh_token_expires_at")
    ):
        logging.getLogger(__name__).error(
            "Not logged in. Run 'sxm auth login' first (see docs/usage.md#credentials)."
        )
        return 1
    if cache_dir is not None:
        configure_storage(cache_dir)
        os.environ["SXM_CACHE_DIR"] = str(cache_dir)
        os.environ["SXM_DATA_DIR"] = str(cache_dir)
    sxm = SXMClient(
        quality=quality,
        channel_cache=True,
        channel_cache_scope="http",
        credentials=creds,
    )
    run_http_server(
        sxm,
        port,
        ip=host,
        precache=precache,
    )
    return 0


@server_app.default
def server(
    *,
    port: OPTION_PORT = 9999,
    host: OPTION_HOST = "127.0.0.1",
    precache: OPTION_PRECACHE = True,
    context: Annotated[Context, Parameter(parse=False)] = CONTEXT,
) -> int:
    """Run the local SXM HLS proxy server (no player or archiver)."""
    console_handler, file_handler_choice = _resolve_log_destinations(
        context.log_file,
        quiet=context.quiet,
        log_handler=context.log_handler,
        log_file_handler=context.log_file_handler,
    )
    console_verbose, file_verbose = _resolve_log_levels(
        verbose=context.verbose, log_file_verbose=context.log_file_verbose
    )
    if context.log_file is not None:
        keep_previous_log(context.log_file)
    configure_root_logger(
        "DEBUG" if console_verbose else "INFO",
        context.log_file,
        console_handler,
        file_handler_choice,
        "DEBUG" if file_verbose else "INFO",
    )

    return _run_proxy(
        quality=context.quality,
        port=port,
        host=host,
        precache=precache,
        cache_dir=context.cache_dir,
    )
