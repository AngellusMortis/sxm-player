from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from sxm import (
    QualitySize,
    XMArt,
    XMCategory,
    XMChannel,
    XMCut,
    XMCutMarker,
    XMEpisodeMarker,
    XMHLSInfo,
    XMLiveChannel,
    XMMarker,
    XMSong,
)


def test_channel(sxm_client):
    channel = sxm_client.get_channel("octane")
    assert channel.guid == "0fed9647-cc82-24d7-526d-98762e8a52cd"
    assert channel.id == "octane"
    assert channel.streaming_name == "Cutting Edge Of New Hard Rock"
    assert channel.sort_order == 410
    assert channel.short_description == "Cutting Edge Of New Hard Rock"
    assert channel.medium_description == (
        "The cutting edge of new hard rock, featuring the next generation of "
        "headbangers destined to be headliners."
    )
    assert channel.url == "https://player.siriusxm.com/live/Octane"
    assert channel.is_available is True
    assert channel.is_favorite is False
    assert channel.is_mature is False
    assert channel.channel_number == 37


def test_channels(sxm_client):
    channels = sxm_client.channels

    assert len(channels) == 363

    # the lineup is a dict keyed by channel guid; siriushits1 is the
    # lowest channel number in the sample data, so it sorts first
    channel = channels["194adbca-34d6-cb94-b153-3488ee563308"]
    assert channel.id == "siriushits1"
    assert channel.streaming_name == "Today's Pop Hits"
    assert channel.sort_order == 10
    assert channel.short_description == "Today's Pop Hits"
    assert channel.medium_description == (
        "The Most Hit-Music, featuring The Morning Mash Up, Hits 1 in Hollywood, "
        "The Weekend Countdown and Hit-Bound."
    )
    assert channel.url == "https://player.siriusxm.com/live/SiriusXMHits1"
    assert channel.is_available is True
    assert channel.is_favorite is False
    assert channel.is_mature is False
    assert channel.channel_number == 2


def test_normalized_names(sxm_client):
    turbo = sxm_client.get_channel("siriusxm turbo")

    names = turbo.normalized_names

    assert "siriusxm turbo" in names
    assert "siriusxm-turbo" in names
    assert "turbo" in names
    assert "9413" in names
    assert "41" in names
    assert "f936a498-89c7-bc15-f158-19a015db0683" in names

    # computed once and cached
    assert turbo.normalized_names is names


def test_get_channel_name_variants(sxm_client):
    # every normalized lookup form resolves to the same channel
    for lookup in (
        "siriusxm turbo",
        "siriusxm-turbo",
        "turbo",
        "TURBO",
        "9413",
        "41",
        "f936a498-89c7-bc15-f158-19a015db0683",
    ):
        channel = sxm_client.get_channel(lookup)
        assert channel is not None, lookup
        assert channel.id == "9413"


def test_live_channel(sxm_client):
    data = sxm_client.get_now_playing("octane")

    channel = XMLiveChannel.from_dict(data["moduleList"]["modules"][0])

    assert channel.id == "octane"

    with patch("sxm.models.datetime") as mock_time:
        mock_time.now.return_value = datetime(
            year=2021,
            month=8,
            day=26,
            hour=17,
            minute=40,
            second=40,
            tzinfo=timezone.utc,
        )
        cut = channel.get_latest_cut()

    # get_latest_cut's episode/cut marker lists are Optional; the sample's
    # latest marker is a Song, so narrow it to XMSong for the song fields
    assert cut is not None
    song = cut.cut
    assert isinstance(song, XMSong)

    assert song.title == "Ten Thousand Fists"
    assert song.cut_type == "Song"
    assert song.itunes_id is None
    assert song.album is not None
    assert song.album.title == "Ten Thousand Fists"
    assert len(song.artists) == 1
    assert song.artists[0].name == "Disturbed"


