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

from __future__ import annotations

from sxm.api.audio import (
    episode_filename,
    m4a_file_command,
    mp3_bitrate,
    mp3_file_command,
)
from sxm.api.client import (
    SegmentRetrievalException,
    SXMClient,
    SXMClientAsync,
    SXMError,
)
from sxm.api.hls import (
    StreamSegment,
    decrypt_segment,
    parse_stream_playlist,
)
from sxm.api.http import (
    make_apis,
    make_http_application,
    make_http_dispatcher,
    proxy_match,
    run_http_server,
)
from sxm.api.openapi import (
    DOCS_URL,
    OPENAPI_URL,
    SWAGGER_UI_HTML,
    build_openapi_spec,
    spec_path,
)
from sxm.api.payloads import (
    EpisodePayload,
    NowPlayingPayload,
    ShowDetailPayload,
    ShowPayload,
    channel_payload,
    channels_payload,
    episode_payload,
    now_playing_payload,
    show_detail_payload,
    show_payload,
)
from sxm.api.routing import (
    BaseRequestHandler,
    ProxyMatch,
    ProxyRoute,
    route,
    trailing_slash_middleware,
)
from sxm.api.shows import filter_items_by_channel

__all__ = [
    "DOCS_URL",
    "OPENAPI_URL",
    "SWAGGER_UI_HTML",
    "BaseRequestHandler",
    "EpisodePayload",
    "NowPlayingPayload",
    "ProxyMatch",
    "ProxyRoute",
    "SXMClient",
    "SXMClientAsync",
    "SXMError",
    "SegmentRetrievalException",
    "ShowDetailPayload",
    "ShowPayload",
    "StreamSegment",
    "build_openapi_spec",
    "channel_payload",
    "channels_payload",
    "decrypt_segment",
    "episode_filename",
    "episode_payload",
    "filter_items_by_channel",
    "m4a_file_command",
    "make_apis",
    "make_http_application",
    "make_http_dispatcher",
    "mp3_bitrate",
    "mp3_file_command",
    "now_playing_payload",
    "parse_stream_playlist",
    "proxy_match",
    "route",
    "run_http_server",
    "show_detail_payload",
    "show_payload",
    "spec_path",
    "trailing_slash_middleware",
]
