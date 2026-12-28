"""Generic HTTP routing machinery for aiohttp request handlers"""

from __future__ import annotations

import re
from http import HTTPStatus
from typing import (
    TYPE_CHECKING,
    Any,
    NamedTuple,
)

from aiohttp import web

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

__all__ = [
    "BaseRequestHandler",
    "ProxyMatch",
    "ProxyRoute",
    "compile_route_pattern",
    "route",
    "trailing_slash_middleware",
]

# the file routes never take a trailing slash; every other path is a
# directory or document and canonicalizes with one. `openapi.json` counts
# as a file even though its bytes are generated, because a json document
# URL spelled with a slash is a plain miss like the audio ones
FILE_ENDPOINT_RE = re.compile(r"\.(?:aac|m3u8|m4a|mp3|json)$")


# a route path parameter: `{name}` matches one path element and
# `{name:regex}` takes over the regex entirely
_ROUTE_PARAM_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)(?::(.+?))?\}")


def compile_route_pattern(path: str) -> re.Pattern[str]:
    """
    Builds the full-match pattern for a route path

    Literals stay escaped and each `{name}` becomes a named group, so the
    captured params come out under the names the route's handler takes.
    A `{name}` without an explicit regex matches a single path element;
    `{tail:.+}` spans slashes, which is how a catch-all owns the rest of
    a url.
    """

    parts: list[str] = []
    cursor = 0
    for match in _ROUTE_PARAM_RE.finditer(path):
        parts.append(re.escape(path[cursor : match.start()]))
        name, inner = match.group(1), match.group(2)
        parts.append(f"(?P<{name}>{inner if inner is not None else '[^/]+'})")
        cursor = match.end()
    parts.append(re.escape(path[cursor:]))
    return re.compile("".join(parts) + "$")


class _RouteSpec(NamedTuple):
    # what the `route` decorator records about one handler method: the
    # undecorated handler rides along under its name so `__init__` can
    # bind it to an instance later
    method: str
    path: str
    kind: str
    pattern: re.Pattern[str]
    handler: Callable[..., Any]
    name: str


def route(
    method: str, path: str, kind: str
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """
    Marks a `BaseRequestHandler` method as the handler for an HTTP route

    `kind` names the route for anything that classifies a path instead of
    serving it. Definition order is load-bearing: the first route whose
    pattern matches a request path serves it, so catch-all routes come
    last.
    """

    pattern = compile_route_pattern(path)

    def decorator(func: Any) -> Any:  # noqa: ANN401
        func.route_spec = _RouteSpec(method, path, kind, pattern, func, func.__name__)
        return func

    return decorator


class ProxyRoute(NamedTuple):
    """
    One route bound to a handler instance

    `kind` is whatever name the route was declared with. The `path` keeps
    aiohttp's own `{name}` spelling so `register_routes` can hand it to
    an app unchanged; `pattern` is the compiled full-match pattern the
    handler's own dispatcher classifies paths with.
    """

    method: str
    path: str
    kind: str
    pattern: re.Pattern[str]
    handler: Callable[..., Awaitable[web.StreamResponse]]


class ProxyMatch(NamedTuple):
    """The route a request path matched, with the captured path params"""

    kind: str
    params: dict[str, str]


class BaseRequestHandler:
    """
    A request handler whose routes are its decorated methods

    Subclasses declare routes with the `route` decorator; the base
    collects them in definition order, classifies request paths with
    `match`, serves them through `__call__` and mounts them onto an
    aiohttp app with `register_routes`. Anything the routes need beyond
    a request belongs to the subclass, whose `__init__` must call
    `super().__init__()` so the route table binds to the instance.
    """

    # the compiled route table, collected once per class
    _route_table: list[_RouteSpec] | None = None

    def __init__(self) -> None:
        # the route table in definition order (see `route`): canonical
        # routes first, catch-alls last
        self.routes: list[ProxyRoute] = [
            ProxyRoute(
                spec.method,
                spec.path,
                spec.kind,
                spec.pattern,
                getattr(self, spec.name),
            )
            for spec in type(self).route_specs()
        ]

    @classmethod
    def route_specs(cls) -> list[_RouteSpec]:
        """Collects the class's route table in definition order (once)"""

        table: list[_RouteSpec] | Any = cls.__dict__.get("_route_table")
        if not table:
            collected: list[_RouteSpec] = []
            for value in vars(cls).values():
                spec = getattr(value, "route_spec", None)
                if spec is not None:
                    collected.append(spec)
            table = collected
            cls._route_table = table
        return table  # type: ignore[ty:unsound-return]  # table is list[_RouteSpec] | Any

    def routes_for(self, prefix: str = "") -> list[ProxyRoute]:
        """Returns this handler's routes mounted under a url prefix"""

        if not prefix:
            return list(self.routes)
        mounted: list[ProxyRoute] = []
        for route_ in self.routes:
            path = prefix + route_.path
            mounted.append(
                ProxyRoute(
                    route_.method,
                    path,
                    route_.kind,
                    compile_route_pattern(path),
                    route_.handler,
                )
            )
        return mounted

    def match(self, path: str) -> ProxyMatch | None:
        """
        Matches a request path against the route table

        Returns the first route whose pattern matches, carrying the kind
        and the captured path params. `None` means the path names nothing
        the handler serves.
        """

        for entry in self.routes:
            found = entry.pattern.match(path)
            if found is not None:
                return ProxyMatch(entry.kind, found.groupdict())
        return None

    @staticmethod
    def _route_entry(
        route_: ProxyRoute,
    ) -> Callable[[web.Request], Awaitable[web.StreamResponse]]:
        # aiohttp hands the captured path params over in `match_info`, so
        # the adapter unpacks them into the same handler signature the
        # internal dispatcher uses
        async def entry_point(request: web.Request) -> web.StreamResponse:
            return await route_.handler(request, **request.match_info)

        return entry_point

    def register_routes(self, app: web.Application, prefix: str = "") -> None:
        """Adds every route this handler serves onto an aiohttp app"""

        for route_ in self.routes_for(prefix):
            app.router.add_route(route_.method, route_.path, self._route_entry(route_))

    async def __call__(self, request: web.Request) -> web.StreamResponse:
        """Routes a request onto the first route whose path matches"""

        for entry in self.routes:
            found = entry.pattern.match(request.path)
            if found is not None:
                # every handler takes the request plus the route's
                # captured path params; an empty dict names none
                return await entry.handler(request, **found.groupdict())
        return web.Response(status=HTTPStatus.NOT_FOUND)

    async def cleanup(self) -> None:
        """Releases whatever the subclass holds; nothing to release here"""


@web.middleware
async def trailing_slash_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    """
    Canonicalizes the trailing slash of every request path

    Directory and document routes (anything whose path does not end in a
    file extension) are canonical with a trailing slash, so a missing one
    gets a permanent redirect carrying the query string along. File
    routes never take a trailing slash: a `.aac`, `.m3u8`, `.m4a`, `.mp3`
    or `.json` path spelled with one is a plain miss, not a redirect.
    """

    path = request.path
    if path.endswith("/"):
        if FILE_ENDPOINT_RE.search(path[:-1]):
            # file routes never accept a trailing slash
            return web.Response(status=HTTPStatus.NOT_FOUND)
    elif not FILE_ENDPOINT_RE.search(path):
        location = f"{path}/"
        query = getattr(request, "query_string", "")
        if query:
            location = f"{location}?{query}"
        return web.Response(
            status=HTTPStatus.PERMANENT_REDIRECT, headers={"Location": location}
        )

    return await handler(request)
