"""Tests for on-demand shows and episodes: client modules and payloads."""

from __future__ import annotations

import asyncio
import base64
import json
import pathlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, NoReturn, cast

import httpx

from sxm import SXMClientAsync
from sxm.api import episode, shows
from sxm.api.episode import EpisodePlaybackState
from sxm.api.payloads import (
    episode_payload,
    show_detail_payload,
    show_payload,
)
from sxm.models import QualitySize, XMChannel

if TYPE_CHECKING:
    from collections.abc import Callable

    import pytest

SAMPLE_DIR = pathlib.Path(__file__).parent / "sample_data"


def sample_json(name: str) -> dict[str, Any]:
    """Load a sample JSON fixture by name."""
    return json.loads((SAMPLE_DIR / name).read_text())


def sample_text(name: str) -> str:
    """Load a sample text fixture by name."""
    return (SAMPLE_DIR / name).read_text()


class FakeSession:
    # minimal SXMSession stand-in: records every call and answers with
    # the response (or callable) the test wired in
    """Fake session recording requests for the shows tests."""

    def __init__(
        self,
        request_response: httpx.Response
        | Callable[[str, str, dict[str, Any] | None], httpx.Response]
        | None = None,
        get_response: httpx.Response | Callable[[str], httpx.Response] | None = None,
    ) -> None:
        self.request_response = request_response
        self.get_response = get_response
        self.calls = []

    async def request(
        self,
        method: str,
        path: str,
        json_body: dict[str, Any] | None = None,
        _max_attempts: int = 3,
    ) -> httpx.Response | None:
        """Record a request and return a canned response."""
        self.calls.append(("request", method, path, json_body))
        if callable(self.request_response):
            # `ty` cannot rule out a callable `httpx.Response` subclass
            return self.request_response(method, path, json_body)  # type: ignore[ty:invalid-explicit-return]
        return self.request_response

    async def get(
        self, url: str, _params: dict[str, Any] | None = None
    ) -> httpx.Response | None:
        """Record a GET and return a canned response."""
        self.calls.append(("get", url))
        if callable(self.get_response):
            # `ty` cannot rule out a callable `httpx.Response` subclass
            return self.get_response(url)  # type: ignore[ty:invalid-explicit-return]
        return self.get_response


def fake_session(
    request_response: httpx.Response
    | Callable[[str, str, dict[str, Any] | None], httpx.Response]
    | None = None,
    get_response: httpx.Response | Callable[[str], httpx.Response] | None = None,
) -> Any:  # noqa: ANN401
    # the SXM session helpers are annotated for SXMSession; Any lets the
    # stand-in flow through their signatures
    """Provide a fake session for the shows tests."""
    return FakeSession(request_response=request_response, get_response=get_response)


def first_item(search: dict[str, Any], entity_type: str) -> dict[str, Any]:
    """Return the first item of a canned response."""
    for set_ in search["container"]["sets"]:
        for item in set_.get("items") or []:
            if (item.get("entity") or {}).get("type") == entity_type:
                return item
    msg = f"no {entity_type} item in fixture"
    raise AssertionError(msg)


def epoch_ms(iso_stamp: str) -> int:
    """Return epoch milliseconds for a timestamp."""
    stamp = datetime.fromisoformat(iso_stamp)
    return int(stamp.astimezone(UTC).timestamp() * 1000)


# ----------------------------------------------------------------------
# payload builders
# ----------------------------------------------------------------------


def test_show_payload_maps_a_page_entity() -> None:
    """Test show_payload mapping a page entity."""
    page = sample_json("show_page.json")
    entity = page["page"]["entity"]

    payload = show_payload(entity)

    assert payload["guid"] == entity["id"]
    assert payload["title"] == entity["texts"]["title"]["default"]


def test_episode_payload_maps_a_search_item() -> None:
    """Test episode_payload mapping a search item."""
    search = sample_json("shows_search.json")
    item = first_item(search, "episode-audio")
    entity = item["entity"]
    decorations = item["decorations"]

    payload = episode_payload(item)

    assert payload["guid"] == entity["id"]
    assert payload["title"] == entity["texts"]["title"]["default"]
    assert payload["duration_ms"] == decorations["duration"]
    assert payload["aired_at_ms"] == epoch_ms(decorations["airDate"])


