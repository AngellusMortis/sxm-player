"""
HTTP server package for sxm.

Assembles the `channels`, `shows`, `episodes` and `docs` request handlers
and the unprefixed `key` handler into one aiohttp application.
`make_apis`, `make_http_application`, `make_http_dispatcher` and
`run_http_server` are the public entry points.
"""

from __future__ import annotations

import contextlib
import logging
import sys
from http import HTTPStatus
from typing import TYPE_CHECKING

from aiohttp import web

from sxm.api.openapi import DOCS_URL, OPENAPI_URL, SWAGGER_UI_HTML, build_openapi_spec
from sxm.api.routing import (
    BaseRequestHandler,
    ProxyMatch,
    ProxyRoute,
    trailing_slash_middleware,
)

from .channels import ChannelsRequestHandler
from .docs import DocsRequestHandler
from .episodes import EpisodesRequestHandler
from .key import KeyRequestHandler
from .shows import ShowsRequestHandler

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sxm.api.client import SXMClient, SXMClientAsync

__all__ = [
    "DOCS_URL",
    "OPENAPI_URL",
    "SWAGGER_UI_HTML",
    "ChannelsRequestHandler",
    "DocsRequestHandler",
    "EpisodesRequestHandler",
    "KeyRequestHandler",
    "ShowsRequestHandler",
    "build_openapi_spec",
    "make_apis",
    "make_http_application",
    "make_http_dispatcher",
    "proxy_match",
    "run_http_server",
]

log = logging.getLogger(__name__)

# URL prefix each handler is mounted under: the handlers own their relative
# routes, the package decides where each API lives
HANDLER_PREFIXES: dict[str, str] = {
    "key": "/key",
    "channels": "/api/channels",
    "shows": "/api/shows",
    "episodes": "/api/episodes",
    "docs": "/api/docs",
}


def make_apis(
    sxm: SXMClientAsync,
    *,
    precache: bool = True,
    on_segment: Callable[[str, float, str], None] | None = None,
) -> dict[str, BaseRequestHandler]:
    """
    Create the HTTP API handlers sharing one `SXMClientAsync`.

    Returns a dict keyed `key`, `channels`, `shows` and `episodes`. Each
    handler exposes a `cleanup` coroutine that releases what it holds.

    Parameters
    ----------
    sxm : SXMClientAsync
        SXM client to use
    precache : bool
        Keep a background loop caching the segments of the active
        channel's playlist. Defaults to `True`
    on_segment : Optional[Callable[[str, float, str], None]]
        Callback invoked with `(segment path, wall-clock air time, channel
        id)` each time a playlist segment is served. Defaults to `None`

    """
    return {
        "key": KeyRequestHandler(sxm),
        "channels": ChannelsRequestHandler(
            sxm, precache=precache, on_segment=on_segment
        ),
        "shows": ShowsRequestHandler(sxm),
        "episodes": EpisodesRequestHandler(sxm),
    }


async def _root_redirect(_request: web.Request) -> web.StreamResponse:
    # the bare root and API root have no handlers of their own; send them
    # to the docs UI
    return web.Response(
        status=HTTPStatus.PERMANENT_REDIRECT,
        headers={"Location": DOCS_URL},
    )


def make_http_dispatcher(
    apis: dict[str, BaseRequestHandler],
) -> Callable[[web.Request], Awaitable[web.StreamResponse]]:
    """
    Wrap the API handlers into one aiohttp request handler.

    Redirects `/` and `/api/` to the docs UI, then dispatches each request
    to the first handler whose route table matches the request path,
    answering `404` when none does. The docs handler is included even when
    `apis` does not supply one.
    """
    handlers: dict[str, BaseRequestHandler] = dict(apis)

    handlers.setdefault("docs", DocsRequestHandler())
    routes: list[ProxyRoute] = []
    for name, handler in handlers.items():
        routes.extend(handler.routes_for(HANDLER_PREFIXES[name]))

    async def dispatch(request: web.Request) -> web.StreamResponse:
        if request.path in ("/", "/api/"):
            return await _root_redirect(request)
        for route_ in routes:
            found = route_.pattern.match(request.path)
            if found is not None:
                return await route_.handler(request, **found.groupdict())
        return web.Response(status=HTTPStatus.NOT_FOUND)

    return dispatch


