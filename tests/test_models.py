import base64
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List
from unittest.mock import patch

from sxm import (
    SXMClient,
    XMChannel,
    XMCut,
    XMCutMarker,
    XMEpisodeMarker,
    XMImage,
    XMLiveChannel,
    XMSong,
)
from sxm.models import EDGE_IMAGE_BASE

OCTANE_GUID = "0fed9647-cc82-24d7-526d-98762e8a52cd"
TURBO_GUID = "f936a498-89c7-bc15-f158-19a015db0683"
# a moment while the newest cut in the live update sample is on air
ON_AIR = datetime(2026, 12, 17, 0, 45, tzinfo=timezone.utc)


def test_channel(sxm_client: SXMClient) -> None:
    """Test XMChannel fields parsed from the lineup."""

    channel = sxm_client.get_channel("octane")
    assert channel is not None
    assert channel.guid == OCTANE_GUID
    assert channel.id == "octane"
    assert channel.name == "Octane"
    assert channel.short_description == "New hard rock (explicit)"
    assert channel.medium_description == (
        "High-powered new hard rock that's loud, uncensored and connected to "
        "the people who love it! (explicit)"
    )
    assert channel.is_available is True
    assert channel.is_favorite is False
    assert channel.is_mature is True
    assert channel.is_xtra is False
    assert channel.channel_number == 37
    assert channel.genre == "Rock"


def test_channels(sxm_client: SXMClient) -> None:
    """Test SXMClient.channels keyed by guid and ordered by channel number."""

    channels = sxm_client.channels

    assert len(channels) == 7

    # the lineup is a dict keyed by channel guid, ordered by channel number
    assert [channel.channel_number for channel in channels.values()] == [
        2,
        37,
        41,
        100,
        173,
        1044,
        1049,
    ]
    channel = channels["194adbca-34d6-cb94-b153-3488ee563308"]
    assert channel.id == "siriusxm-hits-1"
    assert channel.name == "SiriusXM Hits 1"
    assert channel.short_description == "Pop hits, now to next"
    assert channel.medium_description == (
        "Today's pop hits, now to next, with The Morning Mash Up, Mack & Jen "
        "middays, Brady afternoons, and Mikey Piff evenings."
    )
    assert channel.is_available is True
    assert channel.is_favorite is False
    assert channel.is_mature is False
    assert channel.channel_number == 2
    assert channel.genre == "Pop"


def test_normalized_names(sxm_client: SXMClient) -> None:
    """Test XMChannel.normalized_names listing every lookup form and caching it."""

    turbo = sxm_client.get_channel("siriusxm turbo")

    assert turbo is not None
    names = turbo.normalized_names

    assert "siriusxm turbo" in names
    assert "siriusxm-turbo" in names
    assert "turbo" in names
    assert "41" in names
    assert TURBO_GUID in names

    # computed once and cached
    assert turbo.normalized_names is names


def test_get_channel_name_variants(sxm_client: SXMClient) -> None:
    """Test SXMClient.get_channel resolving every lookup form to one channel."""

    # every normalized lookup form resolves to the same channel
    for lookup in (
        "siriusxm turbo",
        "SiriusXM Turbo",
        "siriusxm-turbo",
        "turbo",
        "TURBO",
        "41",
        TURBO_GUID,
    ):
        channel = sxm_client.get_channel(lookup)
        assert channel is not None, lookup
        assert channel.guid == TURBO_GUID


