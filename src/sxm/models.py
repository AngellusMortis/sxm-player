from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import List, Optional, Tuple, Union

from pydantic import BaseModel, PrivateAttr

__all__ = [
    "ChannelSort",
    "ChannelType",
    "MusicChannelType",
    "QualitySize",
    "RegionChoice",
    "SportsChannelType",
    "TalkChannelType",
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
]


LIVE_PRIMARY_HLS = "https://siriusxm-priprodlive.akamaized.net"
LIVE_SECONDARY_HLS = "https://siriusxm-secprodlive.akamaized.net"

# SXM varies the casing of these tokens in playlist URLs, so match any variant
HLS_ROOT_TOKEN_RE = re.compile(r"%live_(primary|secondary)_hls%", re.IGNORECASE)


def parse_xm_datetime(dt_string: str):
    dt_string = dt_string.replace("+0000", "")
    dt = datetime.fromisoformat(dt_string)
    return dt.replace(tzinfo=timezone.utc)


def parse_xm_timestamp(timestamp: int):
    return datetime.fromtimestamp(timestamp / 1000, tz=timezone.utc)


class QualitySize(str, Enum):
    SMALL_64k = "SMALL"
    MEDIUM_128k = "MEDIUM"
    LARGE_256k = "LARGE"


class RegionChoice(str, Enum):
    US = "US"
    CA = "CA"


class ChannelSort(str, Enum):
    """Lineup sort orders accepted by the SXM browse API"""

    ALPHABETICAL = "ALPHABETICAL_ASC"
    CHANNEL_NUMBER = "CHANNEL_NUMBER_ASC"
    RECENTLY_PLAYED = "RECENTLY_PLAYED"


class ChannelType(str, Enum):
    """Top-level lineup filters, mirroring the player's filter bar"""

    ALL = "all"
    MUSIC = "music"
    TALK = "talk"
    SPORTS = "sports"
    IN_LIBRARY = "in-library"


class MusicChannelType(str, Enum):
    """Music genre filters; values are `music--<id>` browse filter ids"""

    HOLIDAY = "music--holiday"
    POP = "music--pop"
    ROCK = "music--rock"
    HIP_HOP = "music--hip-hop"
    R_AND_B = "music--r-and-b"
    DANCE_AND_ELECTRONIC = "music--dance-and-electronic"
    COUNTRY = "music--country"
    CHRISTIAN_AND_GOSPEL = "music--christian-and-gospel"
    CLASSICAL = "music--classical"
    JAZZ = "music--jazz"
    STAGE_AND_SCREEN = "music--stage-and-screen"
    STANDARDS = "music--standards"
    LATIN = "music--latin"
    REGGAE = "music--reggae"
    FAMILY_AND_KIDS = "music--family-and-kids"
    CANADA_AND_MORE = "music--canada-and-more"
    JUST_MUSIC = "music--just-music"
    YEARS_1950S = "music--1950s"
    YEARS_1960S = "music--1960s"
    YEARS_1970S = "music--1970s"
    YEARS_1980S = "music--1980s"
    YEARS_1990s = "music--1990s"
    YEARS_2000S = "music--2000s"
    YEARS_2010S = "music--2010s"
    TODAYS_HITS = "music--todays-hits"
    TOP_100 = "music--top-100"
    NEW_MUSIC_DISCOVERY = "music--new-music-discovery"
    DEEP_CUTS = "music--deep-cuts"
    MUSIC_MASH = "music--music-mash"
    WORKOUT = "music--workout"
    RELAX = "music--relax"
    SLEEP = "music--sleep"
    FOCUS = "music--focus"
    HAPPY = "music--happy"
    INSTRUMENTALS = "music--instrumentals"
    WAKE_UP = "music--wake-up"
    PARTY = "music--party"
    INTERNATIONAL = "music--international"
    PLACES = "music--places"


class TalkChannelType(str, Enum):
    """Talk genre filters; values are `talk--<id>` browse filter ids"""

    HOWARD_STERN = "talk--howard-stern"
    NEWS_AND_POLITICS = "talk--news-and-politics"
    TALK_AND_ENTERTAINMENT = "talk--talk-and-entertainment"
    COMEDY = "talk--comedy"
    BUSINESS = "talk--business"
    RELIGION_AND_SPIRITUALITY = "talk--religion-and-spirituality"
    CANADA_AND_MORE = "talk--canada-and-more"


