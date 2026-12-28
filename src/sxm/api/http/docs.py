"""HTTP routes for the documentation UI and OpenAPI spec."""

from __future__ import annotations

import json
from http import HTTPStatus

from aiohttp import web

from sxm.api.openapi import DOCS_URL, OPENAPI_URL, SWAGGER_UI_HTML, build_openapi_spec
from sxm.api.routing import BaseRequestHandler, route


class DocsRequestHandler(BaseRequestHandler):
    """
    Serves the Swagger UI page and the spec it reads

    `GET /` serves the Swagger UI page
    `GET /openapi.json` serves the OpenAPI description
    """

    @route("GET", "/", kind="docs")
    async def _docs_ui(self, _request: web.Request) -> web.Response:
        """Serves the Swagger UI page"""

        return web.Response(
            status=HTTPStatus.OK,
            body=SWAGGER_UI_HTML.encode("utf-8"),
            headers={"Content-Type": "text/html; charset=utf-8"},
        )

    @route("GET", "/openapi.json", kind="openapi")
    async def _openapi_spec(self, _request: web.Request) -> web.Response:
        """Serves the OpenAPI description"""

        return web.Response(
            status=HTTPStatus.OK,
            body=json.dumps(build_openapi_spec()).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
        )


__all__ = ["DOCS_URL", "OPENAPI_URL", "DocsRequestHandler"]