def test_live_channel(live_update_response: Dict[str, Any]) -> None:
    """Test XMLiveChannel.from_dict parsing the latest cut and its song."""

    channel = XMLiveChannel.from_dict(live_update_response)

    assert channel.guid == OCTANE_GUID

    with patch("sxm.models.datetime") as mock_time:
        mock_time.now.return_value = ON_AIR
        cut = channel.get_latest_cut()

    # the sample's latest cut is a song, so narrow it for the song fields
    assert cut is not None
    assert cut.guid == "9c3fbb83-c911-cd35-fa85-6e76218986f5"
    assert cut.time == datetime(2026, 12, 17, 0, 43, 58, 160000, tzinfo=timezone.utc)
    assert cut.time_seconds == 1797468238
    assert cut.duration == timedelta(seconds=268)
    song = cut.cut
    assert isinstance(song, XMSong)

    assert song.title == "Beautiful"
    assert len(song.artists) == 1
    assert song.artists[0].name == "Chad Gray"
    assert song.album is not None
    assert song.album.title == "Beautiful"
    # album art comes as an absolute image server url
    assert len(song.album.arts) == 1
    art = song.album.arts[0]
    assert art.url.startswith(EDGE_IMAGE_BASE)
    assert (art.name, art.width, art.height) == ("tile_aspect_1x1", 450, 450)


def test_live_channel_get_latest_song(live_update_response: Dict[str, Any]) -> None:
    """Test XMLiveChannel.get_latest_song across song and non-song cuts."""

    channel = XMLiveChannel.from_dict(live_update_response)

    assert len(channel.song_cuts) == 6

    with patch("sxm.models.datetime") as mock_time:
        mock_time.now.return_value = ON_AIR
        song = channel.get_latest_song()

    # the sample's latest cut is a song, so the song selector agrees with it
    assert song is not None
    assert song.cut.title == "Beautiful"
    assert song.cut.artists[0].name == "Chad Gray"

    # while a link plays, the song before it is still the latest song
    link = channel.cut_markers[-2]
    assert not isinstance(link.cut, XMSong)
    assert link.cut.title == "in the APP"
    assert [artist.name for artist in link.cut.artists] == ["Dad Rock"]
    during_link = channel.get_latest_song(now=link.time + timedelta(seconds=1))
    assert during_link is not None
    assert during_link.cut.title == "Too Bad"

    # a `now` before the first song returns nothing
    first = channel.song_cuts[0]
    assert channel.get_latest_song(now=first.time - timedelta(seconds=1)) is None


def test_live_channel_song_without_album_name(
    live_update_response: Dict[str, Any],
) -> None:
    """Test XMLiveChannel.from_dict on a song with art but no album name."""

    # a song SXM has no album name for still carries its art
    channel = XMLiveChannel.from_dict(live_update_response)

    unnamed = channel.song_cuts[0].cut
    assert isinstance(unnamed, XMSong)
    assert unnamed.title == "Coming Undone"
    assert unnamed.album is not None
    assert unnamed.album.title is None
    assert len(unnamed.album.arts) == 1


def test_live_channel_markers(live_update_response: Dict[str, Any]) -> None:
    """Test XMLiveChannel markers sorted by time and picked relative to now."""

    channel = XMLiveChannel.from_dict(live_update_response)

    assert len(channel.episode_markers) == 2
    assert len(channel.cut_markers) == 8
    assert all(isinstance(marker.cut, XMSong) for marker in channel.song_cuts)

    # markers are sorted oldest -> newest
    times = [marker.time for marker in channel.episode_markers]
    assert times == sorted(times)

    # latest marker is relative to the passed `now`
    assert channel.get_latest_episode(now=times[0] - timedelta(seconds=1)) is None
    assert (
        channel.get_latest_episode(now=times[1] - timedelta(seconds=1))
        is channel.episode_markers[0]
    )
    assert channel.get_latest_episode(now=ON_AIR) is channel.episode_markers[1]

    cut_times = [marker.time for marker in channel.cut_markers]
    assert cut_times == sorted(cut_times)
    assert channel.get_latest_cut(now=cut_times[-1]) is channel.cut_markers[-2]


