"""
Top-level package for sxm: the SXM API client and the pluggable player.

The client and HLS-proxy building blocks live in the `sxm.api` subpackage
and the supervised player in `sxm.player`; this module re-exports the
client's public surface so `from sxm import SXMClient` keeps working.
"""

from __future__ import annotations

from sxm.api import (
    DOCS_URL,
    OPENAPI_URL,
    SegmentRetrievalException,
    SXMClient,
    SXMClientAsync,
    SXMError,
    build_openapi_spec,
    make_apis,
    make_http_application,
    make_http_dispatcher,
    run_http_server,
    trailing_slash_middleware,
)
from sxm.models import (
    ChannelSort,
    ChannelType,
    MusicChannelType,
    QualitySize,
    SportsChannelType,
    TalkChannelType,
    XMAlbum,
    XMArtist,
    XMChannel,
    XMCut,
    XMCutMarker,
    XMEpisode,
    XMEpisodeMarker,
    XMImage,
    XMLiveChannel,
    XMMarker,
    XMShow,
    XMSong,
)

__author__ = "Christopher Bailey"
__email__ = "cbailey@mort.is"
__all__ = [
    "DOCS_URL",
    "OPENAPI_URL",
    "ChannelSort",
    "ChannelType",
    "MusicChannelType",
    "QualitySize",
    "SXMClient",
    "SXMClientAsync",
    "SXMError",
    "SegmentRetrievalException",
    "SportsChannelType",
    "TalkChannelType",
    "XMAlbum",
    "XMArtist",
    "XMChannel",
    "XMCut",
    "XMCutMarker",
    "XMEpisode",
    "XMEpisodeMarker",
    "XMImage",
    "XMLiveChannel",
    "XMMarker",
    "XMShow",
    "XMSong",
    "build_openapi_spec",
    "make_apis",
    "make_http_application",
    "make_http_dispatcher",
    "run_http_server",
    "trailing_slash_middleware",
]