def test_episode_payload_prefers_tuned_metadata() -> None:
    """Test episode_payload preferring the tuned metadata."""
    page = sample_json("episode_page.json")
    tune = sample_json("episode_tune.json")
    entity = page["page"]["entity"]
    metadata = tune["streams"][0]["metadata"]["aod"]["episode"]

    payload = episode_payload({"entity": entity, "metadata": metadata})

    assert payload["guid"] == entity["id"]
    assert payload["title"] == metadata["name"]
    assert payload["show"] == metadata["showName"]
    assert payload["duration_ms"] == metadata["duration"]
    assert payload["aired_at_ms"] == epoch_ms(metadata["startTimestamp"])
    assert payload["expires_at_ms"] == epoch_ms(metadata["expiration"])


def test_show_detail_payload_embeds_episode_payloads() -> None:
    """Test show_detail_payload embedding the episode payloads."""
    page = sample_json("show_page.json")
    entity = page["page"]["entity"]
    items = shows.page_entities(page, "episode-audio")

    payload = show_detail_payload(entity, items)

    assert payload["guid"] == entity["id"]
    assert payload["episodes"] == [episode_payload(item) for item in items]


# ----------------------------------------------------------------------
# api.shows
# ----------------------------------------------------------------------


def test_search_posts_the_query_and_filters_episodes() -> None:
    """Test search posting the query and the episodes filter."""
    data = sample_json("shows_search.json")
    session = fake_session(request_response=httpx.Response(200, json=data))

    result = asyncio.run(shows.search(session, "howard"))

    assert result == data
    call = session.calls[-1]
    assert call[0] == "request"
    assert call[1] == "POST"
    assert call[2] == shows.SEARCH_PATH
    assert call[3]["searchString"] == "howard"
    assert "filter" not in call[3]

    asyncio.run(shows.search(session, "howard", episodes_only=True))

    assert session.calls[-1][3]["filter"] == {"one": {"filterId": "episodes"}}


def test_search_returns_none_on_failures() -> None:
    """Test search returning None on failures."""
    session = fake_session(request_response=httpx.Response(503))
    assert asyncio.run(shows.search(session, "x")) is None

    session = fake_session(request_response=None)
    assert asyncio.run(shows.search(session, "x")) is None

    session = fake_session(request_response=httpx.Response(200, content=b"{"))
    assert asyncio.run(shows.search(session, "x")) is None


def test_search_entities_filters_and_dedupes() -> None:
    """Test search_entities filtering by type and deduplicating."""
    data = {
        "container": {
            "sets": [
                {
                    "items": [
                        {"entity": {"type": "show", "id": "a"}},
                        {"entity": {"type": "show", "id": "a"}},
                        {"entity": {"type": "episode-audio", "id": "e1"}},
                        {"entity": {"type": "episode-linear", "id": "e2"}},
                    ]
                },
                {"items": [{"entity": {"type": "show", "id": "b"}}]},
            ]
        }
    }

    result = shows.search_entities(data, "show")

    assert [item["entity"]["id"] for item in result] == ["a", "b"]
    assert shows.search_entities(None, "show") == []


def test_page_entities_and_entity_read_the_page_shape() -> None:
    """Test page_entity and page_entities reading the page shape."""
    page = sample_json("show_page.json")

    entity = shows.page_entity(page)
    items = shows.page_entities(page, "episode-audio")

    assert entity == page["page"]["entity"]
    ids = [item["entity"]["id"] for item in items]
    assert ids
    assert len(ids) == len(set(ids))
    assert all(item["entity"]["type"] == "episode-audio" for item in items)
    assert shows.page_entity(None) is None
    assert shows.page_entities(None, "episode-audio") == []


def test_filter_items_by_channel_matches_upstream_titles(
    channels_response: list[dict[str, Any]],
) -> None:
    """Test filter_items_by_channel matching upstream channel titles."""
    channels = [XMChannel.from_dict(raw) for raw in channels_response]
    octane = next(channel for channel in channels if channel.id == "octane")
    turbo = next(channel for channel in channels if channel.channel_number == 41)
    search = sample_json("shows_search.json")

    show_items = shows.search_entities(search, "show")
    episode_items = shows.search_entities(search, "episode-audio")

    assert shows.filter_items_by_channel(show_items, octane) == show_items
    assert shows.filter_items_by_channel(episode_items, octane) == episode_items
    assert shows.filter_items_by_channel(show_items, turbo) == []
    assert shows.filter_items_by_channel(episode_items, turbo) == []


