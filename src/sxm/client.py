import asyncio
import base64
import bisect
import contextlib
import datetime
import json
import logging
import re
import time
import traceback
import urllib.parse
from collections import deque

# ty's stubs miss asyncio's CancelledError re-export; import it from the
# exceptions submodule instead (py3.8+), falling back to where py3.7 keeps it
try:
    from asyncio.exceptions import CancelledError
except ImportError:
    from concurrent.futures import CancelledError
from email.utils import parsedate_to_datetime
from enum import Enum
from http import HTTPStatus
from typing import (
    Any,
    AsyncGenerator,
    Callable,
    Dict,
    Iterator,
    List,
    Optional,
    Tuple,
    Union,
)

import httpx
from fake_useragent import UserAgent
from make_it_sync import make_sync
from tenacity import retry, stop_after_attempt, wait_exponential, wait_fixed
from ua_parser import user_agent_parser

from sxm.models import (
    ChannelSort,
    ChannelType,
    MusicChannelType,
    QualitySize,
    RegionChoice,
    SportsChannelType,
    TalkChannelType,
    XMChannel,
)

__all__ = ["SXMClient", "SXMClientAsync", "SegmentRetrievalException"]


FALLBACK_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:89.0) Gecko/20100101 Firefox/89.0"
)

# metronome clock-sync endpoint and the refresh cadence the web player
# settles into after its startup burst
METRONOME_PATH = "/time/v1/metronome"
METRONOME_INTERVAL = 15 * 60

# edge-gateway api behind the SXM web player: sessions, the unified
# channel catalog, playback and live metadata
EDGE_GATEWAY_BASE = "https://api.edge-gateway.siriusxm.com"
EDGE_IMAGE_BASE = "https://imgsrv-sxm-prod-device.streaming.siriusxm.com/"
# the "all channels" curated grouping page the web player browses
BROWSE_ALL_CHANNELS_PAGE_ID = "403ab6a5-d3c9-4c2a-a722-a94a6a5fd056"
BROWSE_ALL_CHANNELS_CONTAINER_ID = "3JoBfOCIwo6FmTpzM1S2H7"
BROWSE_ALL_CHANNELS_SET_ID = "5mqCLZ21qAwnufKT8puUiM"
BROWSE_PAGE_SIZE = 100
# seconds an anonymous fallback session waits before logging in again
# after playback turns it down, so a rejected password is not hammered
EDGE_LOGIN_COOLDOWN = 60
BROWSE_SUPPORTED_ENTITY_TYPES = [
    "interactive-free-form",
    "interactive-poll",
    "artist-station",
    "brand",
    "channel-linear",
    "channel-xtra",
    "container",
    "curated-grouping",
    "episode-audio",
    "episode-linear",
    "episode-podcast",
    "episode-video",
    "event",
    "experience",
    "genre",
    "league",
    "show",
    "show-podcast",
    "tag-topic",
    "talent",
    "team",
    "user-signal",
]

# XTRA playback: seconds of audio kept buffered past the live edge before
# more content is peeked, seconds exposed ahead of the live edge, and the
# number of segments kept behind it in the sliding window
XTRA_BUFFER_SECONDS = 90.0
XTRA_LOOKAHEAD_SECONDS = 30.0
XTRA_BACKFILL_SEGMENTS = 3
# per-attempt caps so a broken upstream cannot spin the tune/peek loop
XTRA_MAX_STREAMS_PER_PLAYLIST = 25
# clips ship 256k/96k/64k/32k variants; the legacy qualities map onto them
# (there is no 128k clip rendition)
XTRA_QUALITY_VARIANTS = {
    QualitySize.LARGE_256k: "256k",
    QualitySize.MEDIUM_128k: "96k",
    QualitySize.SMALL_64k: "64k",
}
XTRA_KEY_RE = re.compile(r"/playback/key/v1/([0-9a-f-]+)")

# linear playback: stream urls are tuned again this many seconds before
# they lapse, and a failed tune waits this long before the next one
LINEAR_RETUNE_MARGIN = 120
LINEAR_RETUNE_COOLDOWN = 30
# SXM's playlists hold a ~5h rewind window; only the newest segments are
# served so playlists stay small and players start near the live edge
LINEAR_WINDOW_SEGMENTS = 30
LINEAR_QUALITY_VARIANTS = {
    QualitySize.LARGE_256k: "256k",
    QualitySize.MEDIUM_128k: "128k",
    QualitySize.SMALL_64k: "64k",
}
LINEAR_KEY_URI_RE = re.compile(r'URI="[^"]*/playback/key/v1/([0-9a-f-]+)"')

# shortest gap in seconds between live metadata refreshes: well under a
# segment (about 10 s) so that every playlist reload brings fresh data
LIVE_UPDATE_INTERVAL = 5
# seconds past now a liveUpdate window reaches (SXM wants a window, then
# answers with its whole timeline whatever the window is)
LIVE_UPDATE_LOOKAHEAD = 100
# public feed of the cut airing right now on every linear channel
LOOKAROUND_URL = "https://lookaround-cache-prod.streaming.siriusxm.com/playbackservices/v1/live/lookAround"

# any of the filter enums, or a raw browse filter id string
ChannelTypeFilter = Union[
    ChannelType, MusicChannelType, TalkChannelType, SportsChannelType, str
]
ChannelSortFilter = Union[ChannelSort, str]


def _enum_value(value: Optional[Any]) -> Optional[str]:
    """Accepts a filter enum or a raw string id and returns the raw id"""

    if value is None:
        return None
    if isinstance(value, Enum):
        return str(value.value)
    return str(value)


def _json_object(response: httpx.Response) -> dict:
    """Decodes a JSON object body, treating anything else as an empty one"""

    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _parse_edge_time(value: Optional[str]) -> Optional[float]:
    """Parses an edge-gateway ISO timestamp into an epoch timestamp"""

    if not isinstance(value, str):
        return None
    try:
        dt = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def _parse_edge_expiry(value: Optional[str]) -> float:
    """Parses an edge-gateway ISO expiry into an epoch timestamp"""

    expiry = _parse_edge_time(value)
    if expiry is not None:
        return expiry
    # sessions last ~3h and stream urls ~24h; be conservative when the
    # expiry is missing
    return time.time() + 7200


def _format_edge_time(timestamp: float) -> str:
    """Formats an epoch timestamp as the millisecond ISO time SXM uses"""

    dt = datetime.datetime.fromtimestamp(timestamp, tz=datetime.timezone.utc)
    return f"{dt:%Y-%m-%dT%H:%M:%S}.{dt.microsecond // 1000:03d}Z"


def _redact_url(url: str) -> str:
    """Strips the signed part of a stream url so the rest is safe to log"""

    parsed = urllib.parse.urlparse(url)
    tail = "/".join(parsed.path.rsplit("/", 2)[-2:])
    return f"{parsed.scheme}://{parsed.netloc}/.../{tail}"


def _encode_browse_query(view_input: dict) -> str:
    """Encodes a browse ViewInput payload into the `q` url parameter"""

    encoded = base64.urlsafe_b64encode(
        json.dumps(view_input, separators=(",", ":")).encode()
    )
    return "1." + encoded.rstrip(b"=").decode()


def _edge_image_url(key: str, width: int, height: int) -> str:
    """
    Builds an absolute url for a relative browse image key

    the image server rejects bare keys (400); it expects the key plus
    resize edits base64-encoded into the path, exactly like the web player
    sends them
    """

    payload = {
        "key": key,
        "edits": [
            {"resize": {"width": width, "height": height}},
            {"format": {"type": "jpeg"}},
        ],
    }
    encoded = base64.b64encode(json.dumps(payload, separators=(",", ":")).encode())
    return EDGE_IMAGE_BASE + encoded.decode()


def _browse_item_to_channel_dict(item: dict) -> dict:
    """
    Maps a raw browse entity into the legacy channel dict shape

    the output matches what the old Everest `ChannelListing` module sent
    so `XMChannel.from_dict` keeps working for both sources
    """

    entity = item["entity"]
    decorations = item.get("decorations", {})
    texts = entity.get("texts", {})

    title = texts.get("title", {}).get("default", "")
    slug = texts.get("slug", {}).get("default") or title
    description = texts.get("description", {}) or {}
    short_description = description.get("short") or description.get("default") or ""
    medium_description = description.get("medium") or description.get("default") or ""

    images = []
    for kind, aspects in entity.get("images", {}).items():
        for aspect, variants in aspects.items():
            for _, image in sorted(variants.items()):
                url = image.get("url")
                if not url:
                    continue
                if url.startswith("http"):
                    image_url = url
                else:
                    image_url = _edge_image_url(
                        url, image.get("width", 0), image.get("height", 0)
                    )
                images.append(
                    {
                        "name": f"{kind}_{aspect}",
                        "url": image_url,
                        "height": image.get("height"),
                        "width": image.get("width"),
                    }
                )

    is_xtra = entity.get("type") == "channel-xtra"
    channel_number = decorations.get("channelNumber", 0)

    return {
        "channelGuid": entity.get("id", ""),
        "channelId": slug,
        "name": title,
        "streamingName": slug,
        "sortOrder": channel_number,
        "shortDescription": short_description,
        "mediumDescription": medium_description,
        "url": f"https://player.siriusxm.com/live/{slug}",
        "isAvailable": not decorations.get("unentitled", False),
        "isFavorite": False,
        "isMature": decorations.get("mature", False),
        # xtra channels never have a satellite feed
        "ipOnly": is_xtra,
        "siriusChannelNumber": channel_number,
        "isXtra": is_xtra,
        "images": {"images": images},
        "categories": {
            "categories": [{"categoryGuid": "", "name": decorations.get("genre", "")}]
        },
    }