def test_live_channel_get_latest_song(sxm_client):
    data = sxm_client.get_now_playing("octane")
    channel = XMLiveChannel.from_dict(data["moduleList"]["modules"][0])

    assert channel.song_cuts

    with patch("sxm.models.datetime") as mock_time:
        mock_time.now.return_value = datetime(
            year=2021,
            month=8,
            day=26,
            hour=17,
            minute=40,
            second=40,
            tzinfo=timezone.utc,
        )
        song = channel.get_latest_song()

    # the sample's latest cut is a song, so the song selector agrees with it
    assert song is not None
    assert song.cut.title == "Ten Thousand Fists"
    assert song.cut.artists[0].name == "Disturbed"

    # a `now` before the first song returns nothing
    first = channel.song_cuts[0]
    assert channel.get_latest_song(now=first.time - timedelta(seconds=1)) is None


def test_channel_ip_only(xm_channels_response):
    # the fixture lineup marks every channel internet-only
    raw = xm_channels_response[0]

    channel = XMChannel.from_dict(raw)
    assert channel.ip_only is True

    # satellite channels carry an explicit false ...
    raw["ipOnly"] = False
    assert XMChannel.from_dict(raw).ip_only is False

    # ... or omit the key entirely
    del raw["ipOnly"]
    assert XMChannel.from_dict(raw).ip_only is False


def test_channel_details(sxm_client):
    channel = sxm_client.get_channel("octane")

    assert channel.pretty_name == "#37 Octane"
    assert len(channel.images) == 32
    image = channel.images[0]
    assert image.art_type == "IMAGE"
    assert image.url
    assert {c.name for c in channel.categories} == {
        "Rock",
        "New Music Discovery",
        "Today's Hits",
    }
    category = channel.categories[0]
    assert isinstance(category, XMCategory)
    assert category.guid
    assert category.key


def test_category_missing_optional_fields():
    category = XMCategory.from_dict({"categoryGuid": "g", "name": "Rock"})
    assert category.guid == "g"
    assert category.key is None
    assert category.order is None
    assert category.short_name is None


def test_get_channel_miss(sxm_client):
    assert sxm_client.get_channel("does-not-exist") is None


def test_get_channel_by_id_case_insensitive(sxm_client):
    assert sxm_client.get_channel("OCTANE").id == "octane"
    assert sxm_client.get_channel("Octane").id == "octane"


def test_get_channel_by_guid(sxm_client):
    channel = sxm_client.get_channel("0fed9647-cc82-24d7-526d-98762e8a52cd")
    assert channel is not None
    assert channel.id == "octane"

    upper = sxm_client.get_channel("0FED9647-CC82-24D7-526D-98762E8A52CD")
    assert upper is not None
    assert upper.id == "octane"


def test_get_channel_by_number(sxm_client):
    # players tune channels by siriusChannelNumber (37 = Octane)
    channel = sxm_client.get_channel("37")
    assert channel is not None
    assert channel.id == "octane"
    assert channel.channel_number == 37


def test_numeric_channel_id_lookup(sxm_client):
    # the lineup has purely numeric channelIds (e.g. 9319) that never
    # collide with any siriusChannelNumber, so a numeric id lookup still
    # finds that channel
    by_id = sxm_client.get_channel("9319")
    assert by_id is not None
    assert by_id.id == "9319"


def test_live_channel_hls_infos(sxm_client):
    data = sxm_client.get_now_playing("octane")
    channel = XMLiveChannel.from_dict(data["moduleList"]["modules"][0])

    assert channel.id == "octane"
    assert len(channel.hls_infos) == 6
    assert len(channel.custom_hls_infos) == 2

    # defaults to the LARGE quality stream
    assert channel.primary_hls.size == "LARGE"
    assert channel.primary_hls.url.startswith(
        "https://siriusxm-priprodlive.akamaized.net"
    )
    assert channel.secondary_hls.url.startswith(
        "https://siriusxm-secprodlive.akamaized.net"
    )

    # switching quality invalidates the cached selection and URL
    channel.set_stream_quality(QualitySize.SMALL_64k)
    assert channel.primary_hls.size == "SMALL"
    assert channel.primary_hls.url.endswith("small_v3.m3u8")

    # the secondary stream honors the quality selection too
    assert channel.secondary_hls.size == "SMALL"
    assert channel.secondary_hls.url.endswith("small_v3.m3u8")

    # custom roots swap into the URL template
    channel.set_hls_roots(
        "https://primary.example.com", "https://secondary.example.com"
    )
    assert channel.primary_hls.url.startswith("https://primary.example.com/")
    assert channel.secondary_hls.url.startswith("https://secondary.example.com/")