def test_filter_items_by_channel_matches_short_titles_and_numbers() -> None:
    """Test filter_items_by_channel matching short titles and channel numbers."""
    turbo = XMChannel(
        guid="turbo-guid",
        id="siriusxm-turbo",
        name="SiriusXM Turbo",
        short_description="",
        medium_description="",
        is_available=True,
        is_favorite=False,
        is_mature=False,
        ip_only=False,
        channel_number=41,
        images=[],
    )
    items = [
        {
            "entity": {"id": "by-number", "texts": {}},
            "decorations": {"channelNumber": 41},
        },
        {
            "entity": {"id": "by-canonical", "texts": {}},
            "decorations": {"channelNumberCanonical": 41},
        },
        {
            "entity": {
                "id": "by-short",
                "texts": {"related": {"channel": {"title": {"short": "Turbo"}}}},
            }
        },
        {
            "entity": {
                "id": "by-name",
                "texts": {
                    "related": {"channel": {"title": {"default": "siriusxm turbo"}}}
                },
            }
        },
        {
            "entity": {
                "id": "other-channel",
                "texts": {"related": {"channel": {"title": {"default": "Octane"}}}},
            },
            "decorations": {"channelNumber": 37},
        },
        {"entity": {"id": "no-channel", "texts": {}}},
    ]

    result = shows.filter_items_by_channel(items, turbo)

    assert [item["entity"]["id"] for item in result] == [
        "by-number",
        "by-canonical",
        "by-short",
        "by-name",
    ]


def test_get_pages_request_the_browse_path_with_query() -> None:
    """Test get_show_page and get_episode_page requesting their browse paths."""
    page = sample_json("show_page.json")
    session = fake_session(request_response=httpx.Response(200, json=page))

    result = asyncio.run(shows.get_show_page(session, "show-guid"))

    assert result == page
    call = session.calls[-1]
    assert call[1] == "GET"
    assert call[2].startswith(shows.SHOW_PAGE_PATH.format(guid="show-guid") + "?q=")

    asyncio.run(shows.get_episode_page(session, "episode-guid"))
    assert session.calls[-1][2].startswith(
        shows.EPISODE_PAGE_PATH.format(guid="episode-guid") + "?q="
    )


def test_get_page_returns_none_on_failures() -> None:
    """Test get_show_page and get_episode_page returning None on failures."""
    session = fake_session(request_response=httpx.Response(500))
    assert asyncio.run(shows.get_show_page(session, "x")) is None
    assert asyncio.run(shows.get_episode_page(session, "x")) is None


def _decode_view_query(path: str) -> dict[str, dict[str, Any]]:
    encoded = path.split("q=")[1][2:]
    encoded += "=" * (-len(encoded) % 4)
    return json.loads(base64.urlsafe_b64decode(encoded))


def _channel_item(entity_id: str, entity_type: str) -> dict[str, dict[str, str]]:
    return {"entity": {"id": entity_id, "type": entity_type}}


def _channel_set(
    set_id: str, items: list[dict[str, Any]], total: int
) -> dict[str, Any]:
    return {
        "id": set_id,
        "items": items,
        "pagination": {"offset": {"offset": 0, "limit": 30, "size": total}},
    }


def _channel_container(container_id: str, *sets: dict[str, Any]) -> dict[str, Any]:
    return {"id": container_id, "sets": list(sets)}


def test_channel_catalog_lists_matching_container_items() -> None:
    """Test get_channel_catalog listing the matching container's items."""
    page = {
        "page": {
            "containers": [
                _channel_container(
                    "episodes",
                    _channel_set("e", [_channel_item("e1", "episode-audio")], 1),
                ),
                _channel_container(
                    "shows",
                    _channel_set(
                        "s",
                        [
                            _channel_item("s1", "show"),
                            _channel_item("s2", "show"),
                            _channel_item("s1", "show"),
                        ],
                        3,
                    ),
                ),
            ]
        }
    }
    session = fake_session(request_response=httpx.Response(200, json=page))

    items = asyncio.run(
        shows.get_channel_catalog(session, "channel-linear", "guid", "show")
    )

    assert items is not None
    assert [item["entity"]["id"] for item in items] == ["s1", "s2"]
    assert len(session.calls) == 1
    assert session.calls[0][2].startswith(
        shows.CHANNEL_PAGE_PATH.format(channel_type="channel-linear", guid="guid")
        + "?q="
    )


