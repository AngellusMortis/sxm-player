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
    XMLiveChannel,
)

__all__ = [
    "HLS_AES_KEY",
    "AuthenticationError",
    "SXMClient",
    "SXMClientAsync",
    "SegmentRetrievalException",
]


SXM_APP_VERSION = "5.36.514"
SXM_DEVICE_MODEL = "EverestWebClient"
HLS_AES_KEY = base64.b64decode("0Nsco7MAgxowGvkUT8aYag==")
FALLBACK_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:89.0) Gecko/20100101 Firefox/89.0"
)
REST_V2_FORMAT = "https://player.siriusxm.com/rest/v2/experience/modules/{}"
SESSION_MAX_LIFE = 14400

# metronome clock-sync endpoint and the refresh cadence the web player
# settles into after its startup burst
METRONOME_PATH = "/time/v1/metronome"
METRONOME_INTERVAL = 15 * 60

# edge-gateway api (the newer api behind the SXM web player) that serves
# the unified channel catalog and XTRA channel playback
EDGE_GATEWAY_BASE = "https://api.edge-gateway.siriusxm.com"
EDGE_IMAGE_BASE = "https://imgsrv-sxm-prod-device.streaming.siriusxm.com/"
# the "all channels" curated grouping page the web player browses
BROWSE_ALL_CHANNELS_PAGE_ID = "403ab6a5-d3c9-4c2a-a722-a94a6a5fd056"
BROWSE_ALL_CHANNELS_CONTAINER_ID = "3JoBfOCIwo6FmTpzM1S2H7"
BROWSE_ALL_CHANNELS_SET_ID = "5mqCLZ21qAwnufKT8puUiM"
BROWSE_PAGE_SIZE = 100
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


def _parse_edge_expiry(value: Optional[str]) -> float:
    """Parses an edge-gateway ISO expiry into an epoch timestamp"""

    if value:
        with contextlib.suppress(ValueError):
            dt = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
            return dt.timestamp()
    # sessions last ~3h; be conservative when the expiry is missing
    return time.time() + 7200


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


class SXMError(Exception):
    """Base class for all other SXM Errors"""


class ConfigurationError(SXMError):
    """SXM Configuration retrive failed, renew session, and try again later"""


class AuthenticationError(SXMError):
    """SXM Authentication failed, renew session"""