def _edge_arts(images: Optional[dict]) -> List[dict]:
    """Maps a playback image set into legacy `creativeArts` entries"""

    arts = []
    for kind, aspects in (images or {}).items():
        for aspect, variants in (aspects or {}).items():
            if not variants:
                continue
            image = variants.get("preferredImage") or variants.get("defaultImage")
            if not image or not image.get("url"):
                continue

            url = image["url"]
            if not url.startswith("http"):
                # the image server only serves a key along with a resize
                if not image.get("width") or not image.get("height"):
                    continue
                url = _edge_image_url(url, image["width"], image["height"])
            arts.append(
                {
                    "type": "IMAGE",
                    "name": f"{kind}_{aspect}",
                    "url": url,
                    "height": image.get("height"),
                    "width": image.get("width"),
                }
            )

    return arts


def _edge_item_to_cut_marker(item: dict) -> Optional[dict]:
    """Maps a live timeline item into a legacy cut marker"""

    timestamp = _parse_edge_time(item.get("timestamp"))
    if timestamp is None or not item.get("id"):
        return None

    cut: dict = {"title": item.get("name") or "", "artists": []}
    if item.get("artistName"):
        cut["artists"].append({"name": item["artistName"]})
    if "SONG" in (item.get("cutFlags") or []):
        cut["cutContentType"] = "Song"

    arts = _edge_arts(item.get("images"))
    for art in arts:
        # consumers pick album art by the legacy size names
        art["size"] = "MEDIUM"
    if item.get("albumName") or arts:
        cut["album"] = {"title": item.get("albumName"), "creativeArts": arts}

    return {
        "assetGUID": item["id"],
        "time": round(timestamp * 1000),
        "duration": (item.get("duration") or 0) / 1000,
        "cut": cut,
    }


def _edge_episode_to_marker(episode: dict) -> Optional[dict]:
    """Maps a live timeline episode into a legacy episode marker"""

    timestamp = _parse_edge_time(episode.get("startTimestamp"))
    if timestamp is None or not episode.get("id"):
        return None

    name = episode.get("name") or ""
    show_name = episode.get("showName") or name

    return {
        "assetGUID": episode["id"],
        "time": round(timestamp * 1000),
        "duration": (episode.get("duration") or 0) / 1000,
        "episode": {
            "episodeGUID": episode["id"],
            "mediumTitle": name,
            "longTitle": name,
            "shortDescription": "",
            "longDescription": "",
            "show": {
                "showGUID": episode.get("showId") or "",
                "mediumTitle": show_name,
                "longTitle": show_name,
                "shortDescription": "",
                "longDescription": "",
                "creativeArts": _edge_arts(episode.get("showImages")),
            },
        },
    }


def _lookaround_cut_to_marker(channel: XMChannel, cut: dict) -> Optional[dict]:
    """Maps a lookAround cut into a legacy cut marker"""

    timestamp = _parse_edge_time(cut.get("validFrom"))
    if timestamp is None:
        return None

    time_ms = round(timestamp * 1000)
    legacy: dict = {"title": cut.get("name") or "", "artists": []}
    if cut.get("artistName"):
        legacy["artists"].append({"name": cut["artistName"]})

    return {
        # the feed has no cut ids; this one stays the same across polls
        "assetGUID": f"{channel.guid}-{time_ms}",
        "time": time_ms,
        # the feed does not say how long a cut runs
        "duration": 0,
        "cut": legacy,
    }


def _trim_live_playlist(text: str, prefix: str) -> Optional[str]:
    """
    Cuts a linear playlist down to its live edge and points it at the proxy

    only the newest `LINEAR_WINDOW_SEGMENTS` are kept, with segment paths
    moved under `prefix` and key uris rewritten to the `/key/<id>` route;
    returns None when the text is not a playlist with segments

    Raises
    ------
    ValueError
        If a sequence number or segment duration is malformed

    """

    header: List[str] = []
    segments: List[dict] = []
    media_sequence = 0
    discontinuity_sequence: Optional[int] = None
    key: Optional[str] = None
    # wall-clock time of the upcoming segment, tracked so the first segment
    # served still carries a date-time once the one SXM tagged is trimmed
    clock: Optional[float] = None
    tags: List[str] = []
    duration = 0.0

    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if not line:
            continue

        name, _, value = line.partition(":")
        if name == "#EXT-X-MEDIA-SEQUENCE":
            media_sequence = int(value)
        elif name == "#EXT-X-DISCONTINUITY-SEQUENCE":
            discontinuity_sequence = int(value)
        elif name == "#EXT-X-KEY":
            # the key applies to every segment up to the next key line
            key = LINEAR_KEY_URI_RE.sub(r'URI="/key/\1"', line)
        elif not line.startswith("#"):
            segments.append({"tags": tags, "uri": line, "key": key, "clock": clock})
            if clock is not None:
                clock += duration
            tags = []
            duration = 0.0
        elif (
            segments
            or tags
            or name in {"#EXTINF", "#EXT-X-DISCONTINUITY", "#EXT-X-PROGRAM-DATE-TIME"}
        ):
            if name == "#EXTINF":
                duration = float(value.split(",")[0])
            elif name == "#EXT-X-PROGRAM-DATE-TIME":
                clock = _parse_edge_time(value)
            tags.append(line)
        else:
            header.append(line)

    if header[:1] != ["#EXTM3U"] or not segments:
        return None

    dropped = segments[:-LINEAR_WINDOW_SEGMENTS]
    kept = segments[-LINEAR_WINDOW_SEGMENTS:]

    lines = [*header, f"#EXT-X-MEDIA-SEQUENCE:{media_sequence + len(dropped)}"]
    # each discontinuity trimmed off the top moves the sequence along
    gone = sum("#EXT-X-DISCONTINUITY" in segment["tags"] for segment in dropped)
    if discontinuity_sequence is not None or gone:
        lines.append(
            f"#EXT-X-DISCONTINUITY-SEQUENCE:{(discontinuity_sequence or 0) + gone}"
        )

    first = kept[0]
    dated = any(tag.startswith("#EXT-X-PROGRAM-DATE-TIME") for tag in first["tags"])
    if first["clock"] is not None and not dated:
        first["tags"].insert(
            0, f"#EXT-X-PROGRAM-DATE-TIME:{_format_edge_time(first['clock'])}"
        )

    key = None
    for segment in kept:
        if segment["key"] != key:
            key = segment["key"]
            lines.append(key)
        lines.extend(segment["tags"])
        uri = segment["uri"]
        lines.append(uri if "://" in uri else f"{prefix}/{uri}")
    # anything after the last segment, such as an end-of-stream tag
    lines.extend(tags)

    return "\n".join(lines)


def _ensure_event_loop() -> asyncio.AbstractEventLoop:
    """
    Returns this thread's event loop, creating one when it has none

    sync-wrapped calls from a thread with no running loop would otherwise
    crash on Windows and in fresh interpreter contexts
    """

    try:
        return asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        return loop


class XtraPlaybackState:
    """
    Rolling tune/peek queue and stitched segment timeline for one XTRA channel

    XTRA channels are not live streams: each tune/peek response hands back
    short VOD clips (songs and interstitials) that get stitched into a
    live-style sliding window playlist
    """

    def __init__(self):
        self.pending: deque = deque()
        self.segments: List[dict] = []
        # end offset (seconds from timeline start) of each segment
        self.ends: List[float] = []
        self.target_duration: int = 10
        self.seen_streams: set = set()
        self.sequence_token: Optional[str] = None
        self.source_context_id: Optional[str] = None
        self.tuned = False
        # monotonic time the stitched timeline starts at
        self.epoch: Optional[float] = None

    @property
    def total_duration(self) -> float:
        return self.ends[-1] if self.ends else 0.0

    def ingest(self, response: dict) -> int:
        """Adds a tune/peek response to the queue, returning new stream count"""

        streams = response.get("streams", [])
        new_streams = 0
        for stream in streams:
            stream_id = stream.get("id")
            if stream_id is None or stream_id in self.seen_streams:
                continue
            self.seen_streams.add(stream_id)
            self.pending.append(stream)
            new_streams += 1

        # the sequence token rotates on every peek and chains the next one
        if response.get("sequenceToken"):
            self.sequence_token = response["sequenceToken"]

        if self.source_context_id is None and streams:
            xtra = streams[0].get("metadata", {}).get("xtra", {})
            self.source_context_id = xtra.get("sourceContextId")

        return new_streams

    def add_segment(self, duration: float, path: str, key_id: str, iv: int):
        start = self.total_duration
        self.ends.append(start + duration)
        self.segments.append(
            {"duration": duration, "path": path, "key_id": key_id, "iv": iv}
        )
        self.target_duration = max(
            self.target_duration, int(duration) + int(bool(duration % 1))
        )


class LinearPlaybackState:
    """Tuned stream urls and playlist bookkeeping for one linear channel"""

    def __init__(self):
        # master playlist urls from the last tune, keyed by stream name,
        # which is either primary or secondary
        self.masters: Dict[str, str] = {}
        # variant playlist url resolved for each stream, same keys
        self.variants: Dict[str, str] = {}
        # epoch time the tuned urls lapse at
        self.valid_until = 0.0
        # monotonic time of the last tune attempt
        self.last_tune: Optional[float] = None
        # last playlist served, kept so an outage can degrade to it
        self.playlist: Optional[str] = None
        # monotonic time live channel data was last refreshed
        self.last_update: Optional[float] = None

    @property
    def can_retune(self) -> bool:
        """Whether the last tune attempt is far enough back to tune again"""
        return (
            self.last_tune is None
            or time.monotonic() - self.last_tune >= LINEAR_RETUNE_COOLDOWN
        )