def test_channel_catalog_paginates_partial_sets() -> None:
    """Test get_channel_catalog paginating partial sets."""
    # the channel page only carries the first slice of a set; the rest
    # comes from the container endpoint's set-keyed pagination
    page = {
        "page": {
            "containers": [
                _channel_container(
                    "episodes",
                    _channel_set("set-1", [_channel_item("e1", "episode-audio")], 2),
                )
            ]
        }
    }
    container = {
        "container": {
            "sets": [
                {
                    "id": "set-1",
                    "items": [_channel_item("e2", "episode-audio")],
                }
            ]
        }
    }

    def request_response(
        _method: str, path: str, _body: dict[str, Any] | None
    ) -> httpx.Response:
        if "/containers/" in path:
            return httpx.Response(200, json=container)
        return httpx.Response(200, json=page)

    session = fake_session(request_response=request_response)

    items = asyncio.run(
        shows.get_channel_catalog(session, "channel-linear", "guid", "episode-audio")
    )

    assert items is not None
    assert [item["entity"]["id"] for item in items] == ["e1", "e2"]
    assert len(session.calls) == 2
    assert session.calls[1][2].startswith(
        shows.CHANNEL_CONTAINER_PATH.format(
            channel_type="channel-linear", guid="guid", container_id="episodes"
        )
    )
    view_input = _decode_view_query(session.calls[1][2])
    offset = view_input["sets"]["set-1"]["pagination"]["offset"]
    assert offset["setItemsOffset"] == 1
    assert offset["setItemsLimit"] == shows.BROWSE_PAGE_SIZE


def test_channel_catalog_returns_empty_when_no_matching_container() -> None:
    """Test get_channel_catalog returning no items without a matching container."""
    page = {
        "page": {
            "containers": [
                _channel_container(
                    "related",
                    _channel_set("r", [_channel_item("c1", "channel-xtra")], 1),
                )
            ]
        }
    }
    session = fake_session(request_response=httpx.Response(200, json=page))

    assert (
        asyncio.run(shows.get_channel_catalog(session, "channel-xtra", "guid", "show"))
        == []
    )


def test_channel_catalog_returns_none_on_page_failures() -> None:
    """Test get_channel_catalog returning None on page failures."""
    session = fake_session(request_response=httpx.Response(503))
    assert (
        asyncio.run(
            shows.get_channel_catalog(session, "channel-linear", "guid", "show")
        )
        is None
    )

    session = fake_session(request_response=None)
    assert (
        asyncio.run(
            shows.get_channel_catalog(session, "channel-linear", "guid", "show")
        )
        is None
    )


def test_channel_catalog_returns_none_when_pagination_fails() -> None:
    """Test get_channel_catalog returning None when pagination fails."""
    page = {
        "page": {
            "containers": [
                _channel_container(
                    "shows", _channel_set("set-1", [_channel_item("s1", "show")], 5)
                )
            ]
        }
    }

    def request_response(
        _method: str, path: str, _body: dict[str, Any] | None
    ) -> httpx.Response:
        if "/containers/" in path:
            return httpx.Response(503)
        return httpx.Response(200, json=page)

    session = fake_session(request_response=request_response)
    assert (
        asyncio.run(
            shows.get_channel_catalog(session, "channel-linear", "guid", "show")
        )
        is None
    )


def test_tune_episode_posts_the_tune_body() -> None:
    """Test tune_episode posting the tune body."""
    tune = sample_json("episode_tune.json")
    session = fake_session(request_response=httpx.Response(200, json=tune))

    result = asyncio.run(shows.tune_episode(session, "ep-guid"))

    assert result == tune
    method, path, body = session.calls[-1][1:]
    assert method == "POST"
    assert path == "/playback/play/v1/tuneSource"
    assert body == {
        "id": "ep-guid",
        "type": "episode-audio",
        "manifestVariant": "FULL",
        "trackResumeSupported": False,
        "hlsVersion": "V3",
        "mtcVersion": "V2",
    }