def test_live_channel_markers(sxm_client):
    data = sxm_client.get_now_playing("octane")
    channel = XMLiveChannel.from_dict(data["moduleList"]["modules"][0])

    assert len(channel.episode_markers) == 3
    # only markers that carry cut data become cut markers
    assert len(channel.cut_markers) == 9
    assert channel.song_cuts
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
    assert channel.get_latest_episode(now=times[2]) is channel.episode_markers[1]

    cut_times = [marker.time for marker in channel.cut_markers]
    assert channel.get_latest_cut(now=cut_times[-1]) is channel.cut_markers[-2]


def test_episode_marker_from_dict():
    marker = XMEpisodeMarker.from_dict(
        {
            "assetGUID": "guid-1",
            "time": 1626278400000,
            "duration": 3600,
            "episode": {
                "episodeGUID": "ep-guid",
                "mediumTitle": "Medium",
                "longTitle": "Long",
                "shortDescription": "short",
                "longDescription": "long",
                "show": {
                    "showGUID": "show-guid",
                    "mediumTitle": "Medium",
                    "longTitle": "Long",
                    "shortDescription": "short",
                    "longDescription": "long",
                    "creativeArts": [
                        {"type": "IMAGE", "url": "https://img.example/1"},
                        {"type": "NOT_IMAGE", "url": "https://img.example/2"},
                    ],
                },
            },
        }
    )

    assert marker.guid == "guid-1"
    assert marker.duration == timedelta(hours=1)
    assert marker.episode.guid == "ep-guid"
    assert marker.episode.show.guid == "show-guid"
    # non-IMAGE creative arts are filtered out
    assert len(marker.episode.show.arts) == 1
    assert marker.episode.show.arts[0].url == "https://img.example/1"


def test_cut_marker_non_song_cut():
    marker = XMCutMarker.from_dict(
        {
            "assetGUID": "guid-1",
            "time": 1626278400000,
            "duration": 60,
            "cut": {
                "title": "Host Banter",
                "cutContentType": "Talk",
                "artists": [{"name": "Octane"}],
            },
        }
    )

    assert isinstance(marker.cut, XMCut)
    assert not isinstance(marker.cut, XMSong)
    assert marker.cut.title == "Host Banter"
    assert marker.cut.artists[0].name == "Octane"


def test_song_cut_itunes_id():
    marker = XMCutMarker.from_dict(
        {
            "assetGUID": "guid-1",
            "time": 1626278400000,
            "duration": 60,
            "cut": {
                "title": "Song",
                "cutContentType": "Song",
                "artists": [{"name": "Artist"}],
                "album": {"title": "Album"},
                "externalIds": [
                    {"id": "Other", "value": "other-id"},
                    {"id": "iTunes", "value": "itunes-id"},
                ],
            },
        }
    )

    assert isinstance(marker.cut, XMSong)
    assert marker.cut.itunes_id == "itunes-id"
    assert marker.cut.album is not None
    assert marker.cut.album.title == "Album"


def test_hls_info_position():
    hls_info = XMHLSInfo.from_dict(
        {
            "name": "primary",
            "size": "LARGE",
            "url": "%Live_Primary_HLS%/AAC_Data/octane/large.m3u8",
            "position": {
                "timestamp": "2021-07-15T01:17:37.816+0000",
                "position": "0:00:00.000",
            },
        }
    )

    assert hls_info.position is not None
    assert hls_info.position.timestamp.year == 2021
    assert hls_info.position.position == "0:00:00.000"

    hls_no_position = XMHLSInfo.from_dict(
        {"name": "primary", "size": "LARGE", "url": "https://example.com/a.m3u8"}
    )
    assert hls_no_position.position is None


