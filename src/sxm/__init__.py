"""
Top-level package for sxm: the SXM API client and the pluggable player.

The client and HLS-proxy building blocks live in the `sxm.api` subpackage
and the supervised player in `sxm.player`; this module re-exports the
client's public surface so `from sxm import SXMClient` keeps working.
"""

from sxm.api import (
    SegmentRetrievalException,
    SXMClient,
    SXMClientAsync,
    SXMError,
    make_http_handler,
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
    "make_http_handler",
    "run_http_server",
    "trailing_slash_middleware",
]