class SXMError(Exception):
    """Base class for all other SXM Errors"""


class SegmentRetrievalException(SXMError):
    """failed to get HLS segment because its stream urls lapsed"""


class SXMClientAsync:
    """
    Class to interface with SXM api and access HLS
    live streams of audio

    Parameters
    ----------
    username : str
        SXM username
    password : str
        SXM password
    region : str ("US" or "CA")
        Unused: the SXM api no longer takes a region. Kept so existing
        callers do not break
    user_agent : Optional[str]
        User Agent string to use for making requests to SXM. If `None` is
        passed, it will attempt to generate one based on real browser usage
        data. Defaults to `None`.
    update_handler : Optional[Callable[[dict], None]]
        Callback to be called whenever a playlist updates and new
        Live Channel data is retrieved. Defaults to `None`.

    Attributes
    ----------
    is_logged_in : bool
        Returns if the client holds an unexpired authenticated session
        token for the account
    is_session_authenticated : bool
        Same as `is_logged_in`
    channels : Dict[str, XMChannel]
        Retrieves and returns every `XMChannel` available to the logged
        in account as a dict keyed by channel `guid`, insertion-ordered
        by channel number
    favorite_channels : Dict[str, XMChannel]
        The same guid-keyed dict, filtered down to the channels marked
        as favorite
    offset : Optional[datetime.timedelta]
        Latest clock offset measured by the metronome background
        task; None until the first measurement completes

    """

    last_renew: Optional[float]
    password: str
    region: RegionChoice
    update_handler: Optional[Callable[[dict], None]]
    update_interval: int
    username: str
    stream_quality: QualitySize

    _channels: Optional[Dict[str, XMChannel]]
    _favorite_channels: Optional[Dict[str, XMChannel]]
    _use_primary: bool
    _ua: Dict[str, Any]
    _session: Optional[httpx.AsyncClient]
    # event loop `_session` last made a request on
    _session_loop: Optional[asyncio.AbstractEventLoop] = None
    # what opens each HTTP session, so a fake server can stand in for SXM
    _session_factory: Callable[[], httpx.AsyncClient] = httpx.AsyncClient
    # edge-gateway session token and whether it is an authenticated one
    # (the anonymous kind can browse the catalog but not play anything)
    _edge_token: Optional[str] = None
    _edge_token_expiry: float = 0.0
    _edge_authenticated: bool = False
    # monotonic time of the last login
    _edge_login_time: float = 0.0
    # linear playback state, keyed by channel guid
    _linear_states: Dict[str, LinearPlaybackState]
    # XTRA playback state, keyed by channel guid
    _xtra_states: Dict[str, XtraPlaybackState]
    # base url of the variant playlist each clip's segments live under,
    # keyed by clip stream id
    _xtra_bases: Dict[str, str]
    # AES-128 keys for stream segments, keyed by key id
    _playback_keys: Dict[str, bytes]
    # latest clock offset measured by the metronome background task;
    # None until the first measurement completes
    _offset: Optional[datetime.timedelta]
    # background task refreshing `_offset`; disabled for clients the sync
    # client owns (they cannot keep a loop alive between calls)
    _metronome_enabled: bool
    _metronome_task: Optional["asyncio.Task[None]"]

    def __init__(
        self,
        username: str,
        password: str,
        region: RegionChoice = RegionChoice.US,
        quality: QualitySize = QualitySize.LARGE_256k,
        user_agent: Optional[str] = None,
        update_handler: Optional[Callable[[dict], None]] = None,
        *,
        _metronome: bool = True,
    ):
        """
        Parameters
        ----------
        username : str
            Username for the SXM account
        password : str
            Password for the SXM account
        region : RegionChoice
            Unused: the SXM api no longer takes a region
        quality : QualitySize
            Quality of the HLS streams
        user_agent : str
            User agent to send to SXM. If not specified, generates one
        update_handler : Callable[[dict], None]
            Function to call on playlist updates
        _metronome : bool
            Whether to run the metronome background task that tracks
            the server clock offset. Only enable this for directly-owned
            async clients; wrappers that cannot keep an event loop alive
            between calls (such as `SXMClient`) must pass False

        Attributes
        ----------
        offset : Optional[datetime.timedelta]
            Latest clock offset measured by the metronome background
            task; None until the first measurement completes

        """

        _ensure_event_loop()

        self._log = logging.getLogger(__name__)

        if user_agent is None:
            try:
                # fake-useragent >=1.x loads a UA database bundled in the
                # wheel; construction is offline and needs no refresh
                user_agent = UserAgent().chrome
            except Exception:
                user_agent = FALLBACK_UA
        self._ua = user_agent_parser.Parse(user_agent)

        self.reset_session()

        self._edge_token_expiry = 0.0
        self._edge_authenticated = False
        # playback state; deliberately not cleared by reset_session so a
        # mid-stream session reset does not wipe what players are reading
        self._linear_states = {}
        self._xtra_states = {}
        self._xtra_bases = {}
        self._playback_keys = {}

        # metronome clock-offset tracking; the background task only runs
        # for directly-owned async clients
        self._metronome_enabled = _metronome
        self._metronome_task = None
        self._offset = None

        self.username = username
        self.password = password
        self.region = region
        self.stream_quality = quality

        # lineup map of channel guid -> XMChannel, insertion-ordered
        # by channel number, built once after the catalog first loads
        self._channels: Optional[Dict[str, XMChannel]] = None
        self._favorite_channels: Optional[Dict[str, XMChannel]] = None
        # flat lookup of every channel's `normalized_names` key to the
        # channel's guid, built once after the channel list first loads
        self._channel_lookup: Optional[Dict[str, str]] = None
        self._use_primary = True

        # monotonic time live channel data was last refreshed, and the
        # seconds between refreshes while a playlist keeps being fetched
        self.last_renew = None
        self.update_interval = LIVE_UPDATE_INTERVAL

        # hook function to call whenever the playlist updates
        self.update_handler = update_handler

    def __del__(self):
        if getattr(self, "_session", None) is None:
            return
        # the coroutine is created once and reused across the fallback paths;
        # re-calling close() would orphan the first coroutine when a path
        # raises before scheduling it ("coroutine never awaited" warning)
        coro = self.close()
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                # collected inside async code: finish cleanup on the live loop
                loop.create_task(coro)  # noqa: RUF006
            else:
                loop.run_until_complete(coro)
        except Exception:
            # the ambient loop is closed or absent; close on a throwaway loop
            try:
                asyncio.run(coro)
            except Exception:
                # last resort: abandon the session quietly instead of raising
                self._session = None

    # typing.Self needs py3.11+ or a typing_extensions dependency
    async def __aenter__(self) -> "SXMClientAsync":  # noqa: PYI034
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.close_session()

    @property
    def is_logged_in(self) -> bool:
        """Whether the client holds an unexpired authenticated session token"""
        return (
            self._edge_token is not None
            and self._edge_authenticated
            and time.time() < self._edge_token_expiry
        )

    @property
    def is_session_authenticated(self) -> bool:
        """Same as `is_logged_in`: one token is both the login and the session"""
        return self.is_logged_in

    @property
    async def channels(self) -> Dict[str, XMChannel]:
        """Cached channel lineup as a dict keyed by channel `guid`"""
        return await self._load_channels()

    async def _load_channels(self) -> Dict[str, XMChannel]:
        if self._channels is not None:
            return self._channels

        # includes XTRA channels so `get_channel` can resolve them for
        # playback too; channel numbers >= 1000 keep them sorted to the
        # end of the lineup
        channels = await self.get_channels(xtra_channels=True)

        # an empty catalog is not cached so a later call can retry
        if len(channels) == 0:
            return {}

        parsed = [XMChannel.from_dict(channel) for channel in channels]
        parsed.sort(key=lambda x: int(x.channel_number))

        # keyed by guid: guids identify a channel across lineup
        # refreshes in a way ids do not; first channel in lineup order
        # wins a colliding guid
        self._channels = {}
        for channel in parsed:
            self._channels.setdefault(channel.guid, channel)

        return self._channels

    @property
    async def favorite_channels(self) -> Dict[str, XMChannel]:
        """Favorite channels as a dict keyed by channel `guid`"""
        return await self._load_favorite_channels()

    async def _load_favorite_channels(self) -> Dict[str, XMChannel]:
        if self._favorite_channels is None:
            self._favorite_channels = {
                channel.guid: channel
                for channel in (await self.channels).values()
                if channel.is_favorite
            }
        return self._favorite_channels

    @property
    def primary(self) -> bool:
        return self._use_primary

    def set_primary(self, value: bool, reset_playlists: bool = True):
        """
        Switches linear channels between their primary and secondary stream.

        Buffered playlists are dropped unless `reset_playlists` is false,
        which lets a failover cut over without losing them.
        """

        self._use_primary = value
        if reset_playlists:
            for state in self._linear_states.values():
                state.playlist = None

    async def login(self) -> bool:
        """
        Logs into SXM with the stored username/password, replacing any
        session token the client already holds
        """

        self._log.debug(f"Logging in as {self.username}...")
        self._edge_token = None
        await self._get_edge_token()
        return self.is_logged_in

    async def authenticate(self) -> bool:
        """
        Makes sure the client holds an authenticated session with SXM,
        logging in when it does not

        Returns False when SXM turns the login down or cannot be reached.
        Session tokens renew on their own afterwards, so calling this once
        up front is enough.
        """

        return self.is_logged_in or await self.login()

    @retry(
        stop=stop_after_attempt(5),
        wait=wait_exponential(multiplier=0.25, exp_base=2, max=2),
    )
    async def get_playlist(
        self, channel_id: str, use_cache: bool = True
    ) -> Union[str, None]:
        """
        Gets playlist of HLS stream urls for given channel ID

        Transient failures are retried with exponential backoff (waits of
        0.25s to 2s across 5 attempts, under 4s total) before a
        `tenacity.RetryError` is raised, so a dead upstream fails fast
        instead of blocking callers for ~25s.

        Parameters
        ----------
        channel_id : str
            ID of SXM channel to retrieve playlist for
        use_cache : bool
            Reuse the stream urls from the channel's last tune. Pass
            `False` to tune the channel again. Defaults to `True`

        """

        self._log.debug(
            f"Getting playlist for channel {channel_id} (use_cache={use_cache})"
        )

        channel = await self.get_channel(channel_id)
        if channel is None:
            self._log.info(f"No channel for {channel_id}")
            return None

        if channel.is_xtra:
            # XTRA channels stitch VOD clips into a live-style playlist
            # instead of rebroadcasting a live HLS stream
            return await self._get_xtra_playlist(channel)

        return await self._get_linear_playlist(channel, use_cache)

    @retry(wait=wait_fixed(1), stop=stop_after_attempt(5))
    async def get_segment(self, path: str) -> Union[bytes, None]:
        """
        Gets raw HLS segment for given path

        Returns None for a path no playlist listed and for a segment SXM
        does not have. A dropped connection or a refused segment is tried
        again, up to 5 attempts a second apart, before a
        `tenacity.RetryError` wrapping the last failure is raised.

        Parameters
        ----------
        path : str
            Segment path as listed in a playlist from `get_playlist`

        Raises
        ------
        SegmentRetrievalException
            If the segment comes back unauthorized or forbidden because
            its stream urls lapsed; the next `get_playlist` call for the
            channel tunes it again

        """

        self._ensure_metronome_task()

        url: Optional[str] = None
        state: Optional[LinearPlaybackState] = None
        if path.startswith("xtra/"):
            # xtra/<clip id>/<path under the clip's variant playlist>
            parts = path.split("/", 2)
            base = self._xtra_bases.get(parts[1]) if len(parts) == 3 else None
            if base is not None:
                url = f"{base}/{parts[2]}"
        elif path.startswith("live/"):
            # live/<channel guid>/<stream name>/<path under its variant playlist>
            parts = path.split("/", 3)
            state = self._linear_states.get(parts[1]) if len(parts) == 4 else None
            variant = state.variants.get(parts[2]) if state is not None else None
            if variant is not None:
                # segments sit next to the variant playlist
                directory = variant.split("?", 1)[0].rsplit("/", 1)[0]
                url = f"{directory}/{parts[3]}"

        if url is None:
            self._log.warning(f"Unknown segment path: {path}")
            return None

        # stream urls are presigned; no auth headers or params
        res = await self._get_session().get(url)

        if not res.is_error:
            return res.content

        self._log.warning(f"Received status code {res.status_code} on segment")
        if res.status_code in {HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN}:
            if state is not None:
                # makes the channel's next playlist tune it again
                state.valid_until = 0.0
            raise SegmentRetrievalException("Segment refused, stream urls lapsed")

        return None

    async def get_channels(
        self,
        max_attempts: int = 5,
        xtra_channels: bool = False,
        channel_type: Optional[ChannelTypeFilter] = None,
        sort: Optional[ChannelSortFilter] = None,
    ) -> List[dict]:
        """
        Gets raw list of channel dictionaries from SXM, using the unified
        channel catalog that backs the SXM web player. Each channel dict
        can be passed into the constructor of `XMChannel` to turn it into
        an object

        Session-expired responses are re-authenticated and retried instead
        of surfacing as an empty lineup

        See `iter_channels` to consume the lineup without pulling the whole
        list into memory

        Parameters
        ----------
        max_attempts : int
            Times to re-authenticate and retry on session errors before
            giving up. Defaults to 5
        xtra_channels : bool
            Include XTRA (shuffle) channels, appended after the linear
            lineup. Defaults to `False`
        channel_type : Optional[ChannelTypeFilter]
            Catalog filter matching the web player's filter bar: a
            `ChannelType`, one of the genre enums (`MusicChannelType`,
            `TalkChannelType`, `SportsChannelType`), or a raw browse filter
            id string like `"music--rock"`. Defaults to `None` (no filter)
        sort : Optional[ChannelSortFilter]
            Sort order for the lineup; see `ChannelSort`. Defaults to
            channel number ascending, which keeps XTRA channels last

        """

        return [
            channel
            async for channel in self.iter_channels(
                max_attempts, xtra_channels, channel_type, sort
            )
        ]

    async def get_xtra_channels(
        self,
        max_attempts: int = 5,
        channel_type: Optional[ChannelTypeFilter] = None,
        sort: Optional[ChannelSortFilter] = None,
    ) -> List[dict]:
        """
        Gets raw list of XTRA (shuffle) channel dictionaries from SXM.
        Each channel dict can be passed into the constructor of
        `XMChannel` to turn it into an object

        Parameters mirror `get_channels` (minus `xtra_channels`)

        """

        return [
            channel
            async for channel in self.iter_xtra_channels(
                max_attempts, channel_type, sort
            )
        ]

    async def iter_channels(
        self,
        max_attempts: int = 5,
        xtra_channels: bool = False,
        channel_type: Optional[ChannelTypeFilter] = None,
        sort: Optional[ChannelSortFilter] = None,
    ) -> AsyncGenerator[dict, None]:
        """
        Yields raw channel dictionaries from SXM, fetching lazily page
        by page. Each channel dict can be passed into the constructor of
        `XMChannel` to turn it into an object

        Session-expired responses are re-authenticated and retried instead
        of ending the iteration early

        Parameters
        ----------
        max_attempts : int
            Times to re-authenticate and retry on session errors before
            giving up. Defaults to 5
        xtra_channels : bool
            Yield XTRA (shuffle) channels after the linear lineup.
            Defaults to `False`
        channel_type : Optional[ChannelTypeFilter]
            Catalog filter matching the web player's filter bar. Defaults
            to `None` (no filter)
        sort : Optional[ChannelSortFilter]
            Sort order for the lineup; see `ChannelSort`

        Yields
        ------
        dict
            Raw channel data as returned by SXM

        """

        async for channel in self._iter_browse_channels(
            max_attempts, channel_type, sort
        ):
            if channel["isXtra"] and not xtra_channels:
                continue
            yield channel

    async def iter_xtra_channels(
        self,
        max_attempts: int = 5,
        channel_type: Optional[ChannelTypeFilter] = None,
        sort: Optional[ChannelSortFilter] = None,
    ) -> AsyncGenerator[dict, None]:
        """
        Yields raw XTRA (shuffle) channel dictionaries from SXM

        Parameters mirror `iter_channels` (minus `xtra_channels`)

        Yields
        ------
        dict
            Raw channel data as returned by SXM

        """

        async for channel in self._iter_browse_channels(
            max_attempts, channel_type, sort
        ):
            if not channel["isXtra"]:
                continue
            yield channel

    async def get_channel(self, name: str) -> Union[XMChannel, None]:
        """
        Retrieves a specific channel from `self.channels`

        Parameters
        ----------
        name : str
            name, id, guid, or channel number of SXM channel to get.
            Names also match their dashed form (``siriusxm turbo`` ->
            ``siriusxm-turbo``) and their `siriusxm`-stripped form
            (``siriusxm turbo`` -> ``turbo``)

        """

        channels = await self.channels

        # the lookup maps every normalized name to a channel guid, and the
        # guid then resolves through the current lineup, so the cache can
        # never hold a stale channel object; it is built lazily (not in
        # `_load_channels`) so it also works for clients whose channel
        # list was seeded some other way
        if self._channel_lookup is None:
            self._channel_lookup = {}
            for channel in channels.values():
                for key in channel.normalized_names:
                    # first channel in lineup order wins a colliding key
                    self._channel_lookup.setdefault(key, channel.guid)

        guid = self._channel_lookup.get(name.lower())
        if guid is None:
            return None
        return channels.get(guid)

    async def get_now_playing(self, channel: XMChannel) -> Union[Dict[str, Any], None]:
        """
        Gets raw dictionary of live channel data: the show airing on the
        channel and the cuts (songs, links, ads) played over the last few
        hours. Returns None when SXM has none for the channel, which is
        always the case for XTRA channels.

        The dictionary keeps the shape of the SXM api `sxm` was first
        built against:

        `data['messages'][0]['code']`
            is always 100, the old success code

        `data['moduleList']['modules'][0]`
            is the raw data that can be passed into
            `XMLiveChannel.from_dict` to create an object

        Parameters
        ----------
        channel : XMChannel
            SXM channel to look up live channel data for

        """

        if channel.is_xtra:
            return None

        now = time.time()
        response = await self._edge_api(
            "POST",
            "/playback/play/v1/liveUpdate",
            json_body={
                "channelId": channel.guid,
                "startTimestamp": _format_edge_time(now),
                "endTimestamp": _format_edge_time(now + LIVE_UPDATE_LOOKAHEAD),
            },
        )

        live: Optional[dict] = None
        if response is None or response.is_error:
            status = "no response" if response is None else response.status_code
            self._log.warning(
                f"Unable to get live update for channel {channel.pretty_name}"
                f" ({status})"
            )
        else:
            live = _json_object(response)

        return await self._legacy_live_channel(channel, live)

    async def close_session(self):
        if self._session is not None:
            if self._metronome_task is not None:
                self._metronome_task.cancel()
                with contextlib.suppress(CancelledError):
                    await self._metronome_task
                self._metronome_task = None
            # connections can only be closed on the event loop that opened them
            # a session left behind on another loop is let go of instead
            if self._session_loop in (None, asyncio.get_running_loop()):
                await self._session.aclose()
            # a later request lazily recreates the session via _get_session
            # and logs in again
            self._session = None
            self._session_loop = None
            self._edge_token = None

    async def close(self) -> None:
        """Closes the client's HTTP session. Safe to call more than once."""
        await self.close_session()

    def reset_session(self) -> httpx.AsyncClient:
        """Resets session used by client"""

        # a new session logs in again
        self._edge_token = None
        return self._open_session()

    def _open_session(self) -> httpx.AsyncClient:
        """Opens a new HTTP session, leaving any SXM login in place"""

        self._session = self._session_factory()
        self._session.headers.update({"User-Agent": self._ua["string"]})
        # claimed by the first event loop to make a request on it
        self._session_loop = None
        return self._session

    def _get_session(self) -> httpx.AsyncClient:
        """
        Returns the HTTP session, opening a new one if it was closed or
        last used on another event loop

        the session is Optional once closed; every request goes through
        here so a closed client degrades instead of raising on None. Its
        connections only work on the event loop that opened them, so a
        client that moves to another loop (the sync client runs every
        call on a loop of its own) gets a new session there and keeps
        its SXM login
        """

        loop = asyncio.get_running_loop()
        session = self._session
        if session is None or self._session_loop not in (None, loop):
            session = self._open_session()
        self._session_loop = loop
        return session

    async def _tune_source(self, channel: XMChannel) -> Optional[dict]:
        """Tunes a channel and returns the raw `tuneSource` response"""

        if channel.is_xtra:
            # the WEB variant points at a phantom manifest for XTRA; FULL
            # with track resume support is what the web player sends
            source = {
                "type": "channel-xtra",
                "manifestVariant": "FULL",
                "trackResumeSupported": True,
            }
        else:
            source = {
                "type": "channel-linear",
                "manifestVariant": "WEB",
                "trackResumeSupported": False,
            }

        response = await self._edge_api(
            "POST",
            "/playback/play/v1/tuneSource",
            json_body={
                "id": channel.guid,
                **source,
                "hlsVersion": "V3",
                "mtcVersion": "V2",
            },
        )
        if response is None or response.is_error:
            status = "no response" if response is None else response.status_code
            body = "" if response is None else f", body: {response.text[:500]}"
            self._log.warning(
                f"Unable to tune channel {channel.pretty_name} ({status}{body})"
            )
            return None

        data = _json_object(response)
        if not data:
            self._log.error(f"Error decoding tune response for {channel.pretty_name}")
            return None
        return data

    async def _get_linear_playlist(
        self, channel: XMChannel, use_cache: bool
    ) -> Union[str, None]:
        """Builds the live-edge playlist for a linear channel"""

        state = self._linear_states.get(channel.guid)
        if state is None:
            state = LinearPlaybackState()
            self._linear_states[channel.guid] = state

        # set when this call tunes the channel; live metadata rides along
        live: Optional[dict] = None
        lapsing = time.time() >= state.valid_until - LINEAR_RETUNE_MARGIN
        if not use_cache or not state.masters or (lapsing and state.can_retune):
            live = await self._linear_tune(state, channel)

        playlist = await self._fetch_linear_playlist(state, channel)
        if playlist is None and live is None and state.masters and state.can_retune:
            # SXM can pull stream urls ahead of their expiry
            live = await self._linear_tune(state, channel)
            if live is not None:
                playlist = await self._fetch_linear_playlist(state, channel)

        if playlist is None:
            if state.playlist is not None:
                self._log.info(
                    f"Failed to refresh playlist for channel {channel.pretty_name},"
                    " serving cached playlist"
                )
            return state.playlist

        state.playlist = playlist
        await self._update_live(state, channel, live)
        return playlist

    async def _linear_tune(
        self, state: LinearPlaybackState, channel: XMChannel
    ) -> Optional[dict]:
        """
        Tunes a linear channel and stores its stream urls

        returns the live metadata that rides along with the tune, or None
        when the tune failed
        """

        state.last_tune = time.monotonic()
        data = await self._tune_source(channel)
        if data is None:
            return None

        try:
            stream = data["streams"][0]
            entries = stream["urls"]
        except (KeyError, IndexError, TypeError):
            stream = {}
            entries = []

        masters: Dict[str, str] = {}
        expiries: List[float] = []
        for entry in entries or []:
            if not entry.get("url"):
                continue
            name = "primary" if entry.get("isPrimary") else "secondary"
            masters.setdefault(name, entry["url"])
            expiries.append(_parse_edge_expiry(entry.get("validUntil")))

        if not masters:
            self._log.warning(
                f"Tune response for channel {channel.pretty_name} has no stream urls"
            )
            return None

        state.masters = masters
        state.variants = {}
        state.valid_until = min(expiries)

        return (stream.get("metadata") or {}).get("live") or {}

    async def _fetch_linear_playlist(
        self, state: LinearPlaybackState, channel: XMChannel
    ) -> Optional[str]:
        """Fetches the selected stream's playlist, failing over to the other"""

        selected = "primary" if self._use_primary else "secondary"
        other = "secondary" if self._use_primary else "primary"

        playlist = await self._fetch_linear_stream(state, channel, selected)
        if playlist is None and other in state.masters:
            # bad CDN edge or a poisoned variant: try the other stream
            self._log.warning(
                f"Playlist fetch failed on {selected} stream for channel"
                f" {channel.pretty_name}, trying the {other} stream"
            )
            playlist = await self._fetch_linear_stream(state, channel, other)
            if playlist is not None:
                # the working stream takes over; buffered playlists stay so
                # a later outage can still degrade to them
                self.set_primary(not self._use_primary, reset_playlists=False)

        return playlist

    async def _fetch_linear_stream(
        self, state: LinearPlaybackState, channel: XMChannel, name: str
    ) -> Optional[str]:
        """Fetches one stream's live playlist and rewrites it for the proxy"""

        url = state.variants.get(name)
        if url is None:
            master = state.masters.get(name)
            if master is None:
                return None

            url = await self._get_playlist_variant_url(master)
            if url is None:
                return None
            state.variants[name] = url

        self._ensure_metronome_task()

        try:
            # stream urls are presigned; no auth headers or params
            res = await self._get_session().get(url)
        except httpx.RequestError as e:
            self._log.error(
                f"Error getting playlist for channel {channel.pretty_name}"
                f" from {_redact_url(url)}: {e}"
            )
            return None

        if res.is_error:
            self._log.warning(
                f"Received status code {res.status_code} on playlist for channel"
                f" {channel.pretty_name} from {_redact_url(url)}"
            )
            return None

        try:
            playlist = _trim_live_playlist(res.text, f"live/{channel.guid}/{name}")
        except ValueError:
            playlist = None
        if playlist is None:
            self._log.warning(
                f"Unusable playlist for channel {channel.pretty_name}"
                f" from {_redact_url(url)}"
            )

        return playlist

    async def _get_playlist_variant_url(self, url: str) -> Union[str, None]:
        """Picks the variant playlist for the stream quality out of a master"""

        self._ensure_metronome_task()

        try:
            res = await self._get_session().get(url)
        except httpx.RequestError as e:
            self._log.error(
                f"Error retrieving playlist variant url from {_redact_url(url)}: {e}"
            )
            return None

        if res.is_error:
            self._log.warning(
                f"Received status code {res.status_code} on playlist variant retrieval"
                f" from {_redact_url(url)}"
            )
            self._log.warning(f"Variant response body: {res.text[:500]}")
            return None

        quality = re.compile(
            rf"(?<![0-9A-Za-z]){LINEAR_QUALITY_VARIANTS[self.stream_quality]}"
            r"(?![0-9A-Za-z])"
        )
        variant: Optional[str] = None
        for raw_line in res.text.split("\n"):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue

            if line.split("?", 1)[0].endswith(".m3u8"):
                if quality.search(line):
                    variant = line
                    break
                if variant is None:
                    # a master without the wanted quality still plays
                    variant = line

        if variant is None:
            self._log.warning(
                f"No variant playlist (.m3u8) found in response from {_redact_url(url)}"
            )
            self._log.warning(f"Variant response body: {res.text[:500]}")
            return None

        if variant.startswith("http"):
            return variant
        # resolve against the master playlist's directory; building
        # the base through urljoin drops any query string on `url`
        return urllib.parse.urljoin(urllib.parse.urljoin(url, "./"), variant)

    async def _update_live(
        self,
        state: LinearPlaybackState,
        channel: XMChannel,
        live: Optional[dict],
    ) -> None:
        """
        Hands live channel data to `update_handler` after a tune (which
        brings its own in `live`) and then on every playlist fetch that
        comes more than `update_interval` seconds after the last refresh
        """

        now = time.monotonic()
        if (
            live is None
            and state.last_update is not None
            and now - state.last_update <= self.update_interval
        ):
            return

        state.last_update = now
        self.last_renew = now
        if self.update_handler is None:
            return

        if live is None:
            data = await self.get_now_playing(channel)
        else:
            data = await self._legacy_live_channel(channel, live)

        if data is not None:
            self.update_handler(data["moduleList"]["modules"][0])

    async def _legacy_live_channel(
        self, channel: XMChannel, live: Optional[dict]
    ) -> Union[Dict[str, Any], None]:
        """
        Maps live metadata into the legacy live channel response shape

        the output matches what the old Everest `now-playing-live` module
        sent so `XMLiveChannel.from_dict` keeps working
        """

        live = live or {}
        episodes = [
            marker
            for marker in map(_edge_episode_to_marker, live.get("episodes") or [])
            if marker is not None
        ]
        cuts = [
            marker
            for marker in map(_edge_item_to_cut_marker, live.get("items") or [])
            if marker is not None
        ]
        if not cuts:
            # play-by-play and some talk channels have an empty timeline
            cuts = await self._get_lookaround_cuts(channel)

        if not cuts and not episodes:
            return None

        now = _format_edge_time(time.time())
        module = {
            "updateFrequency": self.update_interval,
            # same millisecond ISO time, with the legacy UTC offset suffix
            "wallClockRenderTime": now.replace("Z", "+0000"),
            "moduleResponse": {
                "liveChannelData": {
                    "channelId": channel.id,
                    "hlsAudioInfos": [],
                    "customAudioInfos": [],
                    "markerLists": [
                        {
                            "layer": "episode",
                            "markers": sorted(episodes, key=lambda m: m["time"]),
                        },
                        {
                            "layer": "cut",
                            "markers": sorted(cuts, key=lambda m: m["time"]),
                        },
                    ],
                }
            },
        }

        return {
            "messages": [{"message": "Successful", "code": 100}],
            "status": 1,
            "moduleList": {"modules": [module]},
        }

    async def _get_lookaround_cuts(self, channel: XMChannel) -> List[dict]:
        """Gets a channel's cuts from the lookAround feed as legacy cut markers"""

        self._ensure_metronome_task()

        try:
            # the feed is public; no auth headers
            response = await self._get_session().get(
                LOOKAROUND_URL, params={"delta": ""}
            )
        except httpx.RequestError as e:
            self._log.error(f"Error getting lookAround feed: {e}")
            return []

        if response.is_error:
            self._log.warning(
                f"Received status code {response.status_code} on lookAround feed"
            )
            return []

        try:
            cuts = response.json()["channels"][channel.guid]["cuts"]
        except (KeyError, TypeError, ValueError):
            return []

        return [
            marker
            for marker in (
                _lookaround_cut_to_marker(channel, cut) for cut in cuts or []
            )
            if marker is not None
        ]

    async def _edge_api(
        self,
        method: str,
        path: str,
        json_body: Optional[dict] = None,
        max_attempts: int = 3,
    ) -> Optional[httpx.Response]:
        """Makes an authenticated request to the edge-gateway api"""

        self._ensure_metronome_task()

        for _ in range(max_attempts):
            token = await self._get_edge_token()
            if token is None:
                return None

            try:
                response = await self._get_session().request(
                    method,
                    EDGE_GATEWAY_BASE + path,
                    json=json_body,
                    headers={"Authorization": f"Bearer {token}"},
                )
            except httpx.RequestError as e:
                self._log.error(f"Error making edge-gateway request to {path}: {e}")
                return None

            # a 401 means the token expired or was revoked mid-flight, and
            # a 403 on the anonymous fallback session means playback wants
            # the authenticated one, so another login is worth a try now
            # and then (any other 403 is SXM turning the account down)
            if response.status_code == HTTPStatus.UNAUTHORIZED or (
                response.status_code == HTTPStatus.FORBIDDEN
                and not self._edge_authenticated
                and time.monotonic() - self._edge_login_time >= EDGE_LOGIN_COOLDOWN
            ):
                self._edge_token = None
                continue

            return response

        self._log.warning(f"Gave up on edge-gateway request to {path}")
        return None

    async def _get_edge_token(self, max_attempts: int = 3) -> Optional[str]:
        """Returns a cached edge-gateway token, refreshing it if needed"""

        if self._edge_token is not None and time.time() < self._edge_token_expiry - 120:
            return self._edge_token

        for _ in range(max_attempts):
            token, expiry, authenticated = await self._authenticate_edge()
            if token is not None:
                self._edge_token = token
                self._edge_token_expiry = expiry
                self._edge_authenticated = authenticated
                self._edge_login_time = time.monotonic()
                return token

        self._log.error("Unable to get an edge-gateway session token")
        return None

    async def _authenticate_edge(self) -> Tuple[Optional[str], float, bool]:
        """
        Runs the edge-gateway device/identity/session auth chain and
        returns `(token, expiry_epoch, authenticated)`"""

        # 1. register a device and collect its grant
        session = self._get_session()
        try:
            response = await session.post(
                f"{EDGE_GATEWAY_BASE}/device/v2/devices",
                json={
                    "devicePlatform": "web-desktop",
                    "deviceAttributes": {"browser": {}},
                    "grantVersion": "v2",
                    "tenant": "sxm",
                },
            )
        except httpx.RequestError as e:
            self._log.error(f"Error registering edge-gateway device: {e}")
            return None, 0.0, False
        if response.is_error:
            self._log.warning("Edge-gateway device registration failed")
            return None, 0.0, False

        device_grant = _json_object(response).get("grant")
        if device_grant is None:
            self._log.warning("Edge-gateway device registration returned no grant")
            return None, 0.0, False

        # 2. open an anonymous session with the device grant
        try:
            response = await session.post(
                f"{EDGE_GATEWAY_BASE}/session/v1/sessions/anonymous",
                json={},
                headers={"Authorization": f"Bearer {device_grant}"},
            )
        except httpx.RequestError as e:
            self._log.error(f"Error opening anonymous edge session: {e}")
            return None, 0.0, False
        if response.is_error:
            self._log.warning("Edge-gateway anonymous session failed")
            return None, 0.0, False

        anon_data = _json_object(response)
        token: Optional[str] = anon_data.get("accessToken")
        if token is None:
            self._log.warning("Edge-gateway anonymous session returned no token")
            return None, 0.0, False
        expiry = _parse_edge_expiry(anon_data.get("accessTokenExpiresAt"))

        # 3. upgrade to an authenticated session so playback works; fall
        #    back to the anonymous token so the catalog is still usable
        try:
            response = await session.post(
                f"{EDGE_GATEWAY_BASE}/identity/v1/identities/authenticate/password",
                json={"handle": self.username, "password": self.password},
                headers={"Authorization": f"Bearer {token}"},
            )
        except httpx.RequestError as e:
            self._log.error(f"Error authenticating edge identity: {e}")
            return token, expiry, False
        if response.is_error:
            self._log.warning(
                "Edge-gateway identity auth failed; using anonymous session"
            )
            return token, expiry, False

        identity_grant = _json_object(response).get("grant")
        if identity_grant is None:
            self._log.warning(
                "Edge-gateway identity auth returned no grant; using anonymous session"
            )
            return token, expiry, False

        try:
            response = await session.post(
                f"{EDGE_GATEWAY_BASE}/session/v1/sessions/authenticated",
                json={},
                headers={"Authorization": f"Bearer {identity_grant}"},
            )
        except httpx.RequestError as e:
            self._log.error(f"Error opening authenticated edge session: {e}")
            return token, expiry, False
        if response.is_error:
            self._log.warning(
                "Edge-gateway authenticated session failed; using anonymous session"
            )
            return token, expiry, False

        auth_data = _json_object(response)
        auth_token = auth_data.get("accessToken")
        if auth_token is None:
            self._log.warning(
                "Authenticated edge session missing a token; using anonymous session"
            )
            return token, expiry, False

        return (
            auth_token,
            _parse_edge_expiry(auth_data.get("accessTokenExpiresAt")),
            True,
        )

    async def get_offset(self) -> Optional[datetime.timedelta]:
        """
        Measures the drift between the edge-gateway metronome clock and
        the server's HTTP `Date` response header.

        Returns the signed difference (metronome - Date header); positive
        means the metronome is ahead. The `Date` header only has second
        resolution, so the result is quantized to ~1s. Returns None if
        the measurement could not be made.
        """

        response = await self._edge_api("GET", METRONOME_PATH)
        if response is None or "Date" not in response.headers:
            return None

        try:
            metronome_time = datetime.datetime.fromtimestamp(
                response.json()["time"] / 1000.0, tz=datetime.timezone.utc
            )
            header_time = parsedate_to_datetime(response.headers["Date"])
            return metronome_time - header_time
        except (KeyError, TypeError, ValueError):
            self._log.warning("Could not parse the metronome response")
            return None

    @property
    def offset(self) -> Optional[datetime.timedelta]:
        """Latest clock offset measured by the metronome background task"""
        return self._offset

    def _ensure_metronome_task(self) -> None:
        """Starts the metronome refresh task if it is not already running"""

        # never restart after close_session; the gone session is the signal
        if not self._metronome_enabled or self._session is None:
            return

        if self._metronome_task is None or self._metronome_task.done():
            self._metronome_task = asyncio.ensure_future(self._metronome_loop())

    async def _metronome_loop(self) -> None:
        """Periodically refreshes `_offset` at the web player's cadence"""

        while self._session is not None:
            try:
                offset = await self.get_offset()
                if offset is not None:
                    self._offset = offset
            except Exception:
                # transient network/API failures must not kill the loop;
                # cancellation (a BaseException) still propagates
                self._log.warning("Metronome offset refresh failed", exc_info=True)

            await asyncio.sleep(METRONOME_INTERVAL)

    async def _fetch_browse_page(
        self,
        offset: int,
        limit: int,
        channel_type: Optional[ChannelTypeFilter],
        sort: Optional[ChannelSortFilter],
    ) -> Tuple[List[dict], int]:
        """
        Fetches one page of the unified channel catalog and returns
        `(items, total_lineup_size)`"""

        # pagination and sort only take effect inside the per-set input;
        # the top-level offset is silently ignored by SXM
        set_input: dict = {
            "pagination": {"offset": {"setItemsOffset": offset, "setItemsLimit": limit}}
        }
        sort_id = _enum_value(sort)
        if sort_id is not None:
            set_input["sort"] = {"sortId": sort_id}

        view_input: dict = {
            "pagination": {"offset": {"setItemsLimit": limit}},
            "deviceCapabilities": {"supportsDownloads": False},
            "sets": {BROWSE_ALL_CHANNELS_SET_ID: set_input},
            "constraints": {
                "supportedEntityTypes": BROWSE_SUPPORTED_ENTITY_TYPES,
                "locale": "en-US",
            },
        }
        filter_id = _enum_value(channel_type)
        if filter_id is not None:
            view_input["filter"] = {"one": {"filterId": filter_id}}

        q = _encode_browse_query(view_input)
        path = (
            f"/browse/v1/pages/curated-grouping/{BROWSE_ALL_CHANNELS_PAGE_ID}"
            f"/containers/{BROWSE_ALL_CHANNELS_CONTAINER_ID}?q={q}"
        )

        response = await self._edge_api("GET", path)
        if response is None or response.is_error:
            self._log.warning("Unable to get channel catalog page")
            return [], 0

        try:
            sets = response.json()["container"]["sets"]
            set_data = next(
                (s for s in sets if s.get("id") == BROWSE_ALL_CHANNELS_SET_ID),
                sets[0],
            )
            items = set_data["items"]
            total = set_data["pagination"]["offset"]["size"]
        except (KeyError, IndexError, ValueError):
            self._log.error("Error parsing channel catalog response")
            self._log.error(traceback.format_exc())
            return [], 0

        return items, total

    async def _iter_browse_channels(
        self,
        max_attempts: int,
        channel_type: Optional[ChannelTypeFilter],
        sort: Optional[ChannelSortFilter],
    ) -> AsyncGenerator[dict, None]:
        """
        Common core behind `iter_channels` and `iter_xtra_channels`:
        walks the unified catalog page by page and maps each browse item
        into the legacy channel dict shape"""

        attempts_left = max_attempts
        offset = 0
        while True:
            items, total = await self._fetch_browse_page(
                offset, BROWSE_PAGE_SIZE, channel_type, sort
            )

            if not items:
                if attempts_left > 0:
                    attempts_left -= 1
                    continue
                self._log.warning("Giving up on the channel catalog")
                return

            for item in items:
                yield _browse_item_to_channel_dict(item)

            offset += len(items)
            if total and offset >= total:
                return

    async def _xtra_tune(self, state: XtraPlaybackState, channel: XMChannel) -> int:
        """
        Tunes an XTRA channel, seeding the playback queue; returns the
        number of new clips queued"""

        data = await self._tune_source(channel)
        if data is None:
            return 0

        state.tuned = True
        new_streams = state.ingest(data)

        if self.update_handler is not None:
            # NOTE: raw tune/peek responses, a different shape from the
            # live-channel payloads the linear path delivers
            self.update_handler(data)

        return new_streams

    async def _xtra_peek(self, state: XtraPlaybackState, channel: XMChannel) -> int:
        """
        Requests the next clip in the queue; each peek rotates the
        sequence token that chains the next one. Returns new clip count"""

        if state.sequence_token is None:
            return 0

        response = await self._edge_api(
            "POST",
            "/playback/play/v1/peek",
            json_body={
                "id": channel.guid,
                "type": "channel-xtra",
                "sequenceToken": state.sequence_token,
                "sourceContextId": state.source_context_id,
            },
        )
        if response is None or response.is_error:
            status = "no response" if response is None else response.status_code
            body = "" if response is None else f", body: {response.text[:500]}"
            self._log.warning(
                f"Unable to peek XTRA channel {channel.pretty_name} ({status}{body})"
            )
            return 0

        data = response.json()
        new_streams = state.ingest(data)

        if self.update_handler is not None:
            self.update_handler(data)

        return new_streams

    async def _xtra_append_stream(self, state: XtraPlaybackState, stream: dict) -> bool:
        """
        Fetches one clip's manifests and appends its segments to the
        stitched timeline"""

        self._ensure_metronome_task()

        stream_id = stream.get("id")
        urls = stream.get("urls") or []
        primary = next((u["url"] for u in urls if u.get("isPrimary")), None)
        if primary is None and urls:
            primary = urls[0].get("url")
        if stream_id is None or primary is None:
            self._log.warning("XTRA clip is missing an id or stream urls")
            return False

        # clip manifests are pre-signed; no auth headers or params
        res = await self._get_session().get(primary)
        if res.is_error:
            self._log.warning(
                f"Received status code {res.status_code} on XTRA clip master"
                f" for clip {stream_id}"
            )
            self._log.warning(f"Clip master response body: {res.text[:500]}")
            return False

        # pick the variant matching the configured quality; clips ship
        # 256k/96k/64k/32k and there is no 128k rendition
        variant_token = XTRA_QUALITY_VARIANTS[self.stream_quality]
        master_lines = res.text.split("\n")
        variant_uri = None
        fallback_uri = None
        for i, line in enumerate(master_lines):
            if line.startswith("#EXT-X-STREAM-INF") and i + 1 < len(master_lines):
                uri = master_lines[i + 1].strip()
                if fallback_uri is None:
                    fallback_uri = uri
                if f"_{variant_token}_" in uri:
                    variant_uri = uri
                    break
        variant_uri = variant_uri or fallback_uri
        if variant_uri is None:
            self._log.warning(
                f"No variants in XTRA clip master playlist for clip {stream_id}"
            )
            self._log.warning(f"Clip master response body: {res.text[:500]}")
            return False

        # record where the clip's segments live for `get_segment`
        base = primary.rsplit("/", 1)[0]
        self._xtra_bases[stream_id] = f"{base}/{variant_uri}".rsplit("/", 1)[0]

        res = await self._get_session().get(f"{base}/{variant_uri}")
        if res.is_error:
            self._log.warning(
                f"Received status code {res.status_code} on XTRA clip playlist"
                f" for clip {stream_id}"
            )
            self._log.warning(f"Clip playlist response body: {res.text[:500]}")
            return False

        # every segment of a clip is encrypted with the same key; the
        # original playlists omit the IV attribute, which per the HLS spec
        # means the segment's media sequence number (its index in the
        # variant playlist) is the IV
        key_match = XTRA_KEY_RE.search(res.text)
        key_id = key_match.group(1) if key_match else stream_id

        lines = res.text.split("\n")
        added = False
        clip_index = 0
        for i, line in enumerate(lines):
            if not line.startswith("#EXTINF:") or i + 1 >= len(lines):
                continue
            name = lines[i + 1].strip()
            if not name or name.startswith("#") or not name.endswith(".aac"):
                continue

            try:
                duration = float(line.split(":", 1)[1].split(",")[0])
            except ValueError:
                continue

            state.add_segment(duration, f"xtra/{stream_id}/{name}", key_id, clip_index)
            clip_index += 1
            added = True

        return added

    async def _xtra_ensure_buffer(
        self, state: XtraPlaybackState, channel: XMChannel
    ) -> bool:
        """
        Extends the stitched timeline out to the buffering horizon,
        pulling queued clips forward and peeking more when the queue empties"""

        if state.epoch is None:
            needed = XTRA_BUFFER_SECONDS
        else:
            needed = (time.monotonic() - state.epoch) + XTRA_BUFFER_SECONDS

        appended = 0
        while state.total_duration < needed:
            if not state.pending:
                got = 0
                if state.sequence_token is not None:
                    got = await self._xtra_peek(state, channel)
                if got == 0:
                    # stale sequence token or dead session; retuning restarts
                    # the queue (repeat tunes replay the same clips, which
                    # the state dedupes)
                    got = await self._xtra_tune(state, channel)
                if got == 0:
                    self._log.warning(
                        f"Unable to buffer more clips for {channel.pretty_name}"
                    )
                    break

            stream = state.pending.popleft()
            if await self._xtra_append_stream(state, stream):
                appended += 1

            if appended >= XTRA_MAX_STREAMS_PER_PLAYLIST:
                break

        return bool(state.segments)

    async def _get_xtra_playlist(self, channel: XMChannel) -> Union[str, None]:
        """Builds a live-style sliding-window playlist for an XTRA channel"""

        state = self._xtra_states.get(channel.guid)
        if state is None:
            state = XtraPlaybackState()
            self._xtra_states[channel.guid] = state

        if not state.tuned and await self._xtra_tune(state, channel) == 0:
            self._log.warning(
                f"XTRA playlist unavailable for {channel.pretty_name} (tune failed)"
            )
            return None

        if not await self._xtra_ensure_buffer(state, channel):
            self._log.warning(
                f"XTRA playlist unavailable for {channel.pretty_name}"
                f" (buffering failed)"
            )
            return None

        if state.epoch is None:
            # the stitched timeline starts now; the playlist clock only
            # moves while somebody keeps calling get_playlist
            state.epoch = time.monotonic()

        if state.total_duration <= 0:
            return None

        pos = time.monotonic() - state.epoch
        if pos < 0:
            pos = 0.0
        elif pos >= state.total_duration:
            pos = state.total_duration - 0.001

        # sliding window around the play position: a few segments of
        # backfill behind, XTRA_LOOKAHEAD_SECONDS ahead
        playing = bisect.bisect_right(state.ends, pos)
        first = max(0, playing - XTRA_BACKFILL_SEGMENTS)
        last = bisect.bisect_right(state.ends, pos + XTRA_LOOKAHEAD_SECONDS) - 1
        last = min(last, len(state.segments) - 1)
        last = max(last, min(playing, len(state.segments) - 1))

        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:3",
            f"#EXT-X-TARGETDURATION:{state.target_duration}",
            f"#EXT-X-MEDIA-SEQUENCE:{first}",
        ]
        for idx in range(first, last + 1):
            seg = state.segments[idx]
            # restitched key lines: the clip playlists have one implicit-IV
            # key line, but the segments here come from different clips, so
            # each segment carries its own explicit key line and IV
            lines.append(
                f'#EXT-X-KEY:METHOD=AES-128,URI="/key/{seg["key_id"]}",'
                f"IV=0x{seg['iv']:032x}"
            )
            lines.append(f"#EXTINF:{seg['duration']:.3f},")
            lines.append(seg["path"])

        return "\n".join(lines)

    async def get_playback_key(self, key_id: str) -> Union[bytes, None]:
        """
        Gets the AES-128 key a stream's segments are encrypted with

        Parameters
        ----------
        key_id : str
            Key id from the playlist's `#EXT-X-KEY` URI

        """

        if key_id in self._playback_keys:
            return self._playback_keys[key_id]

        response = await self._edge_api("GET", f"/playback/key/v1/{key_id}")
        if response is None or response.is_error:
            self._log.warning(f"Unable to get playback key {key_id}")
            return None

        try:
            key = base64.b64decode(response.json()["key"])
        except (KeyError, TypeError, ValueError):
            self._log.error(f"Malformed playback key response for {key_id}")
            return None

        if len(key) != 16:
            self._log.error(f"Playback key {key_id} is not 16 bytes")
            return None

        self._playback_keys[key_id] = key
        return key


