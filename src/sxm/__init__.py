"""Top-level package for sxm."""

from sxm.client import (
    SegmentRetrievalException,
    SXMClient,
    SXMClientAsync,
    SXMError,
)
from sxm.http import make_http_handler, run_http_server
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
]