def test_live_channel_episode(live_update_response: Dict[str, Any]) -> None:
    """Test XMLiveChannel.get_latest_episode returning the episode and its show."""

    channel = XMLiveChannel.from_dict(live_update_response)

    episode = channel.get_latest_episode(now=ON_AIR)
    assert episode is not None
    assert episode.guid == "15060103-2363-8c7c-6f05-892f5038939c"
    assert episode.time == datetime(2026, 12, 17, tzinfo=timezone.utc)
    assert episode.duration == timedelta(hours=5)
    assert episode.episode.guid == episode.guid
    assert episode.episode.title == "Octane with Jose Mangin"
    show = episode.episode.show
    assert show.guid == "6d94e735-19c7-4523-8103-45083eaca96d"
    assert show.title == "Octane with Jose Mangin"
    assert [(art.name, art.width, art.height) for art in show.arts] == [
        ("tile_aspect_16x9", 3840, 2160),
        ("tile_aspect_1x1", 1920, 1920),
    ]

    # an episode is named apart from its show
    earlier = channel.episode_markers[0].episode
    assert earlier.title == "Ninth Key, Imminence & More!"
    assert earlier.show.title == "Big Uns Countdown with Caity Babs"


def test_live_channel_skips_unusable_entries() -> None:
    """Test XMLiveChannel.from_dict leaving out unusable entries and art."""

    # entries without an id or a readable time cannot be placed on the
    # timeline, and art without a url or (for image server keys) a size
    # cannot be fetched; both are left out instead of breaking the rest
    channel = XMLiveChannel.from_dict(
        {
            "id": OCTANE_GUID,
            "episodes": [
                "not an episode",
                {"name": "No id", "startTimestamp": "2026-12-17T00:00:00Z"},
                {"id": "episode-1", "name": "No start"},
                {
                    "id": "episode-2",
                    "name": "Kept",
                    "startTimestamp": "2026-12-17T00:00:00Z",
                    "duration": 3600000,
                },
            ],
            "items": [
                {"id": "cut-1", "name": "No time"},
                {"id": "cut-2", "name": "Bad time", "timestamp": "yesterday"},
                {"name": "No id", "timestamp": "2026-12-17T00:40:00Z"},
                {
                    "id": "cut-3",
                    "name": "Kept",
                    # no offset reads as UTC
                    "timestamp": "2026-12-17T00:41:00",
                    "cutFlags": ["NAVIGABLE", "SONG"],
                    "images": {
                        "tile": {
                            "aspect_1x1": {
                                "preferredImage": {"url": "live/aa/key.jpeg"}
                            },
                            "aspect_2x1": {
                                "preferredImage": {"width": 10, "height": 5}
                            },
                            "aspect_4x3": {
                                "preferredImage": None,
                                "defaultImage": {
                                    "width": 400,
                                    "height": 300,
                                    "url": "https://images.test/full.jpeg",
                                },
                            },
                            "aspect_16x9": None,
                        }
                    },
                },
            ],
        }
    )

    assert [marker.guid for marker in channel.episode_markers] == ["episode-2"]
    assert channel.episode_markers[0].duration == timedelta(hours=1)
    # an episode without a show name goes by its own
    assert channel.episode_markers[0].episode.show.title == "Kept"
    assert channel.episode_markers[0].episode.show.guid == ""
    assert [marker.guid for marker in channel.cut_markers] == ["cut-3"]
    cut = channel.cut_markers[0]
    assert cut.time == datetime(2026, 12, 17, 0, 41, tzinfo=timezone.utc)
    # a cut SXM gives no length for has none
    assert cut.duration == timedelta(0)
    assert cut.cut.artists == []
    assert isinstance(cut.cut, XMSong)
    assert cut.cut.album is not None
    assert [art.url for art in cut.cut.album.arts] == ["https://images.test/full.jpeg"]


def test_live_channel_without_timeline() -> None:
    """Test XMLiveChannel.from_dict without a usable timeline."""

    # live channel data can come with either list missing or malformed
    channel = XMLiveChannel.from_dict({"id": OCTANE_GUID, "items": "nothing"})

    assert channel.episode_markers == []
    assert channel.cut_markers == []
    assert channel.song_cuts == []
    assert channel.get_latest_cut() is None
    assert channel.get_latest_episode() is None


