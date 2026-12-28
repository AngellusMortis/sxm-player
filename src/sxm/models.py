"""Define the pydantic models for SXM API payloads."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, PrivateAttr
from typing_extensions import override  # noqa: UP035  # typing.override is 3.12+, floor is 3.11

from sxm.utils import parse_time, parse_timestamp

__all__ = [
    "ChannelSort",
    "ChannelType",
    "MusicChannelType",
    "QualitySize",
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
]


# server behind the image keys in SXM's payloads
EDGE_IMAGE_BASE = "https://imgsrv-sxm-prod-device.streaming.siriusxm.com/"


def _image_url(key: str, width: int, height: int) -> str:
    """
    Build an absolute url for a relative image key.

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


def _marker_fields(data: dict[str, Any], time_key: str) -> dict[str, Any]:
    """Read the fields every marker shares out of a timeline entry."""
    time = parse_time(data[time_key])
    return {
        "guid": data["id"],
        "time": time,
        "time_seconds": int(time.timestamp()),
        # SXM sends durations in milliseconds
        "duration": timedelta(milliseconds=data.get("duration") or 0),
    }


def _timeline_entries(entries: object, time_key: str) -> list[dict[str, Any]]:
    """
    Pick the timeline entries a marker can be made from.

    an entry without an id or a readable time cannot be placed on the
    timeline, so it is left out instead of breaking the rest
    """
    if not isinstance(entries, list):
        return []
    return [
        entry
        for entry in entries
        if isinstance(entry, dict)
        and entry.get("id")
        and parse_timestamp(entry.get(time_key)) is not None
    ]


class QualitySize(StrEnum):
    """Enumerate the stream quality sizes SXM offers."""

    SMALL_64k = "SMALL"
    MEDIUM_128k = "MEDIUM"
    LARGE_256k = "LARGE"


class ChannelSort(StrEnum):
    """Lineup sort orders accepted by the SXM browse API."""

    ALPHABETICAL = "ALPHABETICAL_ASC"
    CHANNEL_NUMBER = "CHANNEL_NUMBER_ASC"
    RECENTLY_PLAYED = "RECENTLY_PLAYED"


class ChannelType(StrEnum):
    """Top-level lineup filters, mirroring the player's filter bar."""

    ALL = "all"
    MUSIC = "music"
    TALK = "talk"
    SPORTS = "sports"
    IN_LIBRARY = "in-library"


class MusicChannelType(StrEnum):
    """Music genre filters; values are `music--<id>` browse filter ids."""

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


class TalkChannelType(StrEnum):
    """Talk genre filters; values are `talk--<id>` browse filter ids."""

    HOWARD_STERN = "talk--howard-stern"
    NEWS_AND_POLITICS = "talk--news-and-politics"
    TALK_AND_ENTERTAINMENT = "talk--talk-and-entertainment"
    COMEDY = "talk--comedy"
    BUSINESS = "talk--business"
    RELIGION_AND_SPIRITUALITY = "talk--religion-and-spirituality"
    CANADA_AND_MORE = "talk--canada-and-more"


class SportsChannelType(StrEnum):
    """Sports genre filters; values are `sports--<id>` browse filter ids."""

    SPORTS_TALK = "sports--sports-talk"
    NFL_GAMES = "sports--nfl-games"
    MLB_GAMES = "sports--mlb-games"
    NBA_GAMES = "sports--nba-games"
    NHL_GAMES = "sports--nhl-games"
    COLLEGE_GAMES = "sports--college-games"
    LOCAL_SPORTS_TALK = "sports--local-sports-talk"
    MOTOR_SPORTS = "sports--motor-sports"
    SPORTS_EN_ESPANOL = "sports--sports-en-espanol"


class XMImage(BaseModel):
    # what the image is and its shape, such as `logo_aspect_1x1`
    """Model an SXM image asset."""

    name: str
    url: str
    width: int | None = None
    height: int | None = None

    @staticmethod
    def from_images(data: dict[str, Any] | None) -> list[XMImage]:
        """
        Read an SXM image set into one `XMImage` per kind and aspect.

        the catalog spells an aspect's variants `preferred`/`default` and
        live channel data `preferredImage`/`defaultImage`; the preferred
        one is used when there is one
        """
        images: list[XMImage] = []

        for kind, aspects in (data or {}).items():
            for aspect, variants in (aspects or {}).items():
                if not variants:
                    continue
                image = (
                    variants.get("preferred")
                    or variants.get("preferredImage")
                    or variants.get("default")
                    or variants.get("defaultImage")
                )
                if not image or not image.get("url"):
                    continue

                url = image["url"]
                if not url.startswith("http"):
                    # the image server only serves a key along with a resize
                    if not image.get("width") or not image.get("height"):
                        continue
                    url = _image_url(url, image["width"], image["height"])
                images.append(
                    XMImage(
                        name=f"{kind}_{aspect}",
                        url=url,
                        width=image.get("width"),
                        height=image.get("height"),
                    )
                )

        return images