@pytest.mark.parametrize(
    ("token", "root"),
    [
        (
            "%Live_Primary_HLS%",
            "https://siriusxm-priprodlive.akamaized.net",
        ),
        (
            "%live_primary_hls%",
            "https://siriusxm-priprodlive.akamaized.net",
        ),
        (
            "%LIVE_Primary_HLS%",
            "https://siriusxm-priprodlive.akamaized.net",
        ),
        (
            "%Live_Secondary_HLS%",
            "https://siriusxm-secprodlive.akamaized.net",
        ),
        (
            "%live_secondary_hls%",
            "https://siriusxm-secprodlive.akamaized.net",
        ),
    ],
)
def test_hls_info_url_token_variants(token, root):
    # any casing of the token resolves to the matching root
    hls_info = XMHLSInfo.from_dict(
        {
            "name": "primary",
            "size": "LARGE",
            "url": f"{token}/AAC_Data/octane/large.m3u8",
        }
    )

    assert hls_info.url == f"{root}/AAC_Data/octane/large.m3u8"


def test_hls_info_url_root_follows_token_not_name():
    # a primary hls info carrying the secondary token resolves to the
    # secondary root
    hls_info = XMHLSInfo.from_dict(
        {
            "name": "primary",
            "size": "LARGE",
            "url": "%Live_Secondary_HLS%/AAC_Data/octane/large.m3u8",
        }
    )

    assert hls_info.url == (
        "https://siriusxm-secprodlive.akamaized.net/AAC_Data/octane/large.m3u8"
    )


def test_hls_info_url_slash_seam_and_custom_roots():
    hls_info = XMHLSInfo.from_dict(
        {
            "name": "primary",
            "size": "LARGE",
            "url": "%Live_Primary_HLS%//AAC_Data/octane/large.m3u8",
        }
    )

    assert hls_info.url == (
        "https://siriusxm-priprodlive.akamaized.net/AAC_Data/octane/large.m3u8"
    )

    # swapping roots invalidates the cached URL
    hls_info.set_hls_roots(
        "https://primary.example.com/", "https://secondary.example.com/"
    )
    assert hls_info.url == ("https://primary.example.com/AAC_Data/octane/large.m3u8")


def test_hls_info_url_prefix_preserved():
    hls_info = XMHLSInfo.from_dict(
        {
            "name": "primary",
            "size": "LARGE",
            "url": "https://proxy.example.com/%live_primary_hls%/large.m3u8",
        }
    )

    assert hls_info.url == (
        "https://proxy.example.com"
        "/https://siriusxm-priprodlive.akamaized.net/large.m3u8"
    )


def test_hls_info_url_absolute_passthrough():
    # URLs without a token are returned untouched
    hls_info = XMHLSInfo.from_dict(
        {"name": "primary", "size": "LARGE", "url": "https://example.com/a.m3u8"}
    )
    hls_info.set_hls_roots(
        "https://primary.example.com", "https://secondary.example.com"
    )

    assert hls_info.url == "https://example.com/a.m3u8"


def test_art():
    art = XMArt.from_dict(
        {"name": "Album Art", "url": "https://example.com/art.jpg", "type": "IMAGE"}
    )

    assert art.name == "Album Art"
    assert art.url == "https://example.com/art.jpg"
    assert art.art_type == "IMAGE"

    # `name` is the only optional field in the raw art dicts
    unnamed = XMArt.from_dict(
        {"url": "https://example.com/art.jpg", "type": "SHOW_LOGO"}
    )
    assert unnamed.name is None


def test_marker():
    marker = XMMarker.from_dict(
        {"assetGUID": "marker-guid", "time": 1609459200000, "duration": 30}
    )

    assert marker.guid == "marker-guid"
    assert marker.time == datetime(2021, 1, 1, tzinfo=timezone.utc)
    assert marker.time_seconds == 1609459200
    assert marker.duration == timedelta(seconds=30)