def test_channel_ip_only(sxm_client: SXMClient) -> None:
    """Test XMChannel.ip_only on satellite, internet-only and XTRA channels."""

    # satellite channels say they are on both, internet-only ones do not
    octane = sxm_client.get_channel("octane")
    assert octane is not None
    assert octane.ip_only is False
    whsq = sxm_client.get_channel("whsq new york")
    assert whsq is not None
    assert whsq.ip_only is True

    # XTRA channels do not say either way and are never on satellite
    nitro = sxm_client.get_channel("nitro")
    assert nitro is not None
    assert nitro.is_xtra is True
    assert nitro.ip_only is True


def test_channel_details(sxm_client: SXMClient) -> None:
    """Test XMChannel pretty_name, images and genre."""

    channel = sxm_client.get_channel("octane")

    assert channel is not None
    assert channel.pretty_name == "#37 Octane"
    # one image per kind and shape, however many variants SXM lists
    assert len(channel.images) == 17
    assert len({image.name for image in channel.images}) == 17
    logo = next(image for image in channel.images if image.name == "logo_aspect_1x1")
    assert (logo.width, logo.height) == (720, 720)
    assert logo.url.startswith(EDGE_IMAGE_BASE)

    # some channels come without a genre
    howard = sxm_client.get_channel("howard 100")
    assert howard is not None
    assert howard.genre is None


def test_channel_flags(channels_response: List[dict]) -> None:
    """Test XMChannel.from_dict reading is_available and is_favorite."""

    raw = channels_response[0]
    channel = XMChannel.from_dict(raw)
    assert channel.is_available is True
    assert channel.is_favorite is False

    # SXM flags the channels an account cannot play
    raw["decorations"]["unentitled"] = True
    assert XMChannel.from_dict(raw).is_available is False

    # the library view says when each of its channels was saved to it
    raw["decorations"]["addedTimeToLibrary"] = "2026-12-01T00:00:00.000Z"
    assert XMChannel.from_dict(raw).is_favorite is True


def test_channel_missing_optional_fields() -> None:
    """Test XMChannel.from_dict without the optional fields."""

    channel = XMChannel.from_dict(
        {
            "entity": {
                "id": "guid-1",
                "type": "channel-linear",
                "texts": {"title": {"default": "Bare Channel"}},
            }
        }
    )

    assert channel.guid == "guid-1"
    # a channel without a slug goes by its name
    assert channel.id == "Bare Channel"
    assert channel.short_description == ""
    assert channel.medium_description == ""
    assert channel.is_available is True
    assert channel.is_mature is False
    assert channel.channel_number == 0
    assert channel.images == []
    assert channel.genre is None
    assert channel.pretty_name == "#0 Bare Channel"


def test_get_channel_miss(sxm_client: SXMClient) -> None:
    """Test SXMClient.get_channel returning None for an unknown channel."""

    assert sxm_client.get_channel("does-not-exist") is None


def test_get_channel_by_id_case_insensitive(sxm_client: SXMClient) -> None:
    """Test SXMClient.get_channel matching an id in any case."""

    channel = sxm_client.get_channel("OCTANE")
    assert channel is not None
    assert channel.id == "octane"
    channel = sxm_client.get_channel("Octane")
    assert channel is not None
    assert channel.id == "octane"


def test_get_channel_by_guid(sxm_client: SXMClient) -> None:
    """Test SXMClient.get_channel by guid in lower and upper case."""

    channel = sxm_client.get_channel(OCTANE_GUID)
    assert channel is not None
    assert channel.id == "octane"

    upper = sxm_client.get_channel(OCTANE_GUID.upper())
    assert upper is not None
    assert upper.id == "octane"


def test_get_channel_by_number(sxm_client: SXMClient) -> None:
    """Test SXMClient.get_channel by channel number."""

    # players tune channels by their number (37 = Octane)
    channel = sxm_client.get_channel("37")
    assert channel is not None
    assert channel.id == "octane"
    assert channel.channel_number == 37