def test_tune_episode_returns_none_on_failure() -> None:
    """Test tune_episode returning None on failure."""
    session = fake_session(request_response=httpx.Response(500))
    assert asyncio.run(shows.tune_episode(session, "x")) is None


# ----------------------------------------------------------------------
# api.episode
# ----------------------------------------------------------------------


def test_select_variant_matches_stream_quality() -> None:
    """Test _select_variant matching the stream quality."""
    master = sample_text("episode_master.m3u8")

    large = episode._select_variant(master, QualitySize.LARGE_256k)
    medium = episode._select_variant(master, QualitySize.MEDIUM_128k)
    small = episode._select_variant(master, QualitySize.SMALL_64k)
    assert large is not None
    assert "_256k_" in large
    assert medium is not None
    assert "_96k_" in medium
    assert small is not None
    assert "_64k_" in small


def test_select_variant_falls_back_to_first_variant() -> None:
    """Test _select_variant falling back to the first variant."""
    master = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nlow.m3u8\n"
    assert episode._select_variant(master, QualitySize.LARGE_256k) == "low.m3u8"


def test_ensure_tuned_stores_stream_url_expiry_and_metadata() -> None:
    """Test ensure_tuned storing the stream url, directory and metadata."""
    tune = sample_json("episode_tune.json")
    session = fake_session(request_response=httpx.Response(200, json=tune))
    state = EpisodePlaybackState()
    primary = tune["streams"][0]["urls"][0]

    metadata = asyncio.run(episode.ensure_tuned(session, state, "ep-guid"))

    assert state.master_url == primary["url"]
    assert state.variant_url is None
    assert state.directory == primary["url"].rsplit("/", 1)[0]
    assert metadata == tune["streams"][0]["metadata"]["aod"]["episode"]


def test_ensure_tuned_skips_tune_while_urls_are_fresh() -> None:
    """Test ensure_tuned skipping the tune while the urls are fresh."""
    session = fake_session(request_response=httpx.Response(500))
    state = EpisodePlaybackState()
    state.master_url = "https://example.test/master.m3u8"
    state.valid_until = 10**12

    asyncio.run(episode.ensure_tuned(session, state, "ep-guid"))

    assert session.calls == []


def test_get_playlist_rewrites_key_and_picks_variant() -> None:
    """Test get_playlist rewriting the key URI and picking a variant."""
    tune = sample_json("episode_tune.json")
    master_url = tune["streams"][0]["urls"][0]["url"]
    master = sample_text("episode_master.m3u8")
    variant = sample_text("episode_variant.m3u8")

    def get_response(url: str) -> httpx.Response:
        if url == master_url:
            return httpx.Response(200, text=master)
        if "_256k_" in url:
            return httpx.Response(200, text=variant)
        return httpx.Response(404)

    session = fake_session(
        request_response=httpx.Response(200, json=tune), get_response=get_response
    )
    state = EpisodePlaybackState()

    playlist = asyncio.run(
        episode.get_playlist(session, state, "ep-guid", QualitySize.LARGE_256k)
    )

    assert playlist is not None
    assert 'URI="/key/' in playlist
    assert "/playback/key/v1/" not in playlist
    urls = [call[1] for call in session.calls if call[0] == "get"]
    assert any("_256k_" in url for url in urls)
    assert state.variant_url is not None
    assert "_256k_" in state.variant_url

    # a second call serves the cached playlist without fetching again
    calls = len(session.calls)
    again = asyncio.run(
        episode.get_playlist(session, state, "ep-guid", QualitySize.LARGE_256k)
    )
    assert again == playlist
    assert len(session.calls) == calls


def test_get_playlist_returns_none_when_playlist_unavailable() -> None:
    """Test get_playlist returning None when the playlist is unavailable."""
    session = fake_session(request_response=httpx.Response(500))
    state = EpisodePlaybackState()

    assert (
        asyncio.run(
            episode.get_playlist(session, state, "ep-guid", QualitySize.LARGE_256k)
        )
        is None
    )


