"""Tests for the generic HTTP routing machinery."""

from __future__ import annotations

import asyncio
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

from aiohttp import web

from sxm.api.routing import (
    BaseRequestHandler,
    ProxyMatch,
    ProxyRoute,
    compile_route_pattern,
    route,
    trailing_slash_middleware,
)


class SampleHandler(BaseRequestHandler):
    """A handler with a literal route, a param route and a catch-all."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[Any, ...]] = []

    @route("GET", "/channels", "channels")
    async def channels(self, request: web.Request) -> web.StreamResponse:
        """Serve the channels list."""
        self.calls.append(("channels",))
        return web.Response(text="channels")

    @route("GET", "/channels/{channel_id}", "channel")
    async def channel(
        self, request: web.Request, channel_id: str
    ) -> web.StreamResponse:
        """Serve one channel by id."""
        self.calls.append(("channel", channel_id))
        return web.Response(text=channel_id)

    @route("GET", "/files/{tail:.+}", "file")
    async def file(self, request: web.Request, tail: str) -> web.StreamResponse:
        """Serve a catch-all file path."""
        self.calls.append(("file", tail))
        return web.Response(text=tail)


def sample_handler() -> SampleHandler:
    """Build a SampleHandler for the routing tests."""
    return SampleHandler()


def make_request(path: str, query_string: str = "") -> web.Request:
    """Build a request stub carrying only the path and query the middleware reads."""
    request = MagicMock()
    request.path = path
    request.query_string = query_string
    return cast("web.Request", request)


async def _run(
    handler: Callable[..., Awaitable[web.StreamResponse]], request: web.Request
) -> web.StreamResponse:
    """Run the middleware with a handler stub returning a sentinel response."""
    return await trailing_slash_middleware(request, handler)


def test_compile_route_pattern_escapes_literals_and_captures_params() -> None:
    """Test compile_route_pattern escaping literals and capturing params."""
    pattern = compile_route_pattern("/channels/{channel_id}/live.aac")

    assert pattern.match("/channels/octane/live.aac") is not None
    assert pattern.match("/channels/octane/other") is None
    assert pattern.match("/channels/a/b/live.aac") is None


def test_compile_route_pattern_uses_explicit_regex() -> None:
    """Test compile_route_pattern using an explicit regex for a param."""
    pattern = compile_route_pattern("/files/{tail:.+}")

    assert pattern.match("/files/a/b/c") is not None
    assert pattern.match("/files/") is None


def test_route_specs_collect_in_definition_order() -> None:
    """Test route_specs collecting specs in definition order."""
    specs = SampleHandler.route_specs()

    assert [spec.name for spec in specs] == ["channels", "channel", "file"]
    assert [spec.path for spec in specs] == [
        "/channels",
        "/channels/{channel_id}",
        "/files/{tail:.+}",
    ]


def test_routes_for_without_prefix_returns_a_copy() -> None:
    """Test routes_for without a prefix returning a copy of the routes."""
    handler = sample_handler()

    routes = handler.routes_for()

    assert routes == handler.routes
    assert routes is not handler.routes


def test_routes_for_with_prefix_mounts_routes_under_it() -> None:
    """Test routes_for mounting routes under a prefix."""
    handler = sample_handler()

    mounted = handler.routes_for("/api")

    assert [entry.path for entry in mounted] == [
        "/api/channels",
        "/api/channels/{channel_id}",
        "/api/files/{tail:.+}",
    ]
    assert all(isinstance(entry, ProxyRoute) for entry in mounted)
    assert mounted[0].handler == handler.routes[0].handler
    assert mounted[1].pattern.match("/api/channels/octane") is not None
    assert mounted[1].pattern.match("/channels/octane") is None
    assert mounted[2].pattern.match("/api/files/a/b") is not None


def test_match_returns_first_matching_route() -> None:
    """Test match returning the first matching route with its params."""
    handler = sample_handler()

    assert handler.match("/channels") == ProxyMatch("channels", {})
    assert handler.match("/channels/octane") == ProxyMatch(
        "channel", {"channel_id": "octane"}
    )
    assert handler.match("/files/a/b") == ProxyMatch("file", {"tail": "a/b"})


def test_match_returns_none_for_an_unmatched_path() -> None:
    """Test match returning None for a path no route serves."""
    handler = sample_handler()

    assert handler.match("/nowhere") is None
    assert handler.match("/channels/a/b") is None


def test_call_serves_the_matching_route() -> None:
    """Test __call__ serving the first route whose pattern matches."""
    handler = sample_handler()
    request = make_request("/channels/octane")

    response = asyncio.run(handler(request))

    assert response.status == HTTPStatus.OK
    assert handler.calls == [("channel", "octane")]


def test_call_returns_404_for_an_unmatched_path() -> None:
    """Test __call__ returning 404 for a path no route serves."""
    handler = sample_handler()
    request = make_request("/nowhere")

    response = asyncio.run(handler(request))

    assert response.status == HTTPStatus.NOT_FOUND


def test_route_entry_unpacks_match_info_into_the_handler() -> None:
    """Test _route_entry unpacking match_info into the handler."""
    handler = sample_handler()
    entry = BaseRequestHandler._route_entry(handler.routes[1])
    request = MagicMock()
    request.match_info = {"channel_id": "octane"}

    async def call_entry() -> web.StreamResponse:
        return await entry(request)

    response = asyncio.run(call_entry())

    assert response.status == HTTPStatus.OK
    assert handler.calls == [("channel", "octane")]


def test_register_routes_adds_routes_to_an_app() -> None:
    """Test register_routes adding every route onto an aiohttp app."""
    handler = sample_handler()
    app = web.Application()

    handler.register_routes(app, prefix="/api")

    resources = app.router.resources()
    assert len(resources) == 3
    assert {resource.canonical for resource in resources} == {
        "/api/channels",
        "/api/channels/{channel_id}",
        "/api/files/{tail}",
    }
    assert all(isinstance(resource, web.Resource) for resource in resources)


def test_register_routes_without_prefix_uses_bare_paths() -> None:
    """Test register_routes without a prefix using the bare paths."""
    handler = sample_handler()
    app = web.Application()

    handler.register_routes(app)

    assert {resource.canonical for resource in app.router.resources()} == {
        "/channels",
        "/channels/{channel_id}",
        "/files/{tail}",
    }


def test_trailing_slash_middleware_redirects_missing_slash() -> None:
    """Test trailing_slash_middleware redirecting a path missing its slash."""
    handler_response = web.Response(text="handler")
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]] = AsyncMock(
        return_value=handler_response
    )

    response = asyncio.run(_run(handler, make_request("/channels")))

    assert response.status == HTTPStatus.PERMANENT_REDIRECT
    assert response.headers["Location"] == "/channels/"


def test_trailing_slash_middleware_preserves_query_string() -> None:
    """Test trailing_slash_middleware preserving the query string on redirect."""
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]] = AsyncMock(
        return_value=web.Response(text="handler")
    )

    response = asyncio.run(_run(handler, make_request("/channels", "q=1")))

    assert response.status == HTTPStatus.PERMANENT_REDIRECT
    assert response.headers["Location"] == "/channels/?q=1"


def test_trailing_slash_middleware_passes_slashed_paths_through() -> None:
    """Test trailing_slash_middleware passing slashed paths through."""
    handler_response = web.Response(text="handler")
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]] = AsyncMock(
        return_value=handler_response
    )

    response = asyncio.run(_run(handler, make_request("/channels/")))

    assert response is handler_response


def test_trailing_slash_middleware_rejects_file_routes_with_a_slash() -> None:
    """Test trailing_slash_middleware rejecting file routes spelled with a slash."""
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]] = AsyncMock(
        return_value=web.Response(text="handler")
    )

    for path in ("/live.aac/", "/playlist.m3u8/", "/key.json/"):
        response = asyncio.run(_run(handler, make_request(path)))
        assert response.status == HTTPStatus.NOT_FOUND


def test_trailing_slash_middleware_passes_file_routes_through() -> None:
    """Test trailing_slash_middleware passing file routes without a slash through."""
    handler_response = web.Response(text="handler")
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]] = AsyncMock(
        return_value=handler_response
    )

    response = asyncio.run(_run(handler, make_request("/live.aac")))

    assert response is handler_response