class XMMarker(BaseModel):
    """Model an SXM marker."""

    guid: str
    time: datetime
    time_seconds: int
    duration: timedelta


class XMShow(BaseModel):
    """Model an SXM show."""

    guid: str
    title: str
    arts: list[XMImage]
    # ... plus many unused

    @staticmethod
    def from_dict(data: dict[str, Any]) -> XMShow:
        """Read the show out of a timeline episode, which carries it inline."""
        return XMShow(
            guid=data.get("showId") or "",
            # an episode without a show name goes by its own
            title=data.get("showName") or data.get("name") or "",
            arts=XMImage.from_images(data.get("showImages")),
        )


class XMEpisode(BaseModel):
    """Model an SXM episode."""

    guid: str
    title: str
    show: XMShow
    # ... plus many unused

    @staticmethod
    def from_dict(data: dict[str, Any]) -> XMEpisode:
        """Build an episode from a raw API payload."""
        return XMEpisode(
            guid=data["id"],
            title=data.get("name") or "",
            show=XMShow.from_dict(data),
        )


class XMEpisodeMarker(XMMarker):
    """Model an SXM episode marker."""

    episode: XMEpisode

    @staticmethod
    def from_dict(data: dict[str, Any]) -> XMEpisodeMarker:
        """Build an episode marker from a raw API payload."""
        return XMEpisodeMarker(
            episode=XMEpisode.from_dict(data),
            **_marker_fields(data, "startTimestamp"),
        )


class XMArtist(BaseModel):
    """Model an SXM artist."""

    name: str


class XMAlbum(BaseModel):
    """Model an SXM album."""

    title: str | None = None
    arts: list[XMImage]

    @staticmethod
    def from_dict(data: dict[str, Any]) -> XMAlbum:
        """Read the album out of a timeline item, whose images are its art."""
        return XMAlbum(
            title=data.get("albumName"),
            arts=XMImage.from_images(data.get("images")),
        )


class XMCut(BaseModel):
    """Model an SXM cut."""

    title: str
    artists: list[XMArtist]

    @staticmethod
    def from_dict(data: dict[str, Any]) -> XMCut:
        """Build a cut from a raw API payload."""
        artists: list[XMArtist] = []
        if data.get("artistName"):
            artists.append(XMArtist(name=data["artistName"]))

        return XMCut(title=data.get("name") or "", artists=artists)


class XMSong(XMCut):
    """Model an SXM song."""

    album: XMAlbum | None = None

    @override
    @staticmethod
    def from_dict(data: dict[str, Any]) -> XMSong:
        cut = XMCut.from_dict(data)
        album = XMAlbum.from_dict(data)

        return XMSong(
            title=cut.title,
            artists=cut.artists,
            album=album if album.title is not None or album.arts else None,
        )


class XMCutMarker(XMMarker):
    """Model an SXM cut marker."""

    cut: XMCut

    @staticmethod
    def from_dict(data: dict[str, Any]) -> XMCutMarker:
        """Build a cut marker from a raw API payload."""
        if "SONG" in (data.get("cutFlags") or []):
            cut: XMCut = XMSong.from_dict(data)
        else:
            # links, ads and station ids
            cut = XMCut.from_dict(data)

        return XMCutMarker(cut=cut, **_marker_fields(data, "timestamp"))


