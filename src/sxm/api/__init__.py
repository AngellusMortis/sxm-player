"""
Modules for interacting with the live SXM API and its HLS proxy.

The HTTP session (`session`), channel catalog (`catalog`), playback engines
(`linear`, `xtra`, `playback`), the combined client (`client`), live metadata
(`now_playing`), the HLS proxy server (`http`), the hand-maintained OpenAPI
description of its API (`openapi`), the payload builders the CLI and the
HTTP API share (`payloads`), and the on-disk lineup cache the
CLI-speed lookups use (`cache`). Public names are re-exported from
the top-level `sxm` package.
"""

from sxm.api.client import (
    SegmentRetrievalException,
    SXMClient,
    SXMClientAsync,
    SXMError,
)
from sxm.api.http import make_http_handler, run_http_server
from sxm.api.openapi import (
    DOCS_URL,
    OPENAPI_URL,
    SWAGGER_UI_HTML,
    build_openapi_spec,
    spec_path,
)
from sxm.api.payloads import (
    NowPlayingPayload,
    channel_payload,
    channels_payload,
    now_playing_payload,
)
from sxm.api.routing import (
    BaseRequestHandler,
    ProxyMatch,
    ProxyRoute,
    route,
    trailing_slash_middleware,
)

__all__ = [
    "DOCS_URL",
    "OPENAPI_URL",
    "SWAGGER_UI_HTML",
    "BaseRequestHandler",
    "NowPlayingPayload",
    "ProxyMatch",
    "ProxyRoute",
    "SXMClient",
    "SXMClientAsync",
    "SXMError",
    "SegmentRetrievalException",
    "build_openapi_spec",
    "channel_payload",
    "channels_payload",
    "make_http_handler",
    "now_playing_payload",
    "route",
    "run_http_server",
    "spec_path",
    "trailing_slash_middleware",
]
