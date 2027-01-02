"""CLI command for the sxm HLS proxy server (`sxm server`)."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

if TYPE_CHECKING:
    from sxm import QualitySize

from cyclopts import App, Parameter

from sxm.api.http import run_http_server
from sxm.cli import CONTEXT, Context
from sxm.cli.options import (
    OPTION_HOST,
    OPTION_PORT,
    OPTION_PRECACHE,
    _resolve_log_destinations,
    _resolve_log_levels,
)
from sxm.player.logging_utils import configure_root_logger, keep_previous_log
from sxm.player.utils import path_uri

server_app = App(name="server")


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
    logging.getLogger(__name__).debug(
        "server credentials: %s", creds.describe() if creds else None
    )
    if (
        creds is None
        or not creds.refresh_token
        or creds.is_expired("refresh_token_expires_at")
    ):
        logging.getLogger(__name__).error(
            "Not logged in. Run 'sxm auth login' first. "
            "See the [Credentials](https://angellusmortis.github.io/sxm-player/stable/usage/#credentials) docs."  # noqa: E501
        )
        return 1
    if not asyncio.run(Credentials.verify()):
        logging.getLogger(__name__).error(
            "Stored credentials no longer refresh. "
            "Run 'sxm auth login' first. "
            "See the [Credentials](https://angellusmortis.github.io/sxm-player/stable/usage/#credentials) docs."  # noqa: E501
        )
        return 1
    creds = asyncio.run(Credentials.load())
    if creds is None:
        return 1  # verified above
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
    if context.log_file is not None:
        logging.getLogger(__name__).info(
            "File logging enabled: %s (%s, %s)",
            path_uri(context.log_file),
            file_handler_choice.value,
            "DEBUG" if file_verbose else "INFO",
        )

    return _run_proxy(
        quality=context.quality,
        port=port,
        host=host,
        precache=precache,
        cache_dir=context.cache_dir,
    )