class SportsChannelType(str, Enum):
    """Sports genre filters; values are `sports--<id>` browse filter ids"""

    SPORTS_TALK = "sports--sports-talk"
    NFL_GAMES = "sports--nfl-games"
    MLB_GAMES = "sports--mlb-games"
    NBA_GAMES = "sports--nba-games"
    NHL_GAMES = "sports--nhl-games"
    COLLEGE_GAMES = "sports--college-games"
    LOCAL_SPORTS_TALK = "sports--local-sports-talk"
    MOTOR_SPORTS = "sports--motor-sports"
    SPORTS_EN_ESPANOL = "sports--sports-en-espanol"


class XMArt(BaseModel):
    name: Optional[str]
    url: str
    art_type: str

    @staticmethod
    def from_dict(data: dict) -> XMArt:
        return XMArt(
            name=data.get("name"),
            url=data["url"],
            art_type=data["type"],
        )


class XMImage(XMArt):
    platform: Optional[str] = None
    height: Optional[int] = None
    width: Optional[int] = None
    size: Optional[str] = None

    @staticmethod
    def from_dict(data: dict) -> XMImage:
        return XMImage(
            name=data.get("name"),
            url=data["url"],
            art_type="IMAGE",
            platform=data.get("platform"),
            height=data.get("height"),
            width=data.get("width"),
            size=data.get("size"),
        )


class XMCategory(BaseModel):
    guid: str
    name: str
    key: Optional[str] = None
    order: Optional[int] = None
    short_name: Optional[str] = None

    @staticmethod
    def from_dict(data: dict) -> XMCategory:
        return XMCategory(
            guid=data["categoryGuid"],
            name=data["name"],
            key=data.get("key"),
            order=data.get("order"),
            short_name=data.get("shortName"),
        )


class XMMarker(BaseModel):
    guid: str
    time: datetime
    time_seconds: int
    duration: timedelta

    @staticmethod
    def from_dict(data: dict) -> XMMarker:
        time = parse_xm_timestamp(data["time"])
        return XMMarker(
            guid=data["assetGUID"],
            time=time,
            time_seconds=int(time.timestamp()),
            duration=timedelta(seconds=data["duration"]),
        )


class XMShow(BaseModel):
    guid: str
    medium_title: str
    long_title: str
    short_description: str
    long_description: str
    arts: List[XMArt]
    # ... plus many unused

    @staticmethod
    def from_dict(data: dict) -> XMShow:
        arts: List[XMArt] = [
            XMImage.from_dict(art)
            for art in data.get("creativeArts", [])
            if art["type"] == "IMAGE"
        ]

        return XMShow(
            guid=data["showGUID"],
            medium_title=data["mediumTitle"],
            long_title=data["longTitle"],
            short_description=data["shortDescription"],
            long_description=data["longDescription"],
            arts=arts,
        )


class XMEpisode(BaseModel):
    guid: str
    medium_title: str
    long_title: str
    short_description: str
    long_description: str
    show: XMShow
    # ... plus many unused

    @staticmethod
    def from_dict(data: dict) -> XMEpisode:
        return XMEpisode(
            guid=data["episodeGUID"],
            medium_title=data["mediumTitle"],
            long_title=data["longTitle"],
            short_description=data["shortDescription"],
            long_description=data["longDescription"],
            show=XMShow.from_dict(data["show"]),
        )


class XMEpisodeMarker(XMMarker):
    episode: XMEpisode

    @staticmethod
    def from_dict(data: dict) -> XMEpisodeMarker:
        time = parse_xm_timestamp(data["time"])
        return XMEpisodeMarker(
            guid=data["assetGUID"],
            time=time,
            time_seconds=int(time.timestamp()),
            duration=timedelta(seconds=data["duration"]),
            episode=XMEpisode.from_dict(data["episode"]),
        )


class XMArtist(BaseModel):
    name: str

    @staticmethod
    def from_dict(data: dict) -> XMArtist:
        return XMArtist(name=data["name"])