def test_episode_marker_from_dict() -> None:
    """Test XMEpisodeMarker.from_dict."""

    marker = XMEpisodeMarker.from_dict(
        {
            "id": "ep-guid",
            "name": "Episode",
            "startTimestamp": "2021-07-14T16:00:00Z",
            "duration": 3600000,
            "showId": "show-guid",
            "showName": "Show",
            "showImages": {
                "tile": {
                    "aspect_1x1": {
                        "preferredImage": {"url": "https://img.example/1"},
                        "defaultImage": {"url": "https://img.example/2"},
                    }
                }
            },
        }
    )

    assert marker.guid == "ep-guid"
    assert marker.time == datetime(2021, 7, 14, 16, tzinfo=timezone.utc)
    assert marker.time_seconds == 1626278400
    assert marker.duration == timedelta(hours=1)
    assert marker.episode.guid == "ep-guid"
    assert marker.episode.title == "Episode"
    assert marker.episode.show.guid == "show-guid"
    assert marker.episode.show.title == "Show"
    # the preferred image is the one kept
    assert [art.url for art in marker.episode.show.arts] == ["https://img.example/1"]


def test_cut_marker_non_song_cut() -> None:
    """Test XMCutMarker.from_dict with a cut that is not a song."""

    marker = XMCutMarker.from_dict(
        {
            "id": "guid-1",
            "name": "Host Banter",
            "artistName": "Octane",
            "albumName": "Not an album",
            "timestamp": "2021-07-14T16:00:00.500Z",
            "duration": 60000,
            "cutFlags": ["INTERSTITIAL"],
        }
    )

    assert marker.guid == "guid-1"
    assert marker.time == datetime(2021, 7, 14, 16, 0, 0, 500000, tzinfo=timezone.utc)
    assert marker.time_seconds == 1626278400
    assert marker.duration == timedelta(minutes=1)
    assert isinstance(marker.cut, XMCut)
    assert not isinstance(marker.cut, XMSong)
    assert marker.cut.title == "Host Banter"
    assert marker.cut.artists[0].name == "Octane"


def test_song_cut_album() -> None:
    """Test XMCutMarker.from_dict on a song with and without an album name."""

    raw = {
        "id": "guid-1",
        "name": "Song",
        "artistName": "Artist",
        "albumName": "Album",
        "timestamp": "2021-07-14T16:00:00Z",
        "duration": 60000,
        "cutFlags": ["NAVIGABLE", "SONG"],
    }

    marker = XMCutMarker.from_dict(raw)
    assert isinstance(marker.cut, XMSong)
    assert marker.cut.album is not None
    assert marker.cut.album.title == "Album"
    assert marker.cut.album.arts == []

    # a song with neither an album name nor art has no album
    del raw["albumName"]
    bare = XMCutMarker.from_dict(raw)
    assert isinstance(bare.cut, XMSong)
    assert bare.cut.album is None


def test_images() -> None:
    """Test XMImage.from_images with relative keys and full urls."""

    images = XMImage.from_images(
        {
            "logo": {
                # the catalog's spelling of the variants, with a relative key
                "aspect_1x1": {
                    "default": {"url": "if/aa/default.jpeg", "width": 2, "height": 2},
                    "preferred": {
                        "url": "if/aa/preferred.jpeg",
                        "width": 720,
                        "height": 720,
                    },
                },
                # live channel data's spelling, with only a default
                "aspect_5x4": {
                    "defaultImage": {
                        "url": "https://images.test/logo.jpeg",
                        "width": 900,
                        "height": 720,
                    },
                    "extraImages": None,
                },
            },
            "tile": None,
        }
    )

    assert [(image.name, image.width, image.height) for image in images] == [
        ("logo_aspect_1x1", 720, 720),
        ("logo_aspect_5x4", 900, 720),
    ]
    # the image server wants a key wrapped up with the size to render it at
    assert images[0].url.startswith(EDGE_IMAGE_BASE)
    request = json.loads(base64.b64decode(images[0].url[len(EDGE_IMAGE_BASE) :]))
    assert request == {
        "key": "if/aa/preferred.jpeg",
        "edits": [
            {"resize": {"width": 720, "height": 720}},
            {"format": {"type": "jpeg"}},
        ],
    }
    # a full url is used as it comes
    assert images[1].url == "https://images.test/logo.jpeg"

    assert XMImage.from_images(None) == []