class SXMClient:
    """
    Sync wrapper class around SXMClientAsync

    Parameters
    ----------
    username : str
        SXM username
    password : str
        SXM password
    region : str ("US" or "CA")
        Unused: the SXM api no longer takes a region. Kept so existing
        callers do not break
    user_agent : Optional[str]
        User Agent string to use for making requests to SXM. If `None` is
        passed, it will attempt to generate one based on real browser usage
        data. Defaults to `None`.
    update_handler : Optional[Callable[[dict], None]]
        Callback to be called whenever a playlist updates and new
        Live Channel data is retrieved. Defaults to `None`.

    Attributes
    ----------
    async_client : SXMClientAsync
    is_logged_in : bool
        Returns if the client holds an unexpired authenticated session
        token for the account
    is_session_authenticated : bool
        Same as `is_logged_in`
    channels : Dict[str, XMChannel]
        Retrieves and returns every `XMChannel` available to the logged
        in account as a dict keyed by channel `guid`, insertion-ordered
        by channel number
    favorite_channels : Dict[str, XMChannel]
        The same guid-keyed dict, filtered down to the channels marked
        as favorite
    offset : Optional[datetime.timedelta]
        Clock offset from the underlying async client's metronome, if it
        ever ran one. The sync client never runs a metronome task; call
        `get_offset()` to measure the offset on demand

    """

    def __init__(
        self,
        username: str,
        password: str,
        region: RegionChoice = RegionChoice.US,
        quality: QualitySize = QualitySize.LARGE_256k,
        user_agent: Optional[str] = None,
        update_handler: Optional[Callable[[dict], None]] = None,
    ):

        _ensure_event_loop()

        self.async_client = SXMClientAsync(
            username=username,
            password=password,
            region=region,
            quality=quality,
            user_agent=user_agent,
            update_handler=update_handler,
            _metronome=False,
        )

    # typing.Self needs py3.11+ or a typing_extensions dependency
    def __enter__(self) -> "SXMClient":  # noqa: PYI034
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close_session()

    @property
    def last_renew(self) -> Optional[float]:
        return self.async_client.last_renew

    @property
    def password(self) -> str:
        return self.async_client.password

    @property
    def region(self) -> RegionChoice:
        return self.async_client.region

    @property
    def update_handler(self) -> Optional[Callable[[dict], None]]:
        return self.async_client.update_handler

    @property
    def update_interval(self) -> int:
        return self.async_client.update_interval

    @property
    def username(self) -> str:
        return self.async_client.username

    @property
    def stream_quality(self) -> QualitySize:
        return self.async_client.stream_quality

    @property
    def is_logged_in(self) -> bool:
        return self.async_client.is_logged_in

    @property
    def is_session_authenticated(self) -> bool:
        return self.async_client.is_session_authenticated

    @property
    def offset(self) -> Optional[datetime.timedelta]:
        """Clock offset from the async client's metronome, if it ran one"""
        return self.async_client.offset

    @property
    def channels(self) -> Dict[str, XMChannel]:
        """Cached channel lineup as a dict keyed by channel `guid`"""
        return make_sync(self.async_client._load_channels)()

    @property
    def favorite_channels(self) -> Dict[str, XMChannel]:
        """Favorite channels as a dict keyed by channel `guid`"""
        return make_sync(self.async_client._load_favorite_channels)()

    @property
    def primary(self) -> bool:
        return self.async_client._use_primary

    def set_primary(self, value: bool, reset_playlists: bool = True):
        self.async_client.set_primary(value, reset_playlists=reset_playlists)

    def login(self) -> bool:
        return make_sync(self.async_client.login)()

    def authenticate(self) -> bool:
        return make_sync(self.async_client.authenticate)()

    def get_playlist(self, channel_id: str, use_cache: bool = True) -> Union[str, None]:
        return make_sync(self.async_client.get_playlist)(
            channel_id=channel_id, use_cache=use_cache
        )

    def get_segment(self, path: str) -> Union[bytes, None]:
        return make_sync(self.async_client.get_segment)(path=path)

    def get_offset(self) -> Optional[datetime.timedelta]:
        """Sync counterpart of `SXMClientAsync.get_offset`; see there"""
        return make_sync(self.async_client.get_offset)()

    def get_channels(
        self,
        max_attempts: int = 5,
        xtra_channels: bool = False,
        channel_type: Optional[ChannelTypeFilter] = None,
        sort: Optional[ChannelSortFilter] = None,
    ) -> List[dict]:
        """Sync counterpart of `SXMClientAsync.get_channels`; see there"""

        return make_sync(self.async_client.get_channels)(
            max_attempts=max_attempts,
            xtra_channels=xtra_channels,
            channel_type=channel_type,
            sort=sort,
        )

    def get_xtra_channels(
        self,
        max_attempts: int = 5,
        channel_type: Optional[ChannelTypeFilter] = None,
        sort: Optional[ChannelSortFilter] = None,
    ) -> List[dict]:
        """Sync counterpart of `SXMClientAsync.get_xtra_channels`; see there"""

        return make_sync(self.async_client.get_xtra_channels)(
            max_attempts=max_attempts, channel_type=channel_type, sort=sort
        )

    def iter_channels(
        self,
        max_attempts: int = 5,
        xtra_channels: bool = False,
        channel_type: Optional[ChannelTypeFilter] = None,
        sort: Optional[ChannelSortFilter] = None,
    ) -> Iterator[dict]:
        """
        Yields raw channel dictionaries from SXM, fetching lazily page
        by page. Sync counterpart of `SXMClientAsync.iter_channels`; see
        there for details

        """

        generator = self.async_client.iter_channels(
            max_attempts, xtra_channels, channel_type, sort
        )
        loop = asyncio.new_event_loop()
        try:
            while True:
                yield loop.run_until_complete(generator.asend(None))
        except StopAsyncIteration:
            return
        finally:
            loop.run_until_complete(generator.aclose())
            loop.close()

    def iter_xtra_channels(
        self,
        max_attempts: int = 5,
        channel_type: Optional[ChannelTypeFilter] = None,
        sort: Optional[ChannelSortFilter] = None,
    ) -> Iterator[dict]:
        """
        Yields raw XTRA (shuffle) channel dictionaries from SXM. Sync
        counterpart of `SXMClientAsync.iter_xtra_channels`; see there

        """

        generator = self.async_client.iter_xtra_channels(
            max_attempts, channel_type, sort
        )
        loop = asyncio.new_event_loop()
        try:
            while True:
                yield loop.run_until_complete(generator.asend(None))
        except StopAsyncIteration:
            return
        finally:
            loop.run_until_complete(generator.aclose())
            loop.close()

    def get_playback_key(self, key_id: str) -> Union[bytes, None]:
        """Sync counterpart of `SXMClientAsync.get_playback_key`; see there"""

        return make_sync(self.async_client.get_playback_key)(key_id=key_id)

    def get_channel(self, name: str) -> Union[XMChannel, None]:
        return make_sync(self.async_client.get_channel)(name)

    def get_now_playing(self, channel: XMChannel) -> Union[Dict[str, Any], None]:
        return make_sync(self.async_client.get_now_playing)(channel)

    def close_session(self):
        return make_sync(self.async_client.close_session)()

    def close(self) -> None:
        """Closes the client's HTTP session. Safe to call more than once."""
        return make_sync(self.async_client.close)()

    def reset_session(self):
        return self.async_client.reset_session()