class XMAlbum(BaseModel):
    title: Optional[str] = None
    arts: List[XMArt]

    @staticmethod
    def from_dict(data: dict) -> XMAlbum:
        arts: List[XMArt] = [
            XMImage.from_dict(art)
            for art in data.get("creativeArts", [])
            if art["type"] == "IMAGE"
        ]

        return XMAlbum(title=data.get("title"), arts=arts)


class XMCut(BaseModel):
    title: str
    artists: List[XMArtist]
    cut_type: Optional[str] = None

    @staticmethod
    def from_dict(data: dict) -> XMCut:
        artists: List[XMArtist] = [
            XMArtist.from_dict(artist) for artist in data["artists"]
        ]

        return XMCut(
            title=data["title"],
            cut_type=data.get("cutContentType"),
            artists=artists,
        )


class XMSong(XMCut):
    album: Optional[XMAlbum] = None
    itunes_id: Optional[str] = None

    @staticmethod
    def from_dict(data: dict) -> XMSong:
        album: Optional[XMAlbum] = None
        itunes_id: Optional[str] = None

        if "album" in data:
            album = XMAlbum.from_dict(data["album"])

        for external_id in data.get("externalIds", []):
            if external_id["id"] == "iTunes":
                itunes_id = external_id["value"]

        artists: List[XMArtist] = [
            XMArtist.from_dict(artist) for artist in data["artists"]
        ]

        return XMSong(
            title=data["title"],
            cut_type=data.get("cutContentType"),
            artists=artists,
            album=album,
            itunes_id=itunes_id,
        )


class XMCutMarker(XMMarker):
    cut: XMCut

    @staticmethod
    def from_dict(data: dict) -> XMCutMarker:
        if data["cut"].get("cutContentType", None) == "Song":
            cut: XMCut = XMSong.from_dict(data["cut"])
        else:
            cut = XMCut.from_dict(data["cut"])
        # other cuts, not done: Exp, Link., maybe more?

        time = parse_xm_timestamp(data["time"])

        return XMCutMarker(
            guid=data["assetGUID"],
            time=time,
            time_seconds=int(time.timestamp()),
            duration=timedelta(seconds=data["duration"]),
            cut=cut,
        )


class XMPosition(BaseModel):
    timestamp: datetime
    position: str

    @staticmethod
    def from_dict(data: dict) -> XMPosition:
        return XMPosition(
            timestamp=parse_xm_datetime(data["timestamp"]),
            position=data["position"],
        )


class XMHLSInfo(BaseModel):
    name: str
    size: str
    position: Optional[XMPosition] = None
    _url: str = PrivateAttr(...)
    _primary_root: str = PrivateAttr(LIVE_PRIMARY_HLS)
    _secondary_root: str = PrivateAttr(LIVE_SECONDARY_HLS)
    # + unused chunks

    _url_cache: Optional[str] = PrivateAttr(None)

    @staticmethod
    def from_dict(data: dict) -> XMHLSInfo:
        position: Optional[XMPosition] = None
        if "position" in data:
            position = XMPosition.from_dict(data["position"])

        hls_info = XMHLSInfo(
            name=data["name"],
            size=data["size"],
            position=position,
        )
        hls_info._url = data["url"]
        return hls_info

    @property
    def url(self):
        if self._url_cache is not None:
            return self._url_cache

        match = HLS_ROOT_TOKEN_RE.search(self._url)
        if match is None:
            # not a templated playlist URL, return it untouched
            self._url_cache = self._url
        else:
            # the token picks the root, even when it disagrees with the
            # hls info's name
            if match.group(1).lower() == "primary":
                root = self._primary_root
            else:
                root = self._secondary_root

            # normalize the seam so root and path join with one slash
            prefix = self._url[: match.start()]
            path = self._url[match.end() :].lstrip("/")
            self._url_cache = f"{prefix}{root.rstrip('/')}/{path}"

        return self._url_cache

    def set_hls_roots(self, primary: str, secondary: str):
        self._primary_root = primary
        self._secondary_root = secondary
        self._url_cache = None