class XMChannel(BaseModel):
    """See `tests/sample_data/channels.json` for samples."""

    guid: str
    # the name SXM uses for the channel in urls, such as `octane`
    id: str
    name: str
    short_description: str
    medium_description: str
    is_available: bool
    is_favorite: bool
    is_mature: bool
    # internet-only channel with no satellite broadcast
    ip_only: bool
    channel_number: int
    images: list[XMImage]
    genre: str | None = None
    # streaming-only shuffle channel (XTRA), plays curated clips
    # instead of a live broadcast; playback uses the tune/peek flow
    is_xtra: bool = False
    # ... plus many unused

    _normalized_names: tuple[str, ...] | None = PrivateAttr(None)

    @staticmethod
    def from_dict(data: dict[str, Any]) -> XMChannel:
        """Build a channel from a raw API payload."""
        entity = data["entity"]
        decorations = data.get("decorations", {})
        texts = entity.get("texts", {})

        title = texts.get("title", {}).get("default", "")
        description = texts.get("description", {}) or {}

        return XMChannel(
            guid=entity.get("id", ""),
            id=texts.get("slug", {}).get("default") or title,
            name=title,
            short_description=(
                description.get("short") or description.get("default") or ""
            ),
            medium_description=(
                description.get("medium") or description.get("default") or ""
            ),
            is_available=not decorations.get("unentitled", False),
            # only set on channels listed with the in-library filter
            is_favorite="addedTimeToLibrary" in decorations,
            is_mature=decorations.get("mature", False),
            # XTRA channels do not say, and never have a satellite feed
            ip_only=decorations.get("connectivity") != "ip-and-sat",
            channel_number=decorations.get("channelNumber", 0),
            images=XMImage.from_images(entity.get("images")),
            genre=decorations.get("genre"),
            is_xtra=entity.get("type") == "channel-xtra",
        )

    @property
    def pretty_name(self) -> str:
        """Returns a formated version of channel number + channel name."""
        return f"#{self.channel_number} {self.name}"

    @property
    def normalized_names(self) -> tuple[str, ...]:
        """
        Returns every lowercase lookup value `get_channel` can match.

        against for this channel: name, id, guid, channel number, the
        name with spaces replaced by dashes, and the name with
        `siriusxm` stripped out.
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
    """See `tests/sample_data/live_update.json` for sample."""

    guid: str
    episode_markers: list[XMEpisodeMarker]
    cut_markers: list[XMCutMarker]
    # ... plus many unused

    _song_cuts: list[XMCutMarker] | None = PrivateAttr(None)

    @staticmethod
    def from_dict(
        data: dict[str, Any],
    ) -> XMLiveChannel:
        """Build a channel from a raw API payload."""
        return XMLiveChannel(
            guid=data["id"],
            episode_markers=XMLiveChannel._get_episodes(data.get("episodes")),
            cut_markers=XMLiveChannel._get_cuts(data.get("items")),
        )

    @staticmethod
    def _get_episodes(episodes: object) -> list[XMEpisodeMarker]:

        episode_markers: list[XMEpisodeMarker] = [
            XMEpisodeMarker.from_dict(episode)
            for episode in _timeline_entries(episodes, "startTimestamp")
        ]

        return XMLiveChannel.sort_markers(episode_markers)  # type: ignore[ty:invalid-argument-type, ty:invalid-explicit-return]

    @staticmethod
    def _get_cuts(items: object) -> list[XMCutMarker]:

        cut_markers: list[XMCutMarker] = [
            XMCutMarker.from_dict(item)
            for item in _timeline_entries(items, "timestamp")
        ]

        return XMLiveChannel.sort_markers(cut_markers)  # type: ignore[ty:invalid-argument-type, ty:invalid-explicit-return]

    @property
    def song_cuts(self) -> list[XMCutMarker]:
        """Returns a list of all `XMCut` objects that are for songs."""
        if self._song_cuts is not None:
            return self._song_cuts

        self._song_cuts = [
            cut for cut in self.cut_markers if isinstance(cut.cut, XMSong)
        ]
        return self._song_cuts

    @staticmethod
    def sort_markers(markers: list[XMMarker]) -> list[XMMarker]:
        """Sorts a list of `XMMarker` objects."""
        return sorted(markers, key=lambda x: x.time)

    def _latest_marker(
        self, marker_attr: str, now: datetime | None = None
    ) -> XMMarker | None:
        """Return the latest `XMMarker` based on type relative to now."""
        markers: list[XMMarker] | None = getattr(self, marker_attr)  # type: ignore[ty:unsound-assignment]  # getattr returns Any
        if markers is None:
            return None

        if now is None:
            now = datetime.now(UTC)

        now_sec = int(now.timestamp())
        latest = None
        for marker in markers:
            if now_sec <= marker.time_seconds:
                break
            latest = marker
        return latest

    def get_latest_episode(self, now: datetime | None = None) -> XMEpisodeMarker | None:
        """
        Return the latest `XMEpisodeMarker` based.

        on type relative to now.

        Parameters
        ----------
        now : Optional[datetime]
            Reference time to search relative to, or None for now.

        """
        return self._latest_marker("episode_markers", now)  # type: ignore[ty:invalid-explicit-return]

    def get_latest_cut(self, now: datetime | None = None) -> XMCutMarker | None:
        """
        Return the latest `XMCutMarker` based.

        on type relative to now.

        Parameters
        ----------
        now : Optional[datetime]
            Reference time to search relative to, or None for now.

        """
        return self._latest_marker("cut_markers", now)  # type: ignore[ty:invalid-explicit-return]

    def get_latest_song(self, now: datetime | None = None) -> XMCutMarker | None:
        """
        Return the latest `XMCutMarker` that is a song based.

        on type relative to now.

        Parameters
        ----------
        now : Optional[datetime]
            Reference time to search relative to, or None for now.

        """
        return self._latest_marker("song_cuts", now)  # type: ignore[ty:invalid-explicit-return]
