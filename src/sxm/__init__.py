"""Top-level package for sxm."""

from sxm.client import (
    HLS_AES_KEY,
    AuthenticationError,
    ConfigurationError,
    SegmentRetrievalException,
    SXMClient,
    SXMClientAsync,
    SXMError,
)
from sxm.http import make_http_handler, run_http_server
from sxm.models import (
    QualitySize,
    RegionChoice,
    XMAlbum,
    XMArt,
    XMArtist,
    XMCategory,
    XMChannel,
    XMCut,
    XMCutMarker,
    XMEpisode,
    XMEpisodeMarker,
    XMHLSInfo,
    XMImage,
    XMLiveChannel,
    XMMarker,
    XMPosition,
    XMShow,
    XMSong,
)

__author__ = "Christopher Bailey"
__email__ = "cbailey@mort.is"
__all__ = [
    "HLS_AES_KEY",
    "AuthenticationError",
    "ConfigurationError",
    "QualitySize",
    "RegionChoice",
    "SXMClient",
    "SXMClientAsync",
    "SXMError",
    "SegmentRetrievalException",
    "XMAlbum",
    "XMArt",
    "XMArtist",
    "XMCategory",
    "XMChannel",
    "XMCut",
    "XMCutMarker",
    "XMEpisode",
    "XMEpisodeMarker",
    "XMHLSInfo",
    "XMImage",
    "XMLiveChannel",
    "XMMarker",
    "XMPosition",
    "XMShow",
    "XMSong",
    "make_http_handler",
    "run_http_server",
]