class XMChannel(BaseModel):
    """See `tests/sample_data/xm_channel.json` for sample"""

    guid: str
    id: str
    name: str
    streaming_name: str
    sort_order: int
    short_description: str
    medium_description: str
    url: str
    is_available: bool
    is_favorite: bool
    is_mature: bool
    # internet-only channel with no satellite broadcast
    ip_only: bool
    channel_number: int  # actually siriusChannelNumber
    images: List[XMImage]
    categories: List[XMCategory]
    # streaming-only shuffle channel (XTRA), plays curated clips
    # instead of a live broadcast; playback uses the tune/peek flow
    is_xtra: bool = False
    # ... plus many unused

    _normalized_names: Optional[Tuple[str, ...]] = PrivateAttr(None)

    @staticmethod
    def from_dict(data: dict):
        images: List[XMImage] = [
            XMImage.from_dict(image) for image in data["images"]["images"]
        ]

        categories: List[XMCategory] = [
            XMCategory.from_dict(category)
            for category in data["categories"]["categories"]
        ]

        return XMChannel(
            guid=data["channelGuid"],
            id=data["channelId"],
            name=data["name"],
            streaming_name=data["streamingName"],
            sort_order=data["sortOrder"],
            short_description=data["shortDescription"],
            medium_description=data["mediumDescription"],
            url=data["url"],
            is_available=data["isAvailable"],
            is_favorite=data["isFavorite"],
            is_mature=data["isMature"],
            # satellite channels omit the key or send it as false
            ip_only=data.get("ipOnly", False),
            channel_number=data["siriusChannelNumber"],
            images=images,
            categories=categories,
            is_xtra=data.get("isXtra", False),
        )

    @property
    def pretty_name(self) -> str:
        """Returns a formated version of channel number + channel name"""
        return f"#{self.channel_number} {self.name}"

    @property
    def normalized_names(self) -> Tuple[str, ...]:
        """
        Returns every lowercase lookup value `get_channel` can match
        against for this channel: name, id, guid, channel number, the
        name with spaces replaced by dashes, and the name with
        `siriusxm` stripped out
        """
        if self._normalized_names is not None:
            return self._normalized_names

        lowered = self.name.lower()
        values = [
            lowered,
            self.id.lower(),
            self.guid.lower(),
            str(self.channel_number),
            lowered.replace(" ", "-"),
        ]
        stripped = lowered.replace("siriusxm", " ").strip()
        if stripped and stripped not in values:
            values.append(stripped)
        self._normalized_names = tuple(values)
        return self._normalized_names


