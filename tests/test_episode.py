"""Tests for `sxm.api.episode`: tuning, playlists and segments."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

import httpx

from sxm.api import episode
from sxm.api.episode import EpisodePlaybackState
from sxm.models import QualitySize

if TYPE_CHECKING:
    from collections.abc import Callable


class FakeSession:
    # minimal SXMSession stand-in: records every call and answers with
    # the response (or callable) the test wired in
    """Fake session recording requests for the episode tests."""

    def __init__(
        self,
        request_response: httpx.Response
        | Callable[[str, str, dict[str, Any] | None], httpx.Response]
        | None = None,
        get_response: httpx.Response
        | Callable[[str, dict[str, str] | None], httpx.Response]
        | None = None,
    ) -> None:
        self.request_response = request_response
        self.get_response = get_response
        self.calls: list[tuple[Any, ...]] = []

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
            return self.request_response(method, path, json_body)  # type: ignore[ty:invalid-explicit-return]
        return self.request_response

    async def get(
        self,
        url: str,
        _params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response | None:
        """Record a GET and return a canned response."""
        self.calls.append(("get", url, headers))
        if callable(self.get_response):
            return self.get_response(url, headers)  # type: ignore[ty:invalid-explicit-return]
        return self.get_response


def fake_session(
    request_response: httpx.Response
    | Callable[[str, str, dict[str, Any] | None], httpx.Response]
    | None = None,
    get_response: httpx.Response
    | Callable[[str, dict[str, str] | None], httpx.Response]
    | None = None,
) -> Any:  # noqa: ANN401
    """Provide a fake session for the episode tests."""
    return FakeSession(request_response=request_response, get_response=get_response)


def tuned_state(url: str = "https://cdn.test/master.m3u8") -> EpisodePlaybackState:
    """Build a state already tuned to `url`, fresh for a long time."""
    state = EpisodePlaybackState()
    state.master_url = url
    state.directory = url.rsplit("/", 1)[0]
    state.valid_until = time.time() + 3600
    return state


def tune_with(urls: list[dict[str, Any]]) -> httpx.Response:
    """Build a tune response carrying the given stream urls."""
    return httpx.Response(
        200,
        json={
            "streams": [
                {
                    "urls": urls,
                    "metadata": {"aod": {"episode": {"id": "ep-guid"}}},
                },
            ],
        },
    )


# ----------------------------------------------------------------------
# _tune / ensure_tuned
# ----------------------------------------------------------------------


def test_tune_ignores_malformed_streams() -> None:
    """Test _tune tolerating a tune response with an empty streams list."""
    session = fake_session(request_response=httpx.Response(200, json={"streams": []}))
    state = EpisodePlaybackState()

    metadata = asyncio.run(episode.ensure_tuned(session, state, "ep-guid"))

    assert metadata is None
    assert state.master_url is None


def test_tune_skips_entries_without_url_and_uses_first_non_primary() -> None:
    """Test _tune skipping url-less entries and falling back to the first."""
    session = fake_session(
        request_response=tune_with(
            [
                {"name": "empty"},
                {"name": "primary", "url": "https://cdn.test/master.m3u8"},
            ],
        ),
    )
    state = EpisodePlaybackState()

    asyncio.run(episode.ensure_tuned(session, state, "ep-guid"))

    assert state.master_url == "https://cdn.test/master.m3u8"


def test_tune_warns_when_no_stream_urls() -> None:
    """Test _tune leaving the state untuned when no url is usable."""
    session = fake_session(request_response=tune_with([{"name": "empty"}]))
    state = EpisodePlaybackState()

    asyncio.run(episode.ensure_tuned(session, state, "ep-guid"))

    assert state.master_url is None
    assert state.valid_until == 0.0


def test_ensure_tuned_retunes_when_urls_lapse() -> None:
    """Test ensure_tuned retuning when the stored urls have lapsed."""
    session = fake_session(
        request_response=tune_with(
            [
                {
                    "name": "primary",
                    "url": "https://cdn.test/fresh.m3u8",
                    "isPrimary": True,
                },
            ],
        ),
    )
    state = tuned_state()
    state.valid_until = time.time() - 1

    asyncio.run(episode.ensure_tuned(session, state, "ep-guid"))

    assert state.master_url == "https://cdn.test/fresh.m3u8"


def test_ensure_tuned_respects_retune_cooldown() -> None:
    """Test ensure_tuned skipping a tune inside the retune cooldown."""
    session = fake_session(request_response=httpx.Response(500))
    state = EpisodePlaybackState()
    state.last_tune = time.monotonic()

    metadata = asyncio.run(episode.ensure_tuned(session, state, "ep-guid"))

    assert metadata is None
    assert session.calls == []


def test_tune_picks_first_url_when_no_primary() -> None:
    """Test _tune picking the first url when none is marked primary."""
    session = fake_session(
        request_response=tune_with(
            [
                {"url": "https://cdn.test/first.m3u8"},
                {"url": "https://cdn.test/second.m3u8"},
            ],
        ),
    )
    state = EpisodePlaybackState()

    asyncio.run(episode.ensure_tuned(session, state, "ep-guid"))

    assert state.master_url == "https://cdn.test/first.m3u8"


def test_tune_skips_url_less_entry_and_keeps_first_non_primary() -> None:
    """Test _tune keeping the first non-primary url over a later one."""
    session = fake_session(
        request_response=tune_with(
            [
                {"url": "https://cdn.test/first.m3u8"},
                {"url": "https://cdn.test/second.m3u8"},
            ],
        ),
    )
    state = EpisodePlaybackState()

    asyncio.run(episode.ensure_tuned(session, state, "ep-guid"))

    assert state.master_url == "https://cdn.test/first.m3u8"


def test_ensure_tuned_retunes_when_cooldown_has_passed() -> None:
    """Test ensure_tuned retuning once the cooldown has elapsed."""
    session = fake_session(
        request_response=tune_with(
            [{"url": "https://cdn.test/fresh.m3u8", "isPrimary": True}],
        ),
    )
    state = EpisodePlaybackState()
    state.last_tune = time.monotonic() - episode.RETUNE_COOLDOWN - 1

    asyncio.run(episode.ensure_tuned(session, state, "ep-guid"))

    assert state.master_url == "https://cdn.test/fresh.m3u8"


def test_tune_returns_when_tune_episode_fails() -> None:
    """Test _tune leaving the state untuned when tune_episode fails."""
    session = fake_session(request_response=httpx.Response(500))
    state = EpisodePlaybackState()

    asyncio.run(episode.ensure_tuned(session, state, "ep-guid"))

    assert state.master_url is None
    assert state.last_tune is not None


# ----------------------------------------------------------------------
# _fetch_text / _select_variant
# ----------------------------------------------------------------------


def test_fetch_text_returns_none_on_error_status() -> None:
    """Test _fetch_text returning None on an HTTP error status."""
    session = fake_session(get_response=httpx.Response(404))

    assert asyncio.run(episode._fetch_text(session, "https://cdn.test/x.m3u8")) is None


def test_fetch_text_returns_none_on_request_error() -> None:
    """Test _fetch_text returning None when the request fails."""

    def failing(_url: str, _headers: dict[str, str] | None) -> httpx.Response:
        msg = ""
        raise httpx.ConnectError(msg)

    session = fake_session(get_response=failing)

    assert asyncio.run(episode._fetch_text(session, "https://cdn.test/x.m3u8")) is None


def test_fetch_text_returns_text_on_success() -> None:
    """Test _fetch_text returning the body on success."""
    session = fake_session(get_response=httpx.Response(200, text="#EXTM3U"))

    assert (
        asyncio.run(episode._fetch_text(session, "https://cdn.test/x.m3u8"))
        == "#EXTM3U"
    )


def test_select_variant_skips_non_m3u8_lines() -> None:
    """Test _select_variant skipping lines that are not m3u8 playlists."""
    master = "#EXTM3U\nnotes.txt\n#EXT-X-STREAM-INF:BANDWIDTH=1\nlow.m3u8\n"

    assert episode._select_variant(master, QualitySize.LARGE_256k) == "low.m3u8"


def test_select_variant_picks_quality_match() -> None:
    """Test _select_variant picking the line carrying the quality token."""
    # variant URIs carry the token between underscores: `variant_256k.m3u8`
    # would never match the `_256k_` token
    master = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=1\n"
        "variant_64k_playlist.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=2\n"
        "variant_256k_playlist.m3u8\n"
    )

    assert (
        episode._select_variant(master, QualitySize.LARGE_256k)
        == "variant_256k_playlist.m3u8"
    )


def test_select_variant_skips_blank_lines() -> None:
    """Test _select_variant skipping blank lines in the master."""
    master = "#EXTM3U\n\nvariant_256k_playlist.m3u8\n"

    assert (
        episode._select_variant(master, QualitySize.LARGE_256k)
        == "variant_256k_playlist.m3u8"
    )


def test_select_variant_keeps_first_fallback() -> None:
    """Test _select_variant keeping the first line when none matches."""
    master = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=1\n"
        "variant_64k_playlist.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=2\n"
        "variant_32k_playlist.m3u8\n"
    )

    assert (
        episode._select_variant(master, QualitySize.LARGE_256k)
        == "variant_64k_playlist.m3u8"
    )


def test_select_variant_returns_none_without_playlists() -> None:
    """Test _select_variant returning None when no playlist is listed."""
    assert episode._select_variant("#EXTM3U\n", QualitySize.LARGE_256k) is None


# ----------------------------------------------------------------------
# get_playlist
# ----------------------------------------------------------------------


def test_get_playlist_returns_cached_playlist_when_master_url_missing() -> None:
    """Test get_playlist returning the cached playlist with no master url."""
    session = fake_session()
    state = EpisodePlaybackState()
    state.playlist = "cached"

    assert (
        asyncio.run(
            episode.get_playlist(session, state, "ep-guid", QualitySize.LARGE_256k),
        )
        == "cached"
    )


def test_get_playlist_returns_cached_playlist_when_already_served() -> None:
    """Test get_playlist returning the served playlist without refetching."""
    session = fake_session()
    state = tuned_state()
    state.playlist = "cached"
    state.variant_url = "https://cdn.test/variant.m3u8"

    assert (
        asyncio.run(
            episode.get_playlist(session, state, "ep-guid", QualitySize.LARGE_256k),
        )
        == "cached"
    )
    assert session.calls == []


def test_get_playlist_joins_relative_variant_url() -> None:
    """Test get_playlist resolving a relative variant url against the master."""
    master = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nvariant_256k.m3u8\n"
    variant = "#EXTM3U\nseg.aac\n"

    def get_response(url: str, _headers: dict[str, str] | None) -> httpx.Response:
        if url.endswith("variant_256k.m3u8"):
            return httpx.Response(200, text=variant)
        return httpx.Response(200, text=master)

    session = fake_session(get_response=get_response)
    state = tuned_state()

    playlist = asyncio.run(
        episode.get_playlist(session, state, "ep-guid", QualitySize.LARGE_256k),
    )

    assert playlist == variant
    assert state.variant_url == "https://cdn.test/variant_256k.m3u8"
    assert state.directory == "https://cdn.test"


def test_get_playlist_returns_cached_playlist_when_master_fetch_fails() -> None:
    """Test get_playlist degrading to the cached playlist on a master miss."""
    session = fake_session(get_response=httpx.Response(404))
    state = tuned_state()
    state.playlist = "cached"

    assert (
        asyncio.run(
            episode.get_playlist(session, state, "ep-guid", QualitySize.LARGE_256k),
        )
        == "cached"
    )


def test_get_playlist_returns_cached_playlist_when_no_variant() -> None:
    """Test get_playlist degrading to the cached playlist without a variant."""
    session = fake_session(get_response=httpx.Response(200, text="#EXTM3U\n"))
    state = tuned_state()
    state.playlist = "cached"

    assert (
        asyncio.run(
            episode.get_playlist(session, state, "ep-guid", QualitySize.LARGE_256k),
        )
        == "cached"
    )


def test_get_playlist_accepts_absolute_variant_url() -> None:
    """Test get_playlist using an absolute variant url as-is."""
    master = (
        "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nhttps://cdn.test/variant_256k.m3u8\n"
    )
    variant = '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="/key/k"\nseg.aac\n'

    def get_response(url: str, _headers: dict[str, str] | None) -> httpx.Response:
        if url.endswith("variant_256k.m3u8"):
            return httpx.Response(200, text=variant)
        return httpx.Response(200, text=master)

    session = fake_session(get_response=get_response)
    state = tuned_state()

    playlist = asyncio.run(
        episode.get_playlist(session, state, "ep-guid", QualitySize.LARGE_256k),
    )

    assert playlist is not None
    assert state.variant_url == "https://cdn.test/variant_256k.m3u8"


def test_get_playlist_returns_cached_playlist_when_variant_fetch_fails() -> None:
    """Test get_playlist degrading to the cached playlist on a variant miss."""
    master = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nvariant_256k.m3u8\n"

    def get_response(url: str, _headers: dict[str, str] | None) -> httpx.Response:
        if url.endswith(".m3u8") and "variant_256k" not in url:
            return httpx.Response(200, text=master)
        return httpx.Response(404)

    session = fake_session(get_response=get_response)
    state = tuned_state()
    state.playlist = "cached"

    assert (
        asyncio.run(
            episode.get_playlist(session, state, "ep-guid", QualitySize.LARGE_256k),
        )
        == "cached"
    )


# ----------------------------------------------------------------------
# get_segment
# ----------------------------------------------------------------------


def test_get_segment_returns_none_without_directory() -> None:
    """Test get_segment returning None when the state has no directory."""
    session = fake_session()
    state = EpisodePlaybackState()

    assert asyncio.run(episode.get_segment(session, state, "seg.aac")) is None
    assert session.calls == []


def test_get_segment_rejects_traversal_names() -> None:
    """Test get_segment rejecting url, absolute and traversal names."""
    session = fake_session(get_response=httpx.Response(200, content=b"seg"))
    state = tuned_state()

    for name in ["http://evil/x", "/absolute/x", "../escape"]:
        assert asyncio.run(episode.get_segment(session, state, name)) is None
    assert session.calls == []


def test_get_segment_returns_content_on_success() -> None:
    """Test get_segment returning the segment bytes on success."""
    session = fake_session(get_response=httpx.Response(200, content=b"seg"))
    state = tuned_state()

    assert asyncio.run(episode.get_segment(session, state, "seg.aac")) == b"seg"
    assert session.calls[-1][1] == "https://cdn.test/seg.aac"


def test_get_segment_returns_none_on_request_error() -> None:
    """Test get_segment returning None when the request fails."""

    def failing(_url: str, _headers: dict[str, str] | None) -> httpx.Response:
        msg = ""
        raise httpx.ConnectError(msg)

    session = fake_session(get_response=failing)
    state = tuned_state()

    assert asyncio.run(episode.get_segment(session, state, "seg.aac")) is None


def test_get_segment_returns_none_on_error_status() -> None:
    """Test get_segment returning None on an HTTP error status."""
    session = fake_session(get_response=httpx.Response(500))
    state = tuned_state()

    assert asyncio.run(episode.get_segment(session, state, "seg.aac")) is None


# ----------------------------------------------------------------------
# _total_size / get_segment_range
# ----------------------------------------------------------------------


def test_total_size_without_range_header_returns_none() -> None:
    """Test _total_size returning None for a 206 without Content-Range."""
    response = httpx.Response(206, content=b"part")

    assert episode._total_size(response) is None


def test_total_size_reads_content_range() -> None:
    """Test _total_size reading the total off a Content-Range header."""
    response = httpx.Response(
        206,
        content=b"part",
        headers={"Content-Range": "bytes 0-3/1234"},
    )

    assert episode._total_size(response) == 1234


def test_total_size_star_falls_back_to_200_length() -> None:
    """Test _total_size falling back to the body length for a star total."""
    response = httpx.Response(
        200,
        content=b"whole",
        headers={"Content-Range": "bytes 0-4/*"},
    )

    assert episode._total_size(response) == 5


def test_total_size_bad_range_falls_back_to_200_length() -> None:
    """Test _total_size falling back when the Content-Range total is junk."""
    response = httpx.Response(
        200,
        content=b"whole",
        headers={"Content-Range": "bytes 0-4/abc"},
    )

    assert episode._total_size(response) == 5


def test_total_size_returns_none_for_partial_without_range() -> None:
    """Test _total_size returning None for a 206 with no Content-Range."""
    response = httpx.Response(206, content=b"part")

    assert episode._total_size(response) is None


def test_get_segment_range_returns_content_and_total() -> None:
    """Test get_segment_range returning the span and the full size."""

    def get_response(url: str, headers: dict[str, str] | None) -> httpx.Response:
        assert headers == {"Range": "bytes=0-3"}
        return httpx.Response(
            206,
            content=b"part",
            headers={"Content-Range": "bytes 0-3/1234"},
        )

    session = fake_session(get_response=get_response)
    state = tuned_state()

    result = asyncio.run(
        episode.get_segment_range(session, state, "seg.aac", "bytes=0-3"),
    )

    assert result == (b"part", 1234)
    assert session.calls[-1][1] == "https://cdn.test/seg.aac"


def test_get_segment_range_rejects_traversal_and_missing_directory() -> None:
    """Test get_segment_range rejecting traversal and an untuned state."""
    session = fake_session(get_response=httpx.Response(200, content=b"seg"))
    state = EpisodePlaybackState()

    assert (
        asyncio.run(episode.get_segment_range(session, state, "seg.aac", "bytes=0-3"))
        is None
    )

    state.directory = "https://cdn.test/episode"
    for name in ["http://evil/x", "/absolute/x", "../escape"]:
        assert (
            asyncio.run(episode.get_segment_range(session, state, name, "bytes=0-3"))
            is None
        )
    assert session.calls == []


def test_get_segment_range_returns_none_on_request_error() -> None:
    """Test get_segment_range returning None when the request fails."""

    def failing(_url: str, _headers: dict[str, str] | None) -> httpx.Response:
        msg = ""
        raise httpx.ConnectError(msg)

    session = fake_session(get_response=failing)
    state = tuned_state()

    assert (
        asyncio.run(episode.get_segment_range(session, state, "seg.aac", "bytes=0-3"))
        is None
    )


def test_get_segment_range_returns_none_on_error_status() -> None:
    """Test get_segment_range returning None on an HTTP error status."""
    session = fake_session(get_response=httpx.Response(500))
    state = tuned_state()

    assert (
        asyncio.run(episode.get_segment_range(session, state, "seg.aac", "bytes=0-3"))
        is None
    )


def test_get_segment_range_returns_none_when_total_unknown() -> None:
    """Test get_segment_range returning None when the total is unknown."""
    session = fake_session(get_response=httpx.Response(206, content=b"part"))
    state = tuned_state()

    assert (
        asyncio.run(episode.get_segment_range(session, state, "seg.aac", "bytes=0-3"))
        is None
    )