def make_http_application(
    sxm: SXMClientAsync,
    *,
    precache: bool = True,
    on_segment: Callable[[str, float, str], None] | None = None,
) -> web.Application:
    """
    Create and returns the aiohttp application serving the full proxy API.

    Mounts every route handler (docs included) behind
    `trailing_slash_middleware` and wires an `on_cleanup` hook that
    releases each handler's resources. It does not close the SXM session,
    since the caller owns the client.
    """
    app = web.Application(middlewares=[trailing_slash_middleware])

    app.router.add_get("/", _root_redirect)
    app.router.add_get("/api/", _root_redirect)

    apis = make_apis(sxm, precache=precache, on_segment=on_segment)
    handlers: dict[str, BaseRequestHandler] = {
        **apis,
        "docs": DocsRequestHandler(),
    }

    for name, handler in handlers.items():
        handler.register_routes(app, HANDLER_PREFIXES[name])

    async def on_cleanup(_app: web.Application) -> None:
        for handler in handlers.values():
            with contextlib.suppress(Exception):
                await handler.cleanup()

    app.on_cleanup.append(on_cleanup)
    return app


def proxy_match(path: str) -> ProxyMatch | None:
    """
    Match a request path against the proxy's route table.

    Returns the route's kind and captured path params without a handler
    instance, which is what lets other components (like the player's
    server worker) classify a request from its path alone. `kind` is one
    of `channels`, `channel`, `now-playing`, `playlist`, `aac`, `mp3`,
    `segment`, `key`, `shows`, `show`, `episodes`, `episode`,
    `episode-playlist`, `episode-aac`, `episode-mp3`, `episode-segment`,
    `docs` or `openapi`; `None` means the path names nothing the proxy
    serves.
    """
    classes = (
        ("channels", ChannelsRequestHandler),
        ("key", KeyRequestHandler),
        ("shows", ShowsRequestHandler),
        ("episodes", EpisodesRequestHandler),
        ("docs", DocsRequestHandler),
    )
    for name, cls in classes:
        prefix = HANDLER_PREFIXES[name]
        if not path.startswith(prefix):
            continue
        relative = path[len(prefix) :]
        for spec in cls.route_specs():
            found = spec.pattern.match(relative)
            if found is not None:
                return ProxyMatch(spec.kind, found.groupdict())
    return None


def run_http_server(
    sxm: SXMClient,
    port: int,
    ip: str = "0.0.0.0",  # noqa: S104
    logger: logging.Logger | None = None,
    *,
    precache: bool = True,
) -> None:
    """
    Create and runs an `aiohttp` web application that proxies SXM.

    HLS requests without authentication.

    You still need a valid SXM account with streaming rights,
    via the `SXMClient`.

    Parameters
    ----------
    port : int
        Port number to bind SXM Proxy server on
    sxm : SXMClient
        Authenticated client used to fetch channel data.
    logger : Optional[logging.Logger]
        Logger to report server events to, or None for a default.
    precache : bool
        Whether to pre-fetch the channel lineup at startup.
    ip : str
        IP address to bind SXM Proxy server on

    """
    if logger is None:
        logger = logging.getLogger(__name__)

    if not sxm.authenticate():
        logging.fatal("Could not log into SXM")
        sys.exit(1)

    app = make_http_application(sxm.async_client, precache=precache)

    # shut the session down cleanly on exit
    async def on_cleanup(_app: web.Application) -> None:
        await sxm.async_client.close_session()

    app.on_cleanup.append(on_cleanup)
    try:
        logger.info("running SXM proxy server on http://%s:%s", ip, port)
        logger.info("API docs: http://%s:%s%s", ip, port, DOCS_URL)
        web.run_app(
            app,
            host=ip,
            port=port,
            access_log=logger,
            print=None,
        )
    except KeyboardInterrupt:
        pass
    except OSError:
        # a bind failure (port already taken) is fatal: exit now instead of
        # limping on with no server
        logger.exception("Could not bind %s:%s", ip, port)
        sys.exit(1)