class XMLiveChannel(BaseModel):
    """See `tests/sample_data/xm_live_channel.json` for sample"""

    id: str
    hls_infos: List[XMHLSInfo]
    custom_hls_infos: List[XMHLSInfo]
    episode_markers: List[XMEpisodeMarker]
    cut_markers: List[XMCutMarker]
    tune_time: Optional[datetime] = None
    # ... plus many unused

    _stream_quality: QualitySize = PrivateAttr(QualitySize.LARGE_256k)
    _song_cuts: Optional[List[XMCutMarker]] = PrivateAttr(None)
    _primary_hls: Optional[XMHLSInfo] = PrivateAttr(None)
    _secondary_hls: Optional[XMHLSInfo] = PrivateAttr(None)

    @staticmethod
    def from_dict(
        data: dict,
    ) -> XMLiveChannel:
        hls_infos: List[XMHLSInfo] = [
            XMHLSInfo.from_dict(info)
            for info in data["moduleResponse"]["liveChannelData"]["hlsAudioInfos"]
        ]

        custom_hls_infos = XMLiveChannel._get_custom_hls_infos(
            data["moduleResponse"]["liveChannelData"]["customAudioInfos"]
        )
        episode_markers, cut_markers = XMLiveChannel._get_markers(
            data["moduleResponse"]["liveChannelData"]["markerLists"]
        )

        return XMLiveChannel(
            id=data["moduleResponse"]["liveChannelData"]["channelId"],
            hls_infos=hls_infos,
            custom_hls_infos=custom_hls_infos,
            tune_time=parse_xm_datetime(data["wallClockRenderTime"]),
            episode_markers=episode_markers,
            cut_markers=cut_markers,
        )

    def set_stream_quality(self, value: QualitySize):
        self._stream_quality = value
        self._primary_hls = None
        self._secondary_hls = None

    def set_hls_roots(self, primary: str, secondary: str):
        for hls_info in self.hls_infos:
            hls_info.set_hls_roots(primary, secondary)

        for hls_info in self.custom_hls_infos:
            hls_info.set_hls_roots(primary, secondary)

    @property
    def primary_hls(self) -> XMHLSInfo:
        if self._primary_hls is not None:
            return self._primary_hls

        for hls_info in self.hls_infos:
            if hls_info.name == "primary":
                self._primary_hls = hls_info
                # found the one we really want
                if hls_info.size == self._stream_quality.value:
                    break

        return self._primary_hls  # type: ignore

    @property
    def secondary_hls(self) -> XMHLSInfo:
        if self._secondary_hls is not None:
            return self._secondary_hls

        for hls_info in self.hls_infos:
            if hls_info.name == "secondary":
                self._secondary_hls = hls_info
                # found the one we really want
                if hls_info.size == self._stream_quality.value:
                    break

        return self._secondary_hls  # type: ignore

    @staticmethod
    def _get_custom_hls_infos(
        custom_infos,
    ) -> List[XMHLSInfo]:

        custom_hls_infos: List[XMHLSInfo] = [
            XMHLSInfo.from_dict(info) for info in custom_infos
        ]

        return custom_hls_infos

    @staticmethod
    def _get_markers(marker_lists) -> Tuple[List[XMEpisodeMarker], List[XMCutMarker]]:
        episode_markers: List[XMEpisodeMarker] = []
        cut_markers: List[XMCutMarker] = []

        for marker_list in marker_lists:
            # not including future-episodes as they are missing metadata
            if marker_list["layer"] == "episode":
                episode_markers = XMLiveChannel._get_episodes(marker_list["markers"])
            elif marker_list["layer"] == "cut":
                cut_markers = XMLiveChannel._get_cuts(marker_list["markers"])

        return episode_markers, cut_markers

    @staticmethod
    def _get_episodes(markers) -> List[XMEpisodeMarker]:

        episode_markers: List[XMEpisodeMarker] = [
            XMEpisodeMarker.from_dict(marker) for marker in markers
        ]

        return XMLiveChannel.sort_markers(episode_markers)  # type: ignore

    @staticmethod
    def _get_cuts(markers) -> List[XMCutMarker]:

        cut_markers: List[XMCutMarker] = [
            XMCutMarker.from_dict(marker) for marker in markers if "cut" in marker
        ]

        return XMLiveChannel.sort_markers(cut_markers)  # type: ignore

    @property
    def song_cuts(self) -> List[XMCutMarker]:
        """Returns a list of all `XMCut` objects that are for songs"""

        if self._song_cuts is not None:
            return self._song_cuts

        self._song_cuts = [
            cut for cut in self.cut_markers if isinstance(cut.cut, XMSong)
        ]
        return self._song_cuts

    @staticmethod
    def sort_markers(markers: List[XMMarker]) -> List[XMMarker]:
        """Sorts a list of `XMMarker` objects"""
        return sorted(markers, key=lambda x: x.time)

    def _latest_marker(
        self, marker_attr: str, now: Optional[datetime] = None
    ) -> Union[XMMarker, None]:
        """Returns the latest `XMMarker` based on type relative to now"""

        markers: Optional[List[XMMarker]] = getattr(self, marker_attr)
        if markers is None:
            return None

        if now is None:
            now = datetime.now(timezone.utc)

        now_sec = int(now.timestamp())
        latest = None
        for marker in markers:
            if now_sec <= marker.time_seconds:
                break
            latest = marker
        return latest

    def get_latest_episode(
        self, now: Optional[datetime] = None
    ) -> Union[XMEpisodeMarker, None]:
        """
        Returns the latest `XMEpisodeMarker` based
        on type relative to now

        Parameters
        ----------
        now : Optional[datetime]

        """
        return self._latest_marker("episode_markers", now)  # type: ignore

    def get_latest_cut(
        self, now: Optional[datetime] = None
    ) -> Union[XMCutMarker, None]:
        """
        Returns the latest `XMCutMarker` based
        on type relative to now

        Parameters
        ----------
        now : Optional[datetime]

        """
        return self._latest_marker("cut_markers", now)  # type: ignore

    def get_latest_song(
        self, now: Optional[datetime] = None
    ) -> Union[XMCutMarker, None]:
        """
        Returns the latest `XMCutMarker` that is a song based
        on type relative to now

        Parameters
        ----------
        now : Optional[datetime]

        """
        return self._latest_marker("song_cuts", now)  # type: ignore