class SegmentRetrievalException(SXMError):
    """failed to get HLS segment, renew session"""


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
        Sets your SXM account region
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
        Returns if account is logged into SXM's servers
    is_session_authenticated : bool
        Returns if session is valid and ready to use
    sxmak_token : str
        Session token from the SXMAKTOKEN cookie; sent with every playlist
        and segment request
    gup_id : str
        Account ID from the SXMDATA cookie; sent with every playlist and
        segment request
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
    _playlists: Dict[str, str]
    _use_primary: bool
    _ua: Dict[str, Any]
    _session: Optional[httpx.AsyncClient]
    _configuration: Optional[Dict] = None
    _urls: Optional[Dict[str, str]] = None
    # edge-gateway session token (unified catalog + XTRA playback)
    _edge_token: Optional[str] = None
    _edge_token_expiry: float = 0.0
    # XTRA playback state, keyed by channel guid
    _xtra_states: Dict[str, XtraPlaybackState]
    # base url of the variant playlist each clip's segments live under,
    # keyed by clip stream id
    _xtra_bases: Dict[str, str]
    # AES-128 keys for XTRA clip segments, keyed by key id
    _xtra_keys: Dict[str, bytes]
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
            Region of the SXM account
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

        self._edge_token = None
        self._edge_token_expiry = 0.0
        # XTRA playback state; deliberately not cleared by reset_session so
        # a mid-stream session reset does not wipe the stitched timeline
        self._xtra_states = {}
        self._xtra_bases = {}
        self._xtra_keys = {}

        # metronome clock-offset tracking; the background task only runs
        # for directly-owned async clients
        self._metronome_enabled = _metronome
        self._metronome_task = None
        self._offset = None

        self.username = username
        self.password = password
        self.region = region
        self.stream_quality = quality

        self._playlists = {}
        # lineup map of channel guid -> XMChannel, insertion-ordered
        # by channel number, built once after the catalog first loads
        self._channels: Optional[Dict[str, XMChannel]] = None
        self._favorite_channels: Optional[Dict[str, XMChannel]] = None
        # flat lookup of every channel's `normalized_names` key to the
        # channel's guid, built once after the channel list first loads
        self._channel_lookup: Optional[Dict[str, str]] = None
        self._use_primary = True

        # vars to manage session cache
        self.last_renew = None
        self.update_interval = 30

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
        session = self._session
        return session is not None and "SXMAUTHNEW" in session.cookies

    @property
    def is_session_authenticated(self) -> bool:
        session = self._session
        return (
            session is not None
            and "AWSALB" in session.cookies
            and "JSESSIONID" in session.cookies
        )

    @property
    def sxmak_token(self) -> Union[str, None]:
        session = self._session
        if session is None:
            return None
        try:
            token = session.cookies["SXMAKTOKEN"]
            return token.split("=", 1)[1].split(",", 1)[0]
        except (KeyError, IndexError):
            return None

    @property
    def gup_id(self) -> Union[str, None]:
        session = self._session
        if session is None:
            return None
        try:
            data = session.cookies["SXMDATA"]
            return json.loads(urllib.parse.unquote(data))["gupId"]
        except (KeyError, ValueError):
            return None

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

    def _extract_configuration(self, data: dict):
        _config = {}
        config = data["moduleList"]["modules"][0]["moduleResponse"]["configuration"][
            "components"
        ]
        for item in config:
            _config[item["name"]] = item
        return _config

    @property
    async def configuration(self) -> dict:
        return await self._load_configuration()

    async def _load_configuration(self) -> dict:
        if self._configuration is not None:
            return self._configuration

        data = await self.get_configuration()
        if data is None:
            raise ConfigurationError

        self._configuration = self._extract_configuration(data)
        return self._configuration

    def _extract_urls(self, urls: dict):
        _urls = {}
        for url in urls["settings"][0]["relativeUrls"]:
            if "url" in url:
                _urls[url["name"]] = url["url"]

        return _urls

    @property
    async def urls(self) -> Dict[str, str]:
        return await self._load_urls()

    async def _load_urls(self) -> Dict[str, str]:
        if self._urls is not None:
            return self._urls

        urls = (await self.configuration)["relativeUrls"]
        self._urls = self._extract_urls(urls)
        return self._urls

    @property
    def primary(self) -> bool:
        return self._use_primary

    async def get_primary_hls_root(self) -> str:
        urls = await self.urls

        return urls["Live_Primary_HLS"]

    async def get_secondary_hls_root(self) -> str:
        urls = await self.urls

        return urls["Live_Secondary_HLS"]

    async def get_hls_root(self) -> str:
        if self._use_primary:
            return await self.get_primary_hls_root()
        return await self.get_secondary_hls_root()

    def set_primary(self, value: bool, reset_playlists: bool = True):
        """
        Switches the HLS root used for playlists and segments.

        Buffered playlists are dropped unless `reset_playlists` is false,
        which lets a failover cut over seamlessly.
        """

        self._use_primary = value
        if reset_playlists:
            self._playlists = {}

    async def login(self) -> bool:
        """Attempts to log into SXM with stored username/password"""

        self._log.debug(f"Logging in as {self.username}...")
        postdata = self._get_device_info()
        postdata.update(
            {
                "standardAuth": {
                    "username": self.username,
                    "password": self.password,
                }
            }
        )

        data = await self._post("modify/authentication", postdata, authenticate=False)
        if not data:
            return False

        try:
            return data["status"] == 1 and self.is_logged_in
        except KeyError:
            self._log.error("Error decoding json response for login")
            return False

    @retry(wait=wait_fixed(3), stop=stop_after_attempt(10))
    async def authenticate(self) -> bool:
        """
        Attempts to create a valid session for use with the client

        Raises
        ------
        AuthenticationError
            If login failed and session now needs to be reset

        """

        if not self.is_logged_in and not await self.login():
            self._log.error("Unable to authenticate because login failed")
            await self.close_session()
            self.reset_session()
            raise AuthenticationError("Reset session")

        data = await self._post(
            "resume?OAtrial=false", self._get_device_info(), authenticate=False
        )
        if not data:
            return False

        try:
            return data["status"] == 1 and self.is_session_authenticated
        except KeyError:
            self._log.error("Error parsing json response for authentication")
            self._log.error(traceback.format_exc())
            return False

    @retry(wait=wait_fixed(3), stop=stop_after_attempt(10))
    async def get_configuration(self) -> Optional[Dict[str, Any]]:
        params = {
            "result-template": "html5",
            "app-region": self.region.value,
            "cacheBuster": str(int(time.time())),
        }

        return await self._get("get/configuration", params=params)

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
            Use cached playlists for force new retrival. Defaults to `True`

        """

        self._log.debug(
            f"Getting playlist for channel {channel_id} (use_cache={use_cache})"
        )

        channel = await self.get_channel(channel_id)
        if channel is not None and channel.is_xtra:
            # XTRA channels stitch VOD clips into a live-style playlist
            # instead of rebroadcasting a live HLS stream
            return await self._get_xtra_playlist(channel)

        url = await self._get_playlist_url(channel_id, use_cache)
        if url is None:
            self._log.warning(f"Unable to get playlist URL for channel {channel_id}")
            return None

        response = None
        try:
            response = await self._make_request("GET", url, self._token_params())

            if response.status_code == 403:
                self._log.info("Received status code 403 on playlist, renewing session")
                return await self.get_playlist(channel_id, False)

            if response.is_error:
                self._log.warning(
                    f"Received status code {response.status_code} on playlist"
                    f" for channel {channel_id} from {url}"
                )
                self._log.warning(f"Playlist response body: {response.text[:500]}")
                response = None

        except httpx.RequestError as e:
            self._log.error(f"Error getting playlist for {channel_id} from {url}: {e}")

        if response is None:
            return None

        # rewrite segment paths to be HLS-root-relative so segment requests
        # keep flowing through the proxy instead of straight to the CDN
        playlist_entries = []
        url_path = urllib.parse.urlparse(url).path
        aac_path_matches = re.findall("AAC_Data.*", url_path)
        aac_path = aac_path_matches[0] if aac_path_matches else None
        base_dir = url_path.rsplit("/", 1)[0]

        for raw_line in response.text.split("\n"):
            line = raw_line.strip()
            if not line:
                continue

            if line.split("?", 1)[0].endswith(".aac"):
                if line.startswith("http"):
                    # absolute segment url: keep only its path so the client
                    # still controls which HLS root and auth it is fetched with
                    playlist_entries.append(
                        urllib.parse.urlparse(line).path.lstrip("/")
                    )
                elif aac_path is not None:
                    # swap the variant's .m3u8 filename for the segment name
                    playlist_entries.append(
                        re.sub(r"[^/]+\.m3u8$", line.lstrip("/"), aac_path)
                    )
                else:
                    # no AAC_Data in the playlist url: anchor relative
                    # segments on the playlist's own directory
                    playlist_entries.append(
                        f"{base_dir.lstrip('/')}/{line.lstrip('/')}"
                    )
            else:
                playlist_entries.append(line)

        return "\n".join(playlist_entries)

    @retry(wait=wait_fixed(1), stop=stop_after_attempt(5))
    async def get_segment(self, path: str) -> Union[bytes, None]:
        """
        Gets raw HLS segment for given path

        Paths resolve against the current HLS root first, then the other
        root, so a bad CDN edge does not kill the stream. A 403 is an auth
        problem on both roots and still raises.

        Parameters
        ----------
        path : str
            SXM path

        Raises
        ------
        SegmentRetrievalException
            If segments are starting to come back forbidden and session
            needs reset

        """

        self._ensure_metronome_task()

        if path.startswith("xtra/"):
            # XTRA clip segment; the stream's base url was recorded when its
            # manifest was stitched, and clip fetches need no auth params
            parts = path.split("/", 2)
            base = self._xtra_bases.get(parts[1]) if len(parts) == 3 else None
            if base is None:
                self._log.warning(f"Unknown XTRA segment path: {path}")
                return None

            res = await self._get_session().get(f"{base}/{parts[2]}")
        else:
            current_primary = self._use_primary
            roots = [await self.get_hls_root()]
            other_root = (
                await self.get_secondary_hls_root()
                if current_primary
                else await self.get_primary_hls_root()
            )
            if other_root not in roots:
                roots.append(other_root)

            session = self._get_session()
            for idx, root in enumerate(roots):
                base = root if root.endswith("/") else root + "/"
                # root-relative join keeps the HLS root's own path when the
                # segment path is absolute
                url = urllib.parse.urljoin(base, path.lstrip("/"))

                try:
                    res = await session.get(url, params=self._token_params())
                except httpx.RequestError as e:
                    self._log.error(f"Error getting segment {path} from {url}: {e}")
                    continue

                if res.status_code == 403:
                    raise SegmentRetrievalException(
                        "Received status code 403 on segment, renew session"
                    )

                if res.is_error:
                    self._log.warning(
                        f"Received status code {res.status_code} on segment"
                    )
                    if idx < len(roots) - 1:
                        continue
                    return None

                if idx > 0:
                    # the root that answered takes over without discarding
                    # the playlists buffered for the old one
                    self.set_primary(not current_primary, reset_playlists=False)
                return res.content

            return None

        if res.status_code == 403:
            raise SegmentRetrievalException(
                "Received status code 403 on segment, renew session"
            )

        if res.is_error:
            self._log.warning(f"Received status code {res.status_code} on segment")
            return None

        return res.content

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
        Gets raw dictionary of response data for the live channel.

        `data['messages'][0]['code']`
            will have the status response code from SXM

        `data['moduleList']['modules'][0]['moduleResponse']['liveChannelData']`
            will have the raw data that can be passed into
            `XMLiveChannel` constructor to create an object

        Parameters
        ----------
        channel : XMChannel
            SXM channel to look up live channel data for

        """

        now = time.time()
        now_dt = datetime.datetime.fromtimestamp(now).replace(
            tzinfo=datetime.timezone.utc
        )

        params = {
            "assetGUID": channel.guid,
            "ccRequestType": "AUDIO_VIDEO",
            "channelId": channel.id,
            "hls_output_mode": "custom",
            "marker_mode": "all_separate_cue_points",
            "result-template": "web",
            "time": str(round(now * 1000.0)),
            "timestamp": now_dt.isoformat("T") + "Z",
        }

        return await self._get("tune/now-playing-live", params)

    async def close_session(self):
        if self._session is not None:
            if self._metronome_task is not None:
                self._metronome_task.cancel()
                with contextlib.suppress(CancelledError):
                    await self._metronome_task
                self._metronome_task = None
            await self._session.aclose()
            # a later request lazily recreates the session via _get_session
            self._session = None

    async def close(self) -> None:
        """Closes the client's HTTP session. Safe to call more than once."""
        await self.close_session()

    def reset_session(self) -> httpx.AsyncClient:
        """Resets session used by client"""

        self._session_start = time.monotonic()
        self._session = httpx.AsyncClient()
        self._session.headers.update({"User-Agent": self._ua["string"]})
        self._urls = None
        self._configuration = None
        return self._session

    def _get_session(self) -> httpx.AsyncClient:
        """
        Returns the HTTP session, (re)creating one if it was closed

        the session is Optional once closed; every request goes through
        here so a closed client degrades instead of raising on None
        """

        if self._session is None:
            return self.reset_session()
        return self._session

    def _token_params(self) -> Dict[str, Union[str, None]]:
        return {
            "token": self.sxmak_token,
            "consumer": "k2",
            "gupId": self.gup_id,
        }

    def _get_device_info(self) -> dict:
        """Generates a dict of device info to pass to SXM"""

        browser_version = self._ua["user_agent"]["major"]
        if self._ua["user_agent"]["minor"] is not None:
            browser_version = f"{browser_version}.{self._ua['user_agent']['minor']}"
        if self._ua["user_agent"]["patch"] is not None:
            browser_version = f"{browser_version}.{self._ua['user_agent']['patch']}"

        return {
            "resultTemplate": "web",
            "deviceInfo": {
                "osVersion": self._ua["os"]["family"],
                "platform": "Web",
                "sxmAppVersion": SXM_APP_VERSION,
                "browser": self._ua["user_agent"]["family"],
                "browserVersion": browser_version,
                "appRegion": self.region.value,
                "deviceModel": SXM_DEVICE_MODEL,
                "clientDeviceId": "null",
                "player": "html5",
                "clientDeviceType": "web",
            },
        }

    async def _make_request(
        self,
        method: str,
        path: str,
        params: Dict[str, Any],
        url_format: str = REST_V2_FORMAT,
    ) -> httpx.Response:
        self._ensure_metronome_task()

        url = path if path.startswith("http") else url_format.format(path)

        session = self._get_session()
        try:
            if method == "GET":
                response = await session.get(url, params=params)
            elif method == "POST":
                response = await session.post(url, json=params)
            else:
                raise httpx.RequestError("only GET and POST")
        except httpx.RequestError as e:
            self._log.error(
                f"An Exception occurred when trying to perform the {method} request"
                f" to {url}!"
            )
            # token is the sxmak session credential; never log its value
            logged_params = {
                key: ("<redacted>" if key == "token" else value)
                for key, value in params.items()
            }
            self._log.error(f"Params: {logged_params}")
            self._log.error(f"Method: {method}")
            self._log.error(f"Request: {e.request}")

            if isinstance(e, httpx.HTTPStatusError):
                self._log.error(f"Response: {e.response}")
            raise

        return response

    async def _request(
        self,
        method: str,
        path: str,
        params: Dict[str, str],
        authenticate: bool = True,
        url_format: str = REST_V2_FORMAT,
    ) -> Union[Dict[str, Any], None]:
        """Makes a GET or POST request to SXM servers"""

        method = method.upper()

        if authenticate:
            now = time.monotonic()
            if (now - self._session_start) > SESSION_MAX_LIFE:
                self._log.info("Session exceed max time, reseting")
                await self.close_session()
                self.reset_session()

            if not self.is_session_authenticated and not await self.authenticate():
                self._log.error("Unable to authenticate")
                return None

        response = await self._make_request(method, path, params, url_format=url_format)

        if response.is_error:
            self._log.warning(
                f"Received status code {response.status_code} for path '{path}'"
            )
            self._log.warning(f"Response: {response.text}")
            return None

        try:
            return response.json()["ModuleListResponse"]
        except (KeyError, ValueError):
            self._log.error(f"Error decoding json for path '{path}'")
            return None

    async def _get(
        self,
        path: str,
        params: Dict[str, str],
        authenticate: bool = True,
        url_format: str = REST_V2_FORMAT,
    ) -> Union[Dict[str, Any], None]:
        """Makes a GET request to SXM servers"""

        return await self._request(
            "GET", path, params, authenticate, url_format=url_format
        )

    async def _post(
        self,
        path: str,
        postdata: dict,
        channel_list: bool = False,
        authenticate: bool = True,
        url_format: str = REST_V2_FORMAT,
    ) -> Union[Dict[str, Any], None]:
        """Makes a POST request to SXM servers"""
        postdata = {"moduleList": {"modules": [{"moduleRequest": postdata}]}}

        if channel_list:
            # the chained dict literal defeats the pinned py3.9-era stubs' inference
            postdata["moduleList"]["modules"][0].update(  # type: ignore[ty:no-matching-overload]
                {
                    "moduleArea": "Discovery",
                    "moduleType": "ChannelListing",
                    "moduleRequest": {"resultTemplate": "responsive"},
                }
            )

        return await self._request(
            "POST", path, postdata, authenticate, url_format=url_format
        )

    async def _get_playlist_url(
        self,
        channel_id: str,
        use_cache: bool = True,
        max_attempts: int = 5,
    ) -> Union[str, None]:
        """Returns HLS live stream URL for a given `XMChannel`"""

        channel = await self.get_channel(channel_id)
        if channel is None:
            self._log.info(f"No channel for {channel_id}")
            return None

        now = time.monotonic()
        # a stale copy stays buffered so an outage can degrade to it
        # instead of erroring out mid-stream
        cached_playlist = self._playlists.get(channel.id)
        if (
            use_cache
            and cached_playlist is not None
            and self.last_renew is not None
            and (now - self.last_renew) <= self.update_interval
        ):
            return cached_playlist

        data = await self.get_now_playing(channel)
        if data is None:
            self._log.warning(
                f"Unable to get now playing data for channel {channel_id}"
            )
            if cached_playlist is not None:
                self._log.info(
                    "Live channel data unavailable, serving cached playlist"
                    f" for channel {channel_id}"
                )
                return cached_playlist
            return None

        # parse response
        try:
            message = data["messages"][0]["message"]
            message_code = data["messages"][0]["code"]

        except (KeyError, IndexError):
            self._log.error(
                f"Error parsing json response for playlist for channel {channel_id}"
            )
            self._log.error(traceback.format_exc())
            return None

        # login if session expired
        if message_code in {201, 208}:
            if max_attempts > 0:
                self._log.info("Session expired, logging in and authenticating")
                if await self.authenticate():
                    self._log.info("Successfully authenticated")
                    return await self._get_playlist_url(
                        channel.id, use_cache, max_attempts - 1
                    )
                self._log.error("Failed to authenticate")
                return None
            self._log.warning("Reached max attempts for playlist")
            return None
        if message_code == 204:
            self._log.warning("Multiple login error received, reseting session")
            await self.close_session()
            self.reset_session()
            if await self.authenticate():
                self._log.info("Successfully authenticated")
                return await self._get_playlist_url(
                    channel.id, use_cache, max_attempts - 1
                )
            self._log.error("Failed to authenticate")
            return None
        if message_code != 100:
            self._log.warning(
                f"Received error {message_code} {message} for channel "
                f"{channel.pretty_name} (tuned with channelId={channel.id}, "
                f"assetGUID={channel.guid})"
            )
            if cached_playlist is not None:
                self._log.info(f"Serving cached playlist for channel {channel_id}")
                return cached_playlist
            return None

        live_channel_raw = data["moduleList"]["modules"][0]
        live_channel = XMLiveChannel.from_dict(live_channel_raw)
        live_channel.set_stream_quality(self.stream_quality)
        live_channel.set_hls_roots(
            await self.get_primary_hls_root(), await self.get_secondary_hls_root()
        )

        self.update_interval = int(data["moduleList"]["modules"][0]["updateFrequency"])

        # get m3u8 url
        selected_primary = self._use_primary
        url = live_channel.primary_hls.url
        if not selected_primary:
            url = live_channel.secondary_hls.url
        self._log.debug(f"Live channel HLS url for {channel.pretty_name}: {url}")

        playlist = await self._get_playlist_variant_url(url)
        if playlist is None:
            # bad CDN edge or a poisoned variant: try the other HLS root
            alt_url = live_channel.secondary_hls.url
            if not selected_primary:
                alt_url = live_channel.primary_hls.url
            self._log.warning(
                f"Playlist fetch failed on "
                f"{'primary' if selected_primary else 'secondary'} HLS for "
                f"channel {channel.pretty_name}, trying the other endpoint"
            )
            playlist = await self._get_playlist_variant_url(alt_url)
            if playlist is not None:
                selected_primary = not selected_primary

        if playlist is not None:
            if selected_primary != self._use_primary:
                # the working root takes over without discarding buffered
                # playlists so the cutover is seamless
                self.set_primary(selected_primary, reset_playlists=False)
            self._playlists[channel.id] = playlist
            self.last_renew = time.monotonic()

            if self.update_handler is not None:
                self.update_handler(live_channel_raw)
            return self._playlists[channel.id]

        self._log.warning(
            f"Unable to get playlist variant url for channel {channel.pretty_name}"
        )
        if cached_playlist is not None:
            self._log.info(
                f"Failed to refresh playlist for channel {channel_id},"
                " serving cached playlist"
            )
            return cached_playlist
        return None

    async def _get_playlist_variant_url(self, url: str) -> Union[str, None]:
        self._ensure_metronome_task()

        try:
            res = await self._get_session().get(url, params=self._token_params())
        except httpx.RequestError as e:
            self._log.error(f"Error retrieving playlist variant url from {url}: {e}")
            return None

        if res.is_error:
            self._log.warning(
                f"Received status code {res.status_code} on playlist variant retrieval"
                f" from {url}"
            )
            self._log.warning(f"Variant response body: {res.text[:500]}")
            return None

        for raw_line in res.text.split("\n"):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue

            if line.split("?", 1)[0].endswith(".m3u8"):
                # first variant should be the 256k one
                if line.startswith("http"):
                    return line
                # resolve against the master playlist's directory; building
                # the base through urljoin drops any query string on `url`
                return urllib.parse.urljoin(urllib.parse.urljoin(url, "./"), line)

        self._log.warning(f"No variant playlist (.m3u8) found in response from {url}")
        self._log.warning(f"Variant response body: {res.text[:500]}")
        return None

    # ------------------------------------------------------------
    # edge-gateway api: unified channel catalog + XTRA playback
    # ------------------------------------------------------------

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

            if response.status_code in (401, 403):
                # token expired or revoked mid-flight; re-auth and retry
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
            token, expiry = await self._authenticate_edge()
            if token is not None:
                self._edge_token = token
                self._edge_token_expiry = expiry
                return token

        self._log.error("Unable to get an edge-gateway session token")
        return None

    async def _authenticate_edge(self) -> Tuple[Optional[str], float]:
        """
        Runs the edge-gateway device/identity/session auth chain and
        returns `(token, expiry_epoch)`"""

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
            return None, 0.0
        if response.is_error:
            self._log.warning("Edge-gateway device registration failed")
            return None, 0.0

        device_grant = response.json().get("grant")

        # 2. open an anonymous session with the device grant
        try:
            response = await session.post(
                f"{EDGE_GATEWAY_BASE}/session/v1/sessions/anonymous",
                json={},
                headers={"Authorization": f"Bearer {device_grant}"},
            )
        except httpx.RequestError as e:
            self._log.error(f"Error opening anonymous edge session: {e}")
            return None, 0.0
        if response.is_error:
            self._log.warning("Edge-gateway anonymous session failed")
            return None, 0.0

        anon_data = response.json()
        token: Optional[str] = anon_data.get("accessToken")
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
            return token, expiry
        if response.is_error:
            self._log.warning(
                "Edge-gateway identity auth failed; using anonymous session"
            )
            return token, expiry

        identity_grant = response.json().get("grant")

        try:
            response = await session.post(
                f"{EDGE_GATEWAY_BASE}/session/v1/sessions/authenticated",
                json={},
                headers={"Authorization": f"Bearer {identity_grant}"},
            )
        except httpx.RequestError as e:
            self._log.error(f"Error opening authenticated edge session: {e}")
            return token, expiry
        if response.is_error:
            self._log.warning(
                "Edge-gateway authenticated session failed; using anonymous session"
            )
            return token, expiry

        auth_data = response.json()
        auth_token = auth_data.get("accessToken")
        if auth_token is None:
            self._log.warning(
                "Authenticated edge session missing a token; using anonymous session"
            )
            return token, expiry

        return auth_token, _parse_edge_expiry(auth_data.get("accessTokenExpiresAt"))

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

        response = await self._edge_api(
            "POST",
            "/playback/play/v1/tuneSource",
            json_body={
                "id": channel.guid,
                "type": "channel-xtra",
                # the WEB variant points at a phantom manifest; FULL with
                # track resume support is what the web player sends
                "manifestVariant": "FULL",
                "trackResumeSupported": True,
                "hlsVersion": "V3",
                "mtcVersion": "V2",
            },
        )
        if response is None or response.is_error:
            status = "no response" if response is None else response.status_code
            body = "" if response is None else f", body: {response.text[:500]}"
            self._log.warning(
                f"Unable to tune XTRA channel {channel.pretty_name} ({status}{body})"
            )
            return 0

        data = response.json()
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
        Gets the AES-128 key for an XTRA clip segment

        Parameters
        ----------
        key_id : str
            Key id from the playlist's `#EXT-X-KEY` URI

        """

        if key_id in self._xtra_keys:
            return self._xtra_keys[key_id]

        response = await self._edge_api("GET", f"/playback/key/v1/{key_id}")
        if response is None or response.is_error:
            self._log.warning(f"Unable to get playback key {key_id}")
            return None

        try:
            key = base64.b64decode(response.json()["key"])
        except (KeyError, ValueError):
            self._log.error(f"Malformed playback key response for {key_id}")
            return None

        if len(key) != 16:
            self._log.error(f"Playback key {key_id} is not 16 bytes")
            return None

        self._xtra_keys[key_id] = key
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
        Sets your SXM account region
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
        Returns if account is logged into SXM's servers
    is_session_authenticated : bool
        Returns if session is valid and ready to use
    sxmak_token : str
        Session token from the SXMAKTOKEN cookie; sent with every playlist
        and segment request
    gup_id : str
        Account ID from the SXMDATA cookie; sent with every playlist and
        segment request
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
    def sxmak_token(self) -> Union[str, None]:
        return self.async_client.sxmak_token

    @property
    def gup_id(self) -> Union[str, None]:
        return self.async_client.gup_id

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
    def configuration(self) -> dict:
        return make_sync(self.async_client._load_configuration)()

    @property
    def urls(self) -> Dict[str, str]:
        return make_sync(self.async_client._load_urls)()

    @property
    def primary(self) -> bool:
        return self.async_client._use_primary

    def get_primary_hls_root(self) -> str:
        return make_sync(self.async_client.get_primary_hls_root)()

    def get_secondary_hls_root(self) -> str:
        return make_sync(self.async_client.get_secondary_hls_root)()

    def get_hls_root(self) -> str:
        return make_sync(self.async_client.get_hls_root)()

    def set_primary(self, value: bool, reset_playlists: bool = True):
        self.async_client.set_primary(value, reset_playlists=reset_playlists)

    def login(self) -> bool:
        return make_sync(self.async_client.login)()

    def authenticate(self) -> bool:
        return make_sync(self.async_client.authenticate)()

    def get_configuration(self) -> Optional[Dict[str, Any]]:
        return make_sync(self.async_client.get_configuration)()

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