def test_playlist_fetch_error_logs_exception(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test _fetch_text logging the exception on a fetch error."""

    def failing(_url: str) -> NoReturn:
        msg = ""
        raise httpx.ConnectError(msg)

    session = fake_session(get_response=failing)

    with caplog.at_level("ERROR", logger="sxm.api.episode"):
        assert (
            asyncio.run(episode._fetch_text(session, "https://cdn.test/master.m3u8"))
            is None
        )

    assert (
        "Error getting playlist from https://cdn.test/...//master.m3u8" in caplog.text
    )


def test_get_segment_requires_a_resolved_directory_and_rejects_traversal() -> None:
    """Test get_segment needing a resolved directory and rejecting traversal."""
    session = fake_session(get_response=httpx.Response(200, content=b"seg"))
    state = EpisodePlaybackState()

    assert asyncio.run(episode.get_segment(session, state, "seg.aac")) is None
    assert session.calls == []

    state.directory = "https://cdn.test/episode"
    for name in ["http://evil/x", "/absolute/x", "../escape"]:
        assert asyncio.run(episode.get_segment(session, state, name)) is None
    assert session.calls == []

    assert asyncio.run(episode.get_segment(session, state, "seg.aac")) == b"seg"
    assert session.calls[-1][1] == "https://cdn.test/episode/seg.aac"


# ----------------------------------------------------------------------
# client wrappers
# ----------------------------------------------------------------------


def make_client(session: FakeSession) -> SXMClientAsync:
    """Build a client wired to the fake session."""
    client = SXMClientAsync("user", "password")
    # the fake session replaces the real one before any request is made
    cast("Any", client)._session = session
    return client


def test_client_search_shows_and_episodes() -> None:
    """Test SXMClientAsync.search_shows and search_episodes."""
    search = sample_json("shows_search.json")
    session = fake_session(request_response=httpx.Response(200, json=search))
    client = make_client(session)

    found_shows = asyncio.run(client.search_shows("howard"))
    found_episodes = asyncio.run(client.search_episodes("howard"))

    assert found_shows == shows.search_entities(search, "show")
    assert found_episodes == shows.search_entities(search, "episode-audio")


def test_client_get_show_and_episodes() -> None:
    """Test SXMClientAsync.get_show and get_show_episodes."""
    page = sample_json("show_page.json")
    session = fake_session(request_response=httpx.Response(200, json=page))
    client = make_client(session)

    entity = asyncio.run(client.get_show("show-guid"))
    episodes = asyncio.run(client.get_show_episodes("show-guid"))

    assert entity == page["page"]["entity"]
    assert episodes == shows.page_entities(page, "episode-audio")


def test_client_get_channel_shows_and_episodes(
    channels_response: list[dict[str, Any]],
) -> None:
    """Test SXMClientAsync.get_channel_shows and get_channel_episodes."""
    channels = [XMChannel.from_dict(raw) for raw in channels_response]
    octane = next(channel for channel in channels if channel.id == "octane")
    page = {
        "page": {
            "containers": [
                _channel_container(
                    "shows",
                    _channel_set("s", [_channel_item("s1", "show")], 1),
                )
            ]
        }
    }
    session = fake_session(request_response=httpx.Response(200, json=page))
    client = make_client(session)

    found = asyncio.run(client.get_channel_shows(octane))

    assert found == [_channel_item("s1", "show")]
    assert session.calls[-1][2].startswith(
        shows.CHANNEL_PAGE_PATH.format(channel_type="channel-linear", guid=octane.guid)
        + "?q="
    )

    xtra = octane.model_copy(update={"is_xtra": True})
    asyncio.run(client.get_channel_episodes(xtra))
    assert session.calls[-1][2].startswith(
        shows.CHANNEL_PAGE_PATH.format(channel_type="channel-xtra", guid=xtra.guid)
        + "?q="
    )


def test_client_get_episode_tunes_for_metadata() -> None:
    """Test SXMClientAsync.get_episode tuning for the metadata."""
    page = sample_json("episode_page.json")
    tune = sample_json("episode_tune.json")

    def request_response(
        _method: str, path: str, _body: dict[str, Any] | None
    ) -> httpx.Response:
        if path.startswith(shows.EPISODE_PAGE_PATH.split("{")[0]):
            return httpx.Response(200, json=page)
        return httpx.Response(200, json=tune)

    session = fake_session(request_response=request_response)
    client = make_client(session)

    data = asyncio.run(client.get_episode(page["page"]["entity"]["id"]))

    assert data is not None
    assert data["entity"] == page["page"]["entity"]
    assert data["metadata"] == tune["streams"][0]["metadata"]["aod"]["episode"]


def test_client_get_episode_returns_none_when_missing() -> None:
    """Test SXMClientAsync.get_episode returning None for a missing episode."""
    session = fake_session(request_response=httpx.Response(404))
    client = make_client(session)

    assert asyncio.run(client.get_episode("nope")) is None


def test_client_get_episode_playlist_and_segment() -> None:
    """Test SXMClientAsync.get_episode_playlist and get_episode_segment."""
    tune = sample_json("episode_tune.json")
    master_url = tune["streams"][0]["urls"][0]["url"]
    master = sample_text("episode_master.m3u8")
    variant = sample_text("episode_variant.m3u8")
    segment_name = next(
        line.strip()
        for line in variant.split("\n")
        if line.strip() and not line.startswith("#")
    )

    def get_response(url: str) -> httpx.Response:
        if url == master_url:
            return httpx.Response(200, text=master)
        if url.endswith(".m3u8"):
            return httpx.Response(200, text=variant)
        return httpx.Response(200, content=b"segment-bytes")

    session = fake_session(
        request_response=httpx.Response(200, json=tune), get_response=get_response
    )
    client = make_client(session)
    guid = sample_json("episode_page.json")["page"]["entity"]["id"]

    playlist = asyncio.run(client.get_episode_playlist(guid))
    assert playlist is not None
    assert 'URI="/key/' in playlist

    assert asyncio.run(client.get_episode_segment(guid, segment_name)) == (
        b"segment-bytes"
    )


# ----------------------------------------------------------------------
# api.shows edge cases
# ----------------------------------------------------------------------


def test_get_show_page_returns_none_on_empty_decoded_body() -> None:
    """Test get_show_page and get_episode_page returning None on empty bodies."""
    session = fake_session(request_response=httpx.Response(200, content=b"[]"))
    assert asyncio.run(shows.get_show_page(session, "guid")) is None

    session = fake_session(request_response=httpx.Response(200, content=b"{"))
    assert asyncio.run(shows.get_episode_page(session, "guid")) is None


def test_get_channel_page_returns_none_on_empty_decoded_body() -> None:
    """Test get_channel_catalog returning None on an empty decoded page body."""
    session = fake_session(request_response=httpx.Response(200, content=b"[]"))

    assert (
        asyncio.run(
            shows.get_channel_catalog(session, "channel-linear", "guid", "show")
        )
        is None
    )


def test_get_container_set_returns_none_on_empty_decoded_body() -> None:
    """Test the container fetch returning None on an empty decoded body."""
    page = {
        "page": {
            "containers": [
                _channel_container(
                    "shows", _channel_set("set-1", [_channel_item("s1", "show")], 2)
                )
            ]
        }
    }

    def request_response(
        _method: str, path: str, _body: dict[str, Any] | None
    ) -> httpx.Response:
        if "/containers/" in path:
            return httpx.Response(200, content=b"[]")
        return httpx.Response(200, json=page)

    session = fake_session(request_response=request_response)

    assert (
        asyncio.run(
            shows.get_channel_catalog(session, "channel-linear", "guid", "show")
        )
        is None
    )


def test_get_container_set_returns_empty_when_the_set_is_missing() -> None:
    """Test the container fetch returning no items when the set is absent."""
    page = {
        "page": {
            "containers": [
                _channel_container(
                    "shows", _channel_set("set-1", [_channel_item("s1", "show")], 2)
                )
            ]
        }
    }
    container = {"container": {"sets": [{"id": "other-set", "items": []}]}}

    def request_response(
        _method: str, path: str, _body: dict[str, Any] | None
    ) -> httpx.Response:
        if "/containers/" in path:
            return httpx.Response(200, json=container)
        return httpx.Response(200, json=page)

    session = fake_session(request_response=request_response)

    items = asyncio.run(
        shows.get_channel_catalog(session, "channel-linear", "guid", "show")
    )

    assert items is not None
    assert [item["entity"]["id"] for item in items] == ["s1"]


def test_channel_catalog_stops_pagination_on_an_empty_batch() -> None:
    """Test get_channel_catalog stopping pagination on an empty batch."""
    page = {
        "page": {
            "containers": [
                _channel_container(
                    "shows", _channel_set("set-1", [_channel_item("s1", "show")], 2)
                )
            ]
        }
    }
    container = {"container": {"sets": [{"id": "set-1", "items": []}]}}

    def request_response(
        _method: str, path: str, _body: dict[str, Any] | None
    ) -> httpx.Response:
        if "/containers/" in path:
            return httpx.Response(200, json=container)
        return httpx.Response(200, json=page)

    session = fake_session(request_response=request_response)

    items = asyncio.run(
        shows.get_channel_catalog(session, "channel-linear", "guid", "show")
    )

    assert items is not None
    assert [item["entity"]["id"] for item in items] == ["s1"]


def test_channel_catalog_skips_items_of_other_types() -> None:
    """Test get_channel_catalog dropping items whose entity type differs."""
    page = {
        "page": {
            "containers": [
                _channel_container(
                    "mixed",
                    _channel_set(
                        "set-1",
                        [
                            _channel_item("e1", "episode-audio"),
                            _channel_item("x1", "show"),
                        ],
                        2,
                    ),
                )
            ]
        }
    }
    session = fake_session(request_response=httpx.Response(200, json=page))

    items = asyncio.run(
        shows.get_channel_catalog(session, "channel-linear", "guid", "episode-audio")
    )

    assert items is not None
    assert [item["entity"]["id"] for item in items] == ["e1"]


def test_channel_catalog_dedupes_across_containers() -> None:
    """Test get_channel_catalog deduplicating items across containers."""
    page = {
        "page": {
            "containers": [
                _channel_container(
                    "first", _channel_set("s", [_channel_item("s1", "show")], 1)
                ),
                _channel_container(
                    "second", _channel_set("s", [_channel_item("s1", "show")], 1)
                ),
            ]
        }
    }
    session = fake_session(request_response=httpx.Response(200, json=page))

    items = asyncio.run(
        shows.get_channel_catalog(session, "channel-linear", "guid", "show")
    )

    assert items is not None
    assert [item["entity"]["id"] for item in items] == ["s1"]


def test_tune_episode_returns_none_on_empty_decoded_body() -> None:
    """Test tune_episode returning None when the decoded body is empty."""
    session = fake_session(request_response=httpx.Response(200, content=b"{}"))

    assert asyncio.run(shows.tune_episode(session, "guid")) is None


def test_page_entities_dedupes_across_containers() -> None:
    """Test page_entities deduplicating items across containers."""
    page = {
        "page": {
            "containers": [
                {
                    "sets": [
                        {
                            "items": [
                                {"entity": {"type": "show", "id": "a"}},
                                {"entity": {"type": "show", "id": "a"}},
                                {"entity": {"type": "episode-audio", "id": "e1"}},
                            ]
                        }
                    ]
                },
                {"sets": [{"items": [{"entity": {"type": "show", "id": "b"}}]}]},
            ]
        }
    }

    result = shows.page_entities(page, "show")

    assert [item["entity"]["id"] for item in result] == ["a", "b"]


def test_filter_items_by_channel_matches_item_without_entity_wrapper() -> None:
    """Test filter_items_by_channel matching an item without an entity wrapper."""
    turbo = XMChannel(
        guid="turbo-guid",
        id="siriusxm-turbo",
        name="SiriusXM Turbo",
        short_description="",
        medium_description="",
        is_available=True,
        is_favorite=False,
        is_mature=False,
        ip_only=False,
        channel_number=41,
        images=[],
    )
    items = [
        {
            "id": "by-title",
            "texts": {"related": {"channel": {"title": {"default": "Turbo"}}}},
            "decorations": {},
        },
        {"id": "other", "texts": {}, "decorations": {}},
    ]

    result = shows.filter_items_by_channel(items, turbo)

    assert [item["id"] for item in result] == ["by-title"]
