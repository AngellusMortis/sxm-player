"""Tests for the unified `/api/channels/` HTTP proxy API."""

from __future__ import annotations

import asyncio
import json
import pathlib
import queue
import re
from asyncio.exceptions import CancelledError
from http import HTTPStatus
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, TypeVar, cast, overload, override
from unittest.mock import AsyncMock, MagicMock, _Call, patch

import pytest
from aiohttp import web
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import sxm.api.http.streaming as streaming_module
from sxm.api import SegmentRetrievalException, SXMClientAsync
from sxm.api import shows as shows_api
from sxm.api.audio import estimate_m4a_size, estimate_mp3_size
from sxm.api.hls import (
    StreamSegment,
    adts_duration,
    decrypt_segment,
    find_adts,
    hls_decrypt,
    parse_stream_playlist,
    segment_audio_length,
)
from sxm.api.http import (
    HANDLER_PREFIXES,
    ChannelsRequestHandler,
    DocsRequestHandler,
    make_apis,
    make_http_dispatcher,
    proxy_match,
    run_http_server,
)
from sxm.api.http.episodes import EpisodesRequestHandler
from sxm.api.http.streaming import ICY_METAINT, STREAM_JOIN_SEGMENTS
from sxm.api.openapi import DOCS_URL, OPENAPI_URL, build_openapi_spec, spec_path
from sxm.api.payloads import episode_payload, show_detail_payload, show_payload
from sxm.api.routing import BaseRequestHandler, ProxyMatch, trailing_slash_middleware
from sxm.models import QualitySize, XMChannel

if TYPE_CHECKING:
    import contextlib
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
    from typing import SupportsIndex

T = TypeVar("T")

DOCS_DIR = pathlib.Path(__file__).parent.parent / "docs"
ROUTE_PARAM = re.compile(r"\{[^}]+\}")


class StubSXM:
    """Async-client stand-in; only the members the handlers touch."""

    # set by `wire_episode_segments` and the tests instead of `__init__`
    get_episode_segment_range: AsyncMock

    def __init__(self) -> None:
        self.get_channel = AsyncMock(return_value=FakeChannel())
        self.get_playlist = AsyncMock()
        self.get_segment = AsyncMock()
        self.get_channels = AsyncMock()
        self.get_playback_key = AsyncMock()
        self.get_now_playing = AsyncMock()
        self.search_shows = AsyncMock()
        self.search_episodes = AsyncMock()
        self.get_channel_shows = AsyncMock()
        self.get_channel_episodes = AsyncMock()
        self.get_show = AsyncMock()
        self.get_show_episodes = AsyncMock()
        self.get_episode = AsyncMock()
        self.get_episode_playlist = AsyncMock()
        self.get_episode_segment = AsyncMock()
        self.segment_air_time = MagicMock(return_value=None)
        self.stream_quality = QualitySize.LARGE_256k


def _make_apis(stub: StubSXM, *, precache: bool) -> dict[str, BaseRequestHandler]:
    # the one place the stub is handed over as the client it stands in for
    return make_apis(cast("SXMClientAsync", stub), precache=precache)


class FakeChannel:
    """The XMChannel surface the proxy touches, `model_dump()` included."""

    def __init__(self, **overrides: bool | str) -> None:
        fields = {"id": "octane", "is_xtra": False, "name": "Octane", "genre": "rock"}
        fields.update(overrides)
        self.id = fields["id"]
        self.is_xtra = fields["is_xtra"]
        self.name = fields["name"]
        self.genre = fields["genre"]
        self.fields = fields

    def model_dump(self) -> dict[str, Any]:
        """Return the fake channel fields as a dict."""
        return dict(self.fields)


def fake_channel(**overrides: bool | str) -> FakeChannel:
    """Build a fake channel with the given overrides."""
    return FakeChannel(**overrides)


# one cacheable segment keeps the precache loop iterating without real sleeps
PRECACHE_PLAYLIST = "#EXTM3U\nlive/octane-guid/primary/0001.aac\n"

# the id -> channel shortcut used throughout the routed API
CHANNEL_PATH = "/api/channels/octane/"


def stub_request(
    path: str,
    query: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    query_string: str = "",
) -> web.Request:
    # the handlers only read `request.path`, `request.query`, the optional
    # `request.headers` and `request.query_string`, so a namespace stands in
    # for a real aiohttp request without sockets
    """Build a stub aiohttp request."""
    return cast(
        "web.Request",
        SimpleNamespace(
            path=path,
            query=query or {},
            headers=headers,
            query_string=query_string,
        ),
    )


def fetch(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    path: str,
    query: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
) -> web.Response:
    # the handlers only read `request.path`, `request.query` and the
    # optional `request.headers`, so a namespace stands in for a real
    # aiohttp request without sockets
    """Fetch a stream through the handler and return the response."""

    async def scenario() -> web.StreamResponse:
        return await handler(stub_request(path, query=query, headers=headers))

    response = asyncio.run(scenario())
    # `fetch` is only used on requests answered with a plain `web.Response`
    assert isinstance(response, web.Response)
    return response


async def _fast_sleep(_delay: float) -> None:
    # stands in for `sleep` so the precache loop ticks at loop speed
    await asyncio.sleep(0)


def playlist_calls(stub: StubSXM, channel_id: str) -> list[_Call]:
    """Return the playlist calls for a channel."""
    return [c for c in stub.get_playlist.await_args_list if c.args[0] == channel_id]


def by_path(mapping: dict[str, T]) -> Callable[..., T]:  # noqa: UP047
    """Look up a stub by request path."""

    def lookup(key: str, **_kwargs: object) -> T:
        return mapping[key]

    return lookup


@pytest.fixture(name="isolate_cache", autouse=True)
def isolate_cache_fixture(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> pathlib.Path:
    # episode audio files are cached on disk; keep every test off the real
    # XDG cache directory and hand back the temp root so tests can inspect it
    """Isolate the lineup cache in a temporary directory."""
    monkeypatch.setenv("SXM_CACHE_DIR", str(tmp_path / "sxm-player"))
    return tmp_path


@pytest.fixture(name="stub_sxm")
def stub_sxm_fixture() -> StubSXM:
    """Provide a stub SXM client for the HTTP tests."""
    return StubSXM()


@pytest.fixture(name="channels_handler")
def channels_handler_fixture(stub_sxm: StubSXM) -> ChannelsRequestHandler:
    # `make_apis` types every handler as `BaseRequestHandler`
    """Provide the channels HTTP handler."""
    return _make_apis(stub_sxm, precache=False)["channels"]  # type: ignore[ty:invalid-explicit-return]


@pytest.fixture(name="handler")
def handler_fixture(
    stub_sxm: StubSXM,
) -> Callable[[web.Request], Awaitable[web.StreamResponse]]:
    """Provide an HTTP handler for the tests."""
    apis = _make_apis(stub_sxm, precache=False)
    return make_http_dispatcher({**apis, "docs": DocsRequestHandler()})


# the key and iv a stream playlist advertises for its segments
STREAM_KEY = bytes(range(16))
STREAM_IV = bytes(range(16, 32))


def encrypt_segment(payload: bytes, iv: bytes = STREAM_IV) -> bytes:
    """Encrypt a segment payload for a test playlist."""
    pad = 16 - len(payload) % 16
    encryptor = Cipher(algorithms.AES(STREAM_KEY), modes.CBC(iv)).encryptor()
    return encryptor.update(payload + bytes([pad]) * pad) + encryptor.finalize()


def adts_frames(count: int, frame_len: int = 400) -> bytes:
    # each frame is a 7-byte adts header whose length field spans the same
    # bytes the sync finder reads
    """Build ADTS frames for an encrypted segment."""
    header = bytearray([0xFF, 0xF1, 0x50, 0x80, 0x00, 0x1F, 0xFC])
    header[3] = (header[3] & 0xFC) | ((frame_len >> 11) & 0x03)
    header[4] = (frame_len >> 3) & 0xFF
    header[5] = (header[5] & 0x1F) | ((frame_len & 0x07) << 5)
    return (bytes(header) + b"\x00" * (frame_len - 7)) * count


def stream_playlist(
    uris: list[str],
    iv_hex: str | None = None,
    media_sequence: int = 100,
) -> str:
    """Build a stream playlist for the tests."""
    key_line = '#EXT-X-KEY:METHOD=AES-128,URI="/key/stream-key"'
    if iv_hex is not None:
        key_line += f",IV=0x{iv_hex}"
    lines = ["#EXTM3U", f"#EXT-X-MEDIA-SEQUENCE:{media_sequence}", key_line, *uris]
    return "\n".join(lines)


def encrypted_segments(payloads: list[bytes]) -> tuple[list[str], dict[str, bytes]]:
    # `payloads` become consecutively numbered live segments
    """Build encrypted segment URIs for a playlist."""
    uris = [f"live/guid/primary/{i}.aac" for i in range(len(payloads))]
    segments = {
        uri: encrypt_segment(payload)
        for uri, payload in zip(uris, payloads, strict=False)
    }
    return uris, segments


def serve_segments(
    stub_sxm: StubSXM,
    payloads: list[bytes],
    iv_hex: str | None = None,
) -> list[str]:
    # wires the stub client so a stream of these payloads is playable
    """Serve encrypted segments through a handler."""
    if iv_hex is None:
        iv_hex = STREAM_IV.hex()
    uris, segments = encrypted_segments(payloads)
    stub_sxm.get_playlist.return_value = stream_playlist(uris, iv_hex=iv_hex)
    stub_sxm.get_segment.side_effect = by_path(segments)
    stub_sxm.get_playback_key.return_value = STREAM_KEY
    return uris


class FakeStreamResponse:
    # stands in for aiohttp's StreamResponse, recording what the handler
    # writes and dropping the connection with drop_error after
    # writes_limit writes, where 0 drops it before the response starts
    """Fake aiohttp stream response recording writes."""

    writes_limit: int | None = None
    drop_error: type[Exception] = ConnectionResetError

    def __init__(
        self,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self.headers = headers
        self.chunks: list[bytes] = []

    def enable_chunked_encoding(self) -> None:
        """Accept chunked encoding without doing anything."""

    async def prepare(self, _request: web.Request) -> None:
        """Prepare the response, failing when the write budget is spent."""
        if self.writes_limit == 0:
            raise self.drop_error

    async def write(self, data: bytes) -> None:
        """Write to the fake stdin, failing when broken."""
        self.chunks.append(data)
        if self.writes_limit is not None and len(self.chunks) >= self.writes_limit:
            raise self.drop_error


# what a write to a listener that hung up raises: the reset error when it
# finds the connection closed, and the bare connection error when the
# connection drops while it waits for the socket to drain
DROP_ERRORS: list[type[Exception]] = [ConnectionResetError, ConnectionError]


class CancelingSleep:
    # stands in for sleep, passing the first `budget` calls through and
    # cancelling the caller on the next one, which is how a stream loop
    # test ends
    """Sleep that cancels after a budget of calls."""

    def __init__(self, budget: int) -> None:
        self.budget = budget

    async def __call__(self, _delay: float) -> None:
        """Sleep once, then cancel when the budget runs out."""
        if self.budget <= 0:
            raise CancelledError
        self.budget -= 1
        await asyncio.sleep(0)


def run_stream(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    path: str,
    sleeps: int = 0,
    *,
    headers: dict[str, str] | None = None,
    query: dict[str, str] | None = None,
    writes_limit: int | None = None,
    drop_error: type[Exception] = ConnectionResetError,
) -> FakeStreamResponse:
    # runs one stream request until the sleep budget runs out, returning
    # the fake response the handler wrote to
    """Run a stream handler against a fake response."""
    FakeStreamResponse.writes_limit = writes_limit
    FakeStreamResponse.drop_error = drop_error

    async def scenario() -> FakeStreamResponse:
        with patch("sxm.api.http.web.StreamResponse", FakeStreamResponse):
            response = await handler(stub_request(path, query=query, headers=headers))
            # the handler builds its response from the fake patched in above
            assert isinstance(response, FakeStreamResponse)
            return response

    try:
        with patch("sxm.api.http.channels.sleep", CancelingSleep(sleeps)):
            return asyncio.run(scenario())
    finally:
        FakeStreamResponse.writes_limit = None
        FakeStreamResponse.drop_error = ConnectionResetError


def run_middleware(
    path: str,
    handler_stub: AsyncMock,
    query_string: str = "",
) -> web.StreamResponse:
    # invokes the middleware directly with a namespace request
    """Run middleware against a stub request."""
    return asyncio.run(
        trailing_slash_middleware(
            stub_request(path, query_string=query_string),
            handler_stub,
        ),
    )


def handled_stub() -> AsyncMock:
    # a next-handlers stand-in returning an identifiable response
    """Return a stub handler answering handled."""
    return AsyncMock(return_value=web.Response(text="handled"))


# ----------------------------------------------------------------------
# pure helpers
# ----------------------------------------------------------------------


def test_hls_decrypt_strips_padding() -> None:
    """Test hls_decrypt stripping the padding."""
    ciphertext = encrypt_segment(b"audio-bytes")

    assert hls_decrypt(ciphertext, STREAM_KEY, STREAM_IV) == b"audio-bytes"


def test_hls_decrypt_keeps_unpadded_segment() -> None:
    """Test hls_decrypt keeping every byte of an unpadded segment."""
    # a last byte that merely falls in the pad range is not padding unless
    # it validates, so unpadded audio keeps every byte
    payload = b"a" * 15 + b"\x05"
    encryptor = Cipher(algorithms.AES(STREAM_KEY), modes.CBC(STREAM_IV)).encryptor()
    ciphertext = encryptor.update(payload) + encryptor.finalize()

    assert hls_decrypt(ciphertext, STREAM_KEY, STREAM_IV) == payload


def test_hls_decrypt_rejects_unaligned_segment() -> None:
    """Test hls_decrypt rejecting a segment that is not block aligned."""
    with pytest.raises(ValueError, match="multiple of the block length"):
        hls_decrypt(b"short", STREAM_KEY, STREAM_IV)


def test_find_adts_returns_zero_for_audio_at_start() -> None:
    """Test find_adts with audio at the start of the data."""
    assert find_adts(adts_frames(3)) == 0


def test_find_adts_skips_lead_in_bytes() -> None:
    """Test find_adts skipping lead-in bytes before the first frame."""
    lead_in = b"ID3" + b"\x00" * 49
    data = lead_in + adts_frames(3)

    assert find_adts(data) == len(lead_in)


def test_find_adts_returns_zero_without_frames() -> None:
    """Test find_adts on data without ADTS frames."""
    assert find_adts(b"\x00" * 200) == 0


def test_find_adts_accepts_a_lone_frame_at_the_end() -> None:
    """Test find_adts accepting a lone frame ending at the data's end."""
    # a short tail segment holds a single frame after its lead-in; with
    # no second frame there is no second sync word to confirm it, so a
    # finder that demands one drops the whole segment
    lead_in = b"ID3" + b"\x00" * 49
    data = lead_in + adts_frames(1)

    assert find_adts(data) == len(lead_in)


def test_adts_duration_counts_a_lone_frame() -> None:
    """Test adts_duration counting a lone frame after lead-in bytes."""
    # the lone frame measures one block of 1024 samples at 44.1 kHz, the
    # same rate the helper's header carries
    lead_in = b"ID3" + b"\x00" * 49
    data = lead_in + adts_frames(1)

    assert adts_duration(data) == pytest.approx(1024 / 44100)


def test_decrypt_segment_derives_iv_from_sequence() -> None:
    """Test decrypt_segment deriving the IV from the sequence number."""
    payload = adts_frames(1)
    seq = 7
    ciphertext = encrypt_segment(payload, seq.to_bytes(16, "big"))

    segment = StreamSegment(seq, "seg.aac", "key", None)

    assert decrypt_segment(segment, ciphertext, STREAM_KEY) == payload


def test_decrypt_segment_uses_explicit_iv() -> None:
    """Test decrypt_segment using the explicit IV of the segment."""
    payload = adts_frames(1)
    ciphertext = encrypt_segment(payload, STREAM_IV)

    segment = StreamSegment(0, "seg.aac", "key", STREAM_IV)

    assert decrypt_segment(segment, ciphertext, STREAM_KEY) == payload


def test_parse_stream_playlist_reads_segments_in_order() -> None:
    """Test parse_stream_playlist reading the segments in order."""
    playlist = stream_playlist(
        ["live/guid/primary/0.aac", "live/guid/primary/1.aac"],
        iv_hex=STREAM_IV.hex(),
    )

    segments = parse_stream_playlist(playlist)

    assert [(s.seq, s.uri, s.key_id, s.iv) for s in segments] == [
        (100, "live/guid/primary/0.aac", "stream-key", STREAM_IV),
        (101, "live/guid/primary/1.aac", "stream-key", STREAM_IV),
    ]


def test_parse_stream_playlist_tracks_key_lines() -> None:
    """Test parse_stream_playlist tracking the key line of each segment."""
    # xtra playlists restitch one key line per segment, each with its own iv
    playlist = "\n".join(
        [
            "#EXTM3U",
            "#EXT-X-MEDIA-SEQUENCE:5",
            '#EXT-X-KEY:METHOD=AES-128,URI="/key/first",IV=0x' + "ab" * 16,
            "xtra/clip-a/0.aac",
            '#EXT-X-KEY:METHOD=AES-128,URI="/key/second",IV=0x' + "cd" * 16,
            "xtra/clip-b/0.aac",
        ],
    )

    segments = parse_stream_playlist(playlist)

    assert [(s.seq, s.key_id, s.iv) for s in segments] == [
        (5, "first", b"\xab" * 16),
        (6, "second", b"\xcd" * 16),
    ]


def test_parse_stream_playlist_defaults_iv_to_none() -> None:
    """Test parse_stream_playlist on a key line without an IV."""
    playlist = stream_playlist(["live/guid/primary/0.aac"], iv_hex=None)

    segment = parse_stream_playlist(playlist)[0]

    # the caller derives the iv from the media sequence instead
    assert segment.iv is None
    assert segment.seq == 100


def test_parse_stream_playlist_reads_extinf_durations() -> None:
    """Test parse_stream_playlist reading EXTINF durations."""
    playlist = (
        "#EXTM3U\n"
        "#EXT-X-MEDIA-SEQUENCE:100\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="/key/stream-key"\n'
        "#EXTINF:9.752381,\n"
        "live/guid/primary/0.aac\n"
        "#EXTINF:10.0,\n"
        "live/guid/primary/1.aac"
    )

    segments = parse_stream_playlist(playlist)

    assert segments[0].duration == pytest.approx(9.752381)
    assert segments[1].duration == 10.0


def test_parse_stream_playlist_extinf_attaches_to_next_segment() -> None:
    """Test parse_stream_playlist attaching EXTINF to the next segment only."""
    playlist = (
        "#EXTM3U\n"
        "#EXT-X-MEDIA-SEQUENCE:100\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="/key/stream-key"\n'
        "#EXTINF:5.0,\n"
        "live/guid/primary/0.aac\n"
        "live/guid/primary/1.aac"
    )

    segments = parse_stream_playlist(playlist)

    assert segments[0].duration == 5.0
    assert segments[1].duration is None


# ----------------------------------------------------------------------
# route table
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "expected_kind", "expected_params"),
    [
        ("/api/channels/", "channels", {}),
        ("/api/channels/octane/", "channel", {"channel_id": "octane"}),
        ("/api/channels/octane/now-playing/", "now-playing", {"channel_id": "octane"}),
        ("/api/channels/octane/live.m3u8", "playlist", {"channel_id": "octane"}),
        ("/key/stream-key/", "key", {"key_id": "stream-key"}),
        ("/api/channels/octane/live.aac", "aac", {"channel_id": "octane"}),
        ("/api/channels/octane/live.m4a", "m4a", {"channel_id": "octane"}),
        ("/api/channels/octane/live.mp3", "mp3", {"channel_id": "octane"}),
        (
            "/api/channels/octane/live/guid/primary/0001.aac",
            "segment",
            {"channel_id": "octane", "tail": "live/guid/primary/0001.aac"},
        ),
        (DOCS_URL, "docs", {}),
        (OPENAPI_URL, "openapi", {}),
    ],
)
def test_proxy_match_kinds(
    path: str,
    expected_kind: str,
    expected_params: dict[str, str],
) -> None:
    """Test proxy_match naming the kind and params of each route."""
    assert proxy_match(path) == ProxyMatch(expected_kind, expected_params)


def test_proxy_match_unknown_path() -> None:
    """Test proxy_match on an unknown path."""
    assert proxy_match("/does/not/match") is None


@pytest.mark.parametrize(
    "path",
    [
        "/api/channels/octane/live.m3u8/",
        "/api/channels/octane/live.aac/",
        "/api/channels/octane/live.m4a/",
        "/api/channels/octane/live.mp3/",
        "/api/channels/octane/live/guid/primary/0001.aac/",
        f"{OPENAPI_URL}/",
    ],
)
def test_proxy_match_rejects_slashed_file_paths(path: str) -> None:
    """Test proxy_match rejecting file paths with a trailing slash."""
    # file routes never accept a trailing slash, so the bare table names
    # nothing for them
    assert proxy_match(path) is None


def test_proxy_match_no_slash_now_playing_falls_to_segment() -> None:
    """Test proxy_match reading now-playing without its slash as a segment."""
    # without the middleware's redirect the bare table sees the path as a
    # segment tail, which is why the middleware owns the canonical form
    found = proxy_match("/api/channels/octane/now-playing")

    assert found is not None
    assert found.kind == "segment"
    assert found.params["tail"] == "now-playing"


# ----------------------------------------------------------------------
# trailing slash middleware
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/api/channels",
        "/api/channels/octane",
        "/api/channels/octane/now-playing",
        "/key/stream-key",
        "/api/docs",
    ],
)
def test_middleware_redirects_missing_trailing_slash(path: str) -> None:
    """Test trailing_slash_middleware redirecting a path without its slash."""
    handler_stub = handled_stub()

    response = run_middleware(path, handler_stub)

    assert response.status == HTTPStatus.PERMANENT_REDIRECT
    assert response.headers["Location"] == f"{path}/"
    handler_stub.assert_not_awaited()


def test_middleware_redirect_preserves_query_string() -> None:
    """Test trailing_slash_middleware keeping the query string on a redirect."""
    handler_stub = handled_stub()

    response = run_middleware("/api/channels/octane", handler_stub, "bitrate=96")

    assert response.headers["Location"] == "/api/channels/octane/?bitrate=96"


@pytest.mark.parametrize(
    "path",
    [
        "/api/channels/",
        "/api/channels/octane/",
        "/api/channels/octane/now-playing/",
        "/key/stream-key/",
        "/api/docs/",
    ],
)
def test_middleware_passes_canonical_paths_through(path: str) -> None:
    """Test trailing_slash_middleware passing canonical paths through."""
    handler_stub = handled_stub()

    response = run_middleware(path, handler_stub)

    assert response.status == HTTPStatus.OK
    handler_stub.assert_awaited_once_with(stub_request(path))


@pytest.mark.parametrize(
    "path",
    [
        "/api/channels/octane/live.m3u8",
        "/api/channels/octane/live.aac",
        "/api/channels/octane/live.m4a",
        "/api/channels/octane/live.mp3",
        "/api/channels/octane/live/guid/primary/0001.aac",
        "/api/channels/octane/v1/token/256k/seg1.aac",
        OPENAPI_URL,
    ],
)
def test_middleware_passes_file_paths_through(path: str) -> None:
    """Test trailing_slash_middleware passing file paths through."""
    handler_stub = handled_stub()

    run_middleware(path, handler_stub)

    handler_stub.assert_awaited_once()


@pytest.mark.parametrize(
    "path",
    [
        "/api/channels/octane/live.m3u8/",
        "/api/channels/octane/live.aac/",
        "/api/channels/octane/live.m4a/",
        "/api/channels/octane/live.mp3/",
        "/api/channels/octane/live/guid/primary/0001.aac/",
        f"{OPENAPI_URL}/",
    ],
)
def test_middleware_rejects_slashed_file_paths(path: str) -> None:
    """Test trailing_slash_middleware rejecting file paths with a slash."""
    # a file url spelled with a trailing slash is a plain miss, not a
    # redirect and never a handler call
    handler_stub = handled_stub()

    response = run_middleware(path, handler_stub)

    assert response.status == HTTPStatus.NOT_FOUND
    handler_stub.assert_not_awaited()


# ----------------------------------------------------------------------
# continuous aac stream
# ----------------------------------------------------------------------


def test_stream_unknown_channel_404(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live AAC stream for an unknown channel."""
    stub_sxm.get_channel.return_value = None

    response = fetch(handler, "/api/channels/bogus/live.aac")

    assert response.status == HTTPStatus.NOT_FOUND
    stub_sxm.get_playlist.assert_not_awaited()


def test_stream_serves_decrypted_segments(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live AAC stream serving each decrypted segment once."""
    payloads = [adts_frames(2), adts_frames(3), adts_frames(4)]
    serve_segments(stub_sxm, payloads)

    response = run_stream(handler, "/api/channels/octane/live.aac", sleeps=1)

    assert response.headers is not None
    assert response.headers["Content-Type"] == "audio/aac"
    # the second poll sees the same playlist and must not replay segments
    assert response.chunks == payloads
    assert stub_sxm.get_segment.await_count == 3
    stub_sxm.get_playback_key.assert_awaited_once_with("stream-key")


def test_stream_trims_lead_in_before_first_frame(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live AAC stream trimming the lead-in before the first frame."""
    lead_in = b"ID3" + b"\x00" * 49
    payload = adts_frames(2)
    serve_segments(stub_sxm, [lead_in + payload])

    response = run_stream(handler, "/api/channels/octane/live.aac", sleeps=1)

    assert response.chunks == [payload]


def test_stream_derives_iv_from_media_sequence(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live AAC stream deriving the IV from the media sequence."""
    # a key line without an iv leaves it to the media sequence number
    uri = "live/guid/primary/0.aac"
    payload = adts_frames(2)
    stub_sxm.get_playlist.return_value = stream_playlist([uri], media_sequence=100)
    stub_sxm.get_segment.return_value = encrypt_segment(
        payload,
        iv=(100).to_bytes(16, "big"),
    )
    stub_sxm.get_playback_key.return_value = STREAM_KEY

    response = run_stream(handler, "/api/channels/octane/live.aac", sleeps=1)

    assert response.chunks == [payload]


def test_stream_joins_near_the_live_edge(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live AAC stream joining near the live edge."""
    uris = [f"live/guid/primary/{i}.aac" for i in range(6)]
    plains = {
        uri: adts_frames(1, frame_len=300 + 100 * i) for i, uri in enumerate(uris)
    }
    segments = {uri: encrypt_segment(plain) for uri, plain in plains.items()}
    stub_sxm.get_playlist.return_value = stream_playlist(uris, iv_hex=STREAM_IV.hex())
    stub_sxm.get_segment.side_effect = by_path(segments)
    stub_sxm.get_playback_key.return_value = STREAM_KEY

    response = run_stream(handler, "/api/channels/octane/live.aac", sleeps=0)

    # only the last window of segments is sent so the stream starts at the
    # live edge instead of replaying the rewind window
    assert response.chunks == [plains[uri] for uri in uris[-STREAM_JOIN_SEGMENTS:]]


def test_stream_join_does_not_dump_backlog(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live AAC stream not replaying the backlog after it joins."""
    uris = [f"live/guid/primary/{i}.aac" for i in range(6)]
    plains = {
        uri: adts_frames(1, frame_len=300 + 100 * i) for i, uri in enumerate(uris)
    }
    segments = {uri: encrypt_segment(plain) for uri, plain in plains.items()}
    stub_sxm.get_playlist.return_value = stream_playlist(uris, iv_hex=STREAM_IV.hex())
    stub_sxm.get_segment.side_effect = by_path(segments)
    stub_sxm.get_playback_key.return_value = STREAM_KEY

    response = run_stream(handler, "/api/channels/octane/live.aac", sleeps=1)

    # segments sliced away at join must count as consumed, so the second
    # poll only streams whatever is new instead of replaying the backlog
    assert response.chunks == [plains[uri] for uri in uris[-STREAM_JOIN_SEGMENTS:]]


def test_stream_rotates_keys(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live AAC stream rotating keys between segments."""
    second_key = bytes(range(16, 32))
    first_uri, second_uri = "live/guid/primary/0.aac", "live/guid/primary/1.aac"
    first, second = adts_frames(2), adts_frames(3)

    # each key line re-encrypts what follows it, so the two segments are
    # encrypted with different keys
    second_pad = 16 - len(second) % 16
    second_encryptor = Cipher(
        algorithms.AES(second_key),
        modes.CBC(STREAM_IV),
    ).encryptor()
    stub_sxm.get_segment.side_effect = by_path(
        {
            first_uri: encrypt_segment(first),
            second_uri: second_encryptor.update(
                second + bytes([second_pad]) * second_pad,
            )
            + second_encryptor.finalize(),
        },
    )
    stub_sxm.get_playback_key.side_effect = {
        "first": STREAM_KEY,
        "second": second_key,
    }.get

    playlist = "\n".join(
        [
            "#EXTM3U",
            "#EXT-X-MEDIA-SEQUENCE:0",
            '#EXT-X-KEY:METHOD=AES-128,URI="/key/first",IV=0x' + STREAM_IV.hex(),
            first_uri,
            '#EXT-X-KEY:METHOD=AES-128,URI="/key/second",IV=0x' + STREAM_IV.hex(),
            second_uri,
        ],
    )
    stub_sxm.get_playlist.return_value = playlist

    response = run_stream(handler, "/api/channels/octane/live.aac", sleeps=0)

    assert response.chunks == [first, second]
    assert stub_sxm.get_playback_key.await_count == 2


def test_stream_skips_segments_without_a_key(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live AAC stream skipping segments without a key."""
    uri = "live/guid/primary/0.aac"
    playlist = f"#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:0\n#EXT-X-KEY:METHOD=NONE\n{uri}"
    stub_sxm.get_playlist.return_value = playlist
    stub_sxm.get_segment.return_value = b"whatever"

    response = run_stream(handler, "/api/channels/octane/live.aac", sleeps=0)

    assert response.chunks == []
    stub_sxm.get_playback_key.assert_not_awaited()


def test_stream_skips_upstream_passthrough_urls(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live AAC stream skipping upstream passthrough URLs."""
    stub_sxm.get_playlist.return_value = stream_playlist(
        ["http://ads.example.com/preroll.ts"],
    )
    stub_sxm.get_playback_key.return_value = STREAM_KEY

    response = run_stream(handler, "/api/channels/octane/live.aac", sleeps=0)

    assert response.chunks == []
    stub_sxm.get_segment.assert_not_awaited()


def test_stream_drops_undecryptable_segment(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live AAC stream dropping a segment it cannot decrypt."""
    # a segment that is not block aligned is corrupt; it is skipped
    # without stalling the rest of the stream
    good_uri, bad_uri = "live/guid/primary/0.aac", "live/guid/primary/1.aac"
    payload = adts_frames(2)
    stub_sxm.get_playlist.return_value = stream_playlist(
        [good_uri, bad_uri],
        iv_hex=STREAM_IV.hex(),
    )
    stub_sxm.get_segment.side_effect = by_path(
        {
            good_uri: encrypt_segment(payload),
            bad_uri: b"not-aligned",
        },
    )
    stub_sxm.get_playback_key.return_value = STREAM_KEY

    response = run_stream(handler, "/api/channels/octane/live.aac", sleeps=0)

    assert response.chunks == [payload]


def test_stream_skips_refused_segment(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live AAC stream skipping a segment SXM refuses."""
    # a segment whose stream urls lapsed is skipped like any other missing
    # one instead of tearing the stream down
    first_uri, second_uri = "live/guid/primary/0.aac", "live/guid/primary/1.aac"
    payload = adts_frames(2)
    stub_sxm.get_playlist.return_value = stream_playlist(
        [first_uri, second_uri],
        iv_hex=STREAM_IV.hex(),
    )

    def get_segment(uri: str, **_kwargs: object) -> bytes:
        if uri == first_uri:
            msg = "Segment refused, stream urls lapsed"
            raise SegmentRetrievalException(msg)
        return encrypt_segment(payload)

    stub_sxm.get_segment.side_effect = get_segment
    stub_sxm.get_playback_key.return_value = STREAM_KEY

    response = run_stream(handler, "/api/channels/octane/live.aac", sleeps=0)

    assert response.chunks == [payload]


def test_stream_sends_unseen_segment_after_sequence_rewind(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live AAC stream sending an unseen segment after a sequence rewind."""
    # a playlist restart rewinds its sequence numbers; segments the stream
    # has not played are still picked up
    first_uri, second_uri = "live/guid/primary/0.aac", "live/guid/primary/1.aac"
    first, second = adts_frames(1, frame_len=300), adts_frames(1, frame_len=350)
    playlists = [
        stream_playlist([first_uri], iv_hex=STREAM_IV.hex(), media_sequence=100),
        stream_playlist([second_uri], iv_hex=STREAM_IV.hex(), media_sequence=100),
        stream_playlist([second_uri], iv_hex=STREAM_IV.hex(), media_sequence=100),
    ]
    stub_sxm.get_playlist.side_effect = playlists
    stub_sxm.get_segment.side_effect = by_path(
        {
            first_uri: encrypt_segment(first),
            second_uri: encrypt_segment(second),
        },
    )
    stub_sxm.get_playback_key.return_value = STREAM_KEY

    response = run_stream(handler, "/api/channels/octane/live.aac", sleeps=1)

    assert response.chunks == [first, second]


@pytest.mark.parametrize("drop_error", DROP_ERRORS)
def test_stream_disconnect_stops_writing(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
    drop_error: type[Exception],
) -> None:
    """Test the live AAC stream stopping its writes when the listener hangs up."""
    payload = adts_frames(1)
    serve_segments(stub_sxm, [payload] * 4)

    # the listener hangs up after the second write
    response = run_stream(
        handler,
        "/api/channels/octane/live.aac",
        sleeps=5,
        writes_limit=2,
        drop_error=drop_error,
    )

    assert len(response.chunks) == 2


def test_stream_disconnect_before_the_response_starts(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live AAC stream when the listener hangs up before it starts."""
    serve_segments(stub_sxm, [adts_frames(1)])

    response = run_stream(handler, "/api/channels/octane/live.aac", writes_limit=0)

    assert response.chunks == []


# ----------------------------------------------------------------------
# ICY metadata, shared by the aac and mp3 streams
# ----------------------------------------------------------------------


ICY_HEADERS = {"Icy-MetaData": "1"}


def expected_icy_block(stream_title: str) -> bytes:
    # one length byte counting 16-byte units, then the padded title
    """Build the expected ICY metadata block for a stream title."""
    meta = f"StreamTitle='{stream_title}';".encode()
    units = (len(meta) + 15) // 16
    return bytes([units]) + meta.ljust(units * 16, b"\x00")


def test_stream_without_icy_header_carries_no_metadata(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live AAC stream without the Icy-MetaData header."""
    # 18000 bytes, past one metadata boundary, but a plain listener asked
    # for none: the audio stays one piece and SXM is not polled
    payload = adts_frames(45)
    serve_segments(stub_sxm, [payload])

    response = run_stream(handler, "/api/channels/octane/live.aac", sleeps=1)

    assert response.headers is not None
    assert "icy-metaint" not in response.headers
    assert response.chunks == [payload]
    stub_sxm.get_now_playing.assert_not_awaited()


def test_stream_interleaves_icy_blocks_on_boundaries(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live AAC stream interleaving ICY blocks on ICY_METAINT boundaries."""
    # XTRA channels and SXM failures fall back to the channel's name
    stub_sxm.get_now_playing.return_value = None
    payload = adts_frames(45)
    serve_segments(stub_sxm, [payload])

    response = run_stream(
        handler,
        "/api/channels/octane/live.aac",
        sleeps=1,
        headers=ICY_HEADERS,
    )

    assert response.headers is not None
    assert response.headers["icy-metaint"] == str(ICY_METAINT)
    assert response.headers["icy-name"] == "Octane"
    assert response.chunks == [
        payload[:ICY_METAINT],
        expected_icy_block("Octane"),
        payload[ICY_METAINT:],
    ]


def test_stream_icy_title_comes_from_now_playing(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live AAC stream taking its ICY title from now playing."""
    payload = adts_frames(45)
    serve_segments(stub_sxm, [payload])

    with patch(
        "sxm.api.http.channels.now_playing_payload",
        return_value={"artist": "Artist", "title": "Song"},
    ):
        response = run_stream(
            handler,
            "/api/channels/octane/live.aac",
            sleeps=1,
            headers=ICY_HEADERS,
        )

    assert expected_icy_block("Artist - Song") in response.chunks


def test_stream_icy_title_is_fetched_once_within_ttl(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live AAC stream fetching the ICY title once within its TTL."""
    # 33200 bytes crosses two boundaries, but one title serves both blocks
    stub_sxm.get_now_playing.return_value = None
    payload = adts_frames(83)
    serve_segments(stub_sxm, [payload])

    response = run_stream(
        handler,
        "/api/channels/octane/live.aac",
        sleeps=1,
        headers=ICY_HEADERS,
    )

    assert response.chunks == [
        payload[:ICY_METAINT],
        expected_icy_block("Octane"),
        payload[ICY_METAINT : ICY_METAINT * 2],
        expected_icy_block("Octane"),
        payload[ICY_METAINT * 2 :],
    ]
    stub_sxm.get_now_playing.assert_awaited_once()


# ----------------------------------------------------------------------
# continuous mp3 stream
# ----------------------------------------------------------------------


class FakeTranscoder:
    # stands in for the AvTranscoder a live.mp3 request builds, handing
    # out canned chunks through the output queue then a None sentinel
    """Fake AvTranscoder yielding canned chunks."""

    def __init__(self, chunks: Sequence[bytes] = ()) -> None:
        self._queue: queue.Queue[bytes | None] = queue.Queue()
        for chunk in chunks:
            self._queue.put(chunk)
        self._queue.put(None)
        self.feeded: list[bytes] = []
        self.finished = False
        self.broken = False

    @property
    def output(self) -> queue.Queue[bytes | None]:
        """The output queue the handler drains."""
        return self._queue

    def feed(self, data: bytes) -> None:
        """Record one fed chunk, failing when broken."""
        if self.broken:
            raise BrokenPipeError
        self.feeded.append(data)

    def finish(self) -> None:
        """Mark the transcoder finished."""
        self.finished = True


def patch_transcoder(
    proc: FakeTranscoder,
) -> contextlib.AbstractContextManager[object]:
    # wires a fake transcoder in place of a real AvTranscoder
    """Patch the transcoder factory for a test."""
    return patch("sxm.api.http.streaming.AvTranscoder", return_value=proc)


def test_mp3_stream_unknown_channel_404(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live MP3 stream for an unknown channel."""
    stub_sxm.get_channel.return_value = None

    response = fetch(handler, "/api/channels/bogus/live.mp3")

    assert response.status == HTTPStatus.NOT_FOUND
    stub_sxm.get_playlist.assert_not_awaited()


@pytest.mark.parametrize(
    ("quality", "bitrate"),
    [
        (QualitySize.SMALL_64k, "64k"),
        (QualitySize.MEDIUM_128k, "128k"),
        (QualitySize.LARGE_256k, "256k"),
    ],
)
def test_mp3_stream_transcodes_the_configured_quality(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
    quality: QualitySize,
    bitrate: str,
) -> None:
    """Test the live MP3 stream transcoding at the configured quality."""
    serve_segments(stub_sxm, [adts_frames(2)])
    stub_sxm.stream_quality = quality
    proc = FakeTranscoder(chunks=[b"mp3-a", b"mp3-b"])
    build = MagicMock(return_value=proc)

    with patch("sxm.api.http.streaming.AvTranscoder", build):
        response = run_stream(handler, "/api/channels/octane/live.mp3")

    assert response.headers is not None
    assert response.headers["Content-Type"] == "audio/mpeg"
    assert response.headers["icy-name"] == "Octane"
    assert response.chunks == [b"mp3-a", b"mp3-b"]
    # one transcoder per listener: decrypted aac in, mp3 out at the
    # configured quality
    build.assert_called_once_with("mp3", bitrate)
    assert proc.finished


def test_mp3_stream_interleaves_icy_blocks(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live MP3 stream interleaving ICY blocks."""
    stub_sxm.get_now_playing.return_value = None
    serve_segments(stub_sxm, [adts_frames(2)])
    audio = b"M" * (ICY_METAINT + 4000)
    proc = FakeTranscoder(chunks=[audio])

    with patch_transcoder(proc):
        response = run_stream(
            handler,
            "/api/channels/octane/live.mp3",
            headers=ICY_HEADERS,
        )

    assert response.headers is not None
    assert response.headers["icy-metaint"] == str(ICY_METAINT)
    assert response.chunks == [
        audio[:ICY_METAINT],
        expected_icy_block("Octane"),
        audio[ICY_METAINT:],
    ]


def test_mp3_stream_dead_transcoder_503(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live MP3 stream with a transcoder that produces no audio."""
    # a transcoder that exits before producing any audio is a service
    # failure, not a missing channel
    serve_segments(stub_sxm, [adts_frames(2)])
    proc = FakeTranscoder(chunks=[])

    with patch_transcoder(proc):
        response = fetch(handler, "/api/channels/octane/live.mp3")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE
    assert proc.finished


@pytest.mark.parametrize("drop_error", DROP_ERRORS)
def test_mp3_stream_disconnect_stops_the_transcoder(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
    drop_error: type[Exception],
) -> None:
    """Test the live MP3 stream stopping its transcoder when the listener hangs up."""
    serve_segments(stub_sxm, [adts_frames(2)])
    proc = FakeTranscoder(chunks=[b"mp3-a", b"mp3-b", b"mp3-c"])

    # the listener hangs up after the first write
    with patch_transcoder(proc):
        response = run_stream(
            handler,
            "/api/channels/octane/live.mp3",
            writes_limit=1,
            drop_error=drop_error,
        )

    assert response.chunks == [b"mp3-a"]
    assert proc.finished


# ----------------------------------------------------------------------
# continuous m4a stream
# ----------------------------------------------------------------------


def test_m4a_stream_unknown_channel_404(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live M4A stream for an unknown channel."""
    stub_sxm.get_channel.return_value = None

    response = fetch(handler, "/api/channels/bogus/live.m4a")

    assert response.status == HTTPStatus.NOT_FOUND
    stub_sxm.get_playlist.assert_not_awaited()


def test_m4a_stream_remuxes_the_source_audio(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live M4A stream remuxing the source audio."""
    serve_segments(stub_sxm, [adts_frames(2)])
    proc = FakeTranscoder(chunks=[b"m4a-a", b"m4a-b"])
    build = MagicMock(return_value=proc)

    with patch("sxm.api.http.streaming.AvTranscoder", build):
        response = run_stream(handler, "/api/channels/octane/live.m4a")

    assert response.headers is not None
    assert response.headers["Content-Type"] == "audio/mp4"
    assert response.headers["icy-name"] == "Octane"
    assert "Content-Length" not in response.headers
    assert response.chunks == [b"m4a-a", b"m4a-b"]
    # the remux encoder is built with no bitrate: it stream-copies
    build.assert_called_once_with("m4a", "")
    assert proc.finished


def test_m4a_stream_remuxes_losslessly(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live M4A stream feeding decrypted audio to the remuxer."""
    payload = adts_frames(2)
    serve_segments(stub_sxm, [payload])
    proc = FakeTranscoder(chunks=[b"m4a"])

    with patch_transcoder(proc):
        run_stream(handler, "/api/channels/octane/live.m4a")

    assert proc.feeded == [payload]


def test_m4a_stream_does_not_interleave_icy(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live M4A stream not interleaving ICY blocks."""
    stub_sxm.get_now_playing.return_value = None
    serve_segments(stub_sxm, [adts_frames(1)])
    proc = FakeTranscoder(chunks=[b"M" * (ICY_METAINT + 4000)])

    with patch_transcoder(proc):
        response = run_stream(
            handler,
            "/api/channels/octane/live.m4a",
            headers=ICY_HEADERS,
        )

    assert response.headers is not None
    assert "icy-metaint" not in response.headers
    assert b"StreamTitle=" not in b"".join(response.chunks)


def test_m4a_stream_dead_transcoder_503(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the live M4A stream with a transcoder that produces no audio."""
    # a transcoder that exits before producing any audio is a service
    # failure, not a missing channel
    serve_segments(stub_sxm, [adts_frames(2)])
    proc = FakeTranscoder(chunks=[])

    with patch_transcoder(proc):
        response = fetch(handler, "/api/channels/octane/live.m4a")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE
    assert proc.finished


# ----------------------------------------------------------------------
# transcoder plumbing
# ----------------------------------------------------------------------


class StopFeedError(Exception):
    # raised by a patched sleep to end the feeder's infinite loop
    """Error raised when a feed stops."""


async def stop_sleep(_delay: float) -> None:
    """Raise StopFeedError to stop the feed."""
    raise StopFeedError


def test_feed_transcoder_pipes_decrypted_audio(
    channels_handler: ChannelsRequestHandler,
    stub_sxm: StubSXM,
) -> None:
    """Test _feed_transcoder piping the decrypted audio to the transcoder."""
    payloads = [adts_frames(2), adts_frames(3)]
    serve_segments(stub_sxm, payloads)
    proc = FakeTranscoder()

    async def scenario() -> None:
        with (
            patch("sxm.api.http.channels.sleep", stop_sleep),
            pytest.raises(StopFeedError),
        ):
            await channels_handler._feed_transcoder(
                proc,  # type: ignore[ty:invalid-argument-type]
                channels_handler._iter_audio("octane"),
            )

    asyncio.run(scenario())

    assert proc.feeded == payloads


def test_feed_transcoder_ignores_a_dead_transcoder(
    channels_handler: ChannelsRequestHandler,
    stub_sxm: StubSXM,
) -> None:
    """Test _feed_transcoder ignoring a transcoder whose queue broke."""
    # a transcoder whose input broke must not take the request down; the
    # read side reports the death instead
    serve_segments(stub_sxm, [adts_frames(2)])
    proc = FakeTranscoder()
    proc.broken = True

    asyncio.run(
        channels_handler._feed_transcoder(
            proc,  # type: ignore[ty:invalid-argument-type]
            channels_handler._iter_audio("octane"),
        ),
    )

    assert proc.finished


# ----------------------------------------------------------------------
# catalog, live data, playlist, key and segment routes
# ----------------------------------------------------------------------


def test_channels(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the channels route serving the lineup with XTRA channels."""
    stub_sxm.get_channels.return_value = [{"entity": {"id": "octane-guid"}}]

    response = fetch(handler, "/api/channels/")

    assert response.status == HTTPStatus.OK
    assert isinstance(response.body, bytes)
    assert json.loads(response.body) == [{"entity": {"id": "octane-guid"}}]
    assert response.headers["Content-Type"] == "application/json; charset=utf-8"
    # the unified lineup served over the proxy includes XTRA channels
    stub_sxm.get_channels.assert_awaited_once_with(
        xtra_channels=True,
        channel_type=None,
        sort=None,
    )


def test_channels_filters(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the channels route passing its filters to get_channels."""
    stub_sxm.get_channels.return_value = [{"entity": {"id": "octane-guid"}}]

    response = fetch(
        handler,
        "/api/channels/",
        query={"channel_type": "music--rock", "sort": "ALPHABETICAL_ASC"},
    )

    assert response.status == HTTPStatus.OK
    stub_sxm.get_channels.assert_awaited_once_with(
        xtra_channels=True,
        channel_type="music--rock",
        sort="ALPHABETICAL_ASC",
    )


def test_channels_unavailable(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the channels route with an empty lineup."""
    # an empty lineup means the SXM session is broken, so it is a service
    # failure, not a permission problem
    stub_sxm.get_channels.return_value = []

    response = fetch(handler, "/api/channels/")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_channels_retrieval_error(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the channels route when get_channels raises."""
    stub_sxm.get_channels.side_effect = RuntimeError("session gone")

    response = fetch(handler, "/api/channels/")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_channel_serves_one_channel(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the channel route serving one channel."""
    stub_sxm.get_channel.return_value = fake_channel()

    response = fetch(handler, CHANNEL_PATH)

    assert response.status == HTTPStatus.OK
    assert response.headers["Content-Type"] == "application/json; charset=utf-8"
    assert isinstance(response.body, bytes)
    assert json.loads(response.body) == {
        "id": "octane",
        "is_xtra": False,
        "name": "Octane",
        "genre": "rock",
    }
    stub_sxm.get_channel.assert_awaited_once_with("octane")


def test_channel_unknown_404(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the channel route for an unknown channel."""
    stub_sxm.get_channel.return_value = None

    response = fetch(handler, "/api/channels/bogus/")

    assert response.status == HTTPStatus.NOT_FOUND
    stub_sxm.get_now_playing.assert_not_awaited()


def test_now_playing_unknown_channel(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the now-playing route for an unknown channel."""
    stub_sxm.get_channel.return_value = None

    response = fetch(handler, "/api/channels/bogus/now-playing/")

    assert response.status == HTTPStatus.NOT_FOUND
    stub_sxm.get_now_playing.assert_not_awaited()


def test_now_playing_xtra_channel(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the now-playing route rejecting an XTRA channel."""
    # XTRA channels stream curated clips on demand and never have live data
    stub_sxm.get_channel.return_value = fake_channel(
        id="octane-just-music",
        is_xtra=True,
    )

    response = fetch(handler, "/api/channels/octane-just-music/now-playing/")

    assert response.status == HTTPStatus.UNPROCESSABLE_ENTITY
    assert response.headers["Content-Type"] == "application/json; charset=utf-8"
    assert isinstance(response.body, bytes)
    payload = json.loads(response.body)
    assert payload == {
        "error": (
            "'octane-just-music' is an XTRA channel (curated clips streamed "
            "on demand), so it has no live now-playing data"
        ),
    }
    stub_sxm.get_now_playing.assert_not_awaited()


def test_now_playing(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
    live_update_response: dict[str, Any],
) -> None:
    """Test the now-playing route serving the cut on air."""
    stub_sxm.get_channel.return_value = fake_channel()
    stub_sxm.get_now_playing.return_value = live_update_response

    response = fetch(handler, "/api/channels/octane/now-playing/")

    assert response.status == HTTPStatus.OK
    assert response.headers["Content-Type"] == "application/json; charset=utf-8"

    # the newest cut in the sample started long ago, so it is the one on air
    assert isinstance(response.body, bytes)
    payload = json.loads(response.body)
    assert payload == {
        "channel_id": "octane",
        "title": "Beautiful",
        "artist": "Chad Gray",
        "album": "Beautiful",
        "show_title": "Octane with Jose Mangin",
        "images": [
            {
                "name": "tile_aspect_1x1",
                "url": "https://imgsrv-sxm-prod-device.streaming.siriusxm.com/eyJrZXkiOiJsaXZlLzg5Lzg5M2M1YTEyYjBkYzRlN2E3YjNkODZmNjBmMmZiOTU0XzE3OTc0NjcwOTQuanBlZyIsImVkaXRzIjpbeyJyZXNpemUiOnsid2lkdGgiOjQ1MCwiaGVpZ2h0Ijo0NTB9fSx7ImZvcm1hdCI6eyJ0eXBlIjoianBlZyJ9fV19",
                "width": 450,
                "height": 450,
            },
        ],
        "played_at_ms": 1797468238000,
    }
    stub_sxm.get_channel.assert_awaited_once_with("octane")


def test_now_playing_no_data(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the now-playing route without live data."""
    stub_sxm.get_channel.return_value = fake_channel()
    stub_sxm.get_now_playing.return_value = None

    response = fetch(handler, "/api/channels/octane/now-playing/")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_now_playing_malformed_payload(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the now-playing route with a malformed live payload."""
    # live channel data always names the channel it is for
    stub_sxm.get_channel.return_value = fake_channel()
    stub_sxm.get_now_playing.return_value = {"items": []}

    response = fetch(handler, "/api/channels/octane/now-playing/")

    assert response.status == HTTPStatus.INTERNAL_SERVER_ERROR


def test_now_playing_without_cuts(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
    live_update_response: dict[str, Any],
) -> None:
    """Test the now-playing route with live data that has no cuts."""
    live_update_response["items"] = []
    stub_sxm.get_channel.return_value = fake_channel()
    stub_sxm.get_now_playing.return_value = live_update_response

    response = fetch(handler, "/api/channels/octane/now-playing/")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_playback_key(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the key route resolving a key through the client."""
    # playlists reference their AES keys by id; the proxy resolves them
    # through the client
    stub_sxm.get_playback_key.return_value = b"x" * 16

    response = fetch(handler, "/key/deadbeef-0000-0000-0000-000000000001/")

    assert response.status == HTTPStatus.OK
    assert response.body == b"x" * 16
    assert response.headers["Content-Type"] == "text/plain"
    stub_sxm.get_playback_key.assert_awaited_once_with(
        "deadbeef-0000-0000-0000-000000000001",
    )


def test_playback_key_unavailable(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the key route when the key is unavailable."""
    stub_sxm.get_playback_key.return_value = None

    response = fetch(handler, "/key/deadbeef-0000-0000-0000-000000000001/")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_playlist(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the playlist route serving the playlist."""
    stub_sxm.get_playlist.return_value = "#EXTM3U\nsegment.aac\n"

    response = fetch(handler, "/api/channels/octane/live.m3u8")

    assert response.status == HTTPStatus.OK
    assert response.body == b"#EXTM3U\nsegment.aac\n"
    assert response.headers["Content-Type"] == "application/x-mpegURL"
    stub_sxm.get_playlist.assert_awaited_once_with("octane")


def test_playlist_service_unavailable(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the playlist route when the playlist is unavailable."""
    stub_sxm.get_playlist.return_value = None

    response = fetch(handler, "/api/channels/octane/live.m3u8")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_playlist_unknown_channel_404(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the playlist route for an unknown channel."""
    # an unknown channel is a permanent miss, not a service failure
    stub_sxm.get_channel.return_value = None

    response = fetch(handler, "/api/channels/bogus/live.m3u8")

    assert response.status == HTTPStatus.NOT_FOUND
    stub_sxm.get_playlist.assert_not_awaited()


def test_segment(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the segment route serving a segment for its channel."""
    stub_sxm.get_segment.return_value = b"audio-bytes"

    response = fetch(handler, "/api/channels/octane/live/octane-guid/primary/0001.aac")

    assert response.status == HTTPStatus.OK
    assert response.body == b"audio-bytes"
    assert response.headers["Content-Type"] == "audio/x-aac"
    # the tail is the raw SXM segment path; the url's channel id names the
    # requesting channel so shared xtra paths resolve against it
    stub_sxm.get_segment.assert_awaited_once_with(
        "live/octane-guid/primary/0001.aac",
        channel="octane",
    )


def test_segment_service_unavailable(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the segment route when the segment is unavailable."""
    stub_sxm.get_segment.return_value = None

    response = fetch(handler, "/api/channels/octane/live/octane-guid/primary/0001.aac")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_segment_refused_service_unavailable(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the segment route when SXM refuses the segment."""
    # lapsed stream urls are a missing segment, not an unhandled error
    stub_sxm.get_segment.side_effect = SegmentRetrievalException(
        "Segment refused, stream urls lapsed",
    )

    response = fetch(handler, "/api/channels/octane/xtra/clip-a/0.aac")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_unknown_path(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> None:
    """Test make_http_dispatcher on an unknown path."""
    response = fetch(handler, "/does/not/match")

    assert response.status == HTTPStatus.NOT_FOUND


@pytest.mark.parametrize("path", ["/", "/api/"])
def test_root_redirects_to_docs(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    path: str,
) -> None:
    """Test make_http_dispatcher redirecting the root paths to the docs."""
    response = fetch(handler, path)

    assert response.status == HTTPStatus.PERMANENT_REDIRECT
    assert response.headers["Location"] == DOCS_URL


# ----------------------------------------------------------------------
# precache loop
# ----------------------------------------------------------------------


def test_precache_task_refreshes_live_playlist(stub_sxm: StubSXM) -> None:
    """Test the precache loop refreshing the playlist and caching segments."""
    stub_sxm.get_playlist.return_value = PRECACHE_PLAYLIST
    stub_sxm.get_segment.return_value = b"aac"

    async def scenario() -> web.StreamResponse:
        handler = _make_apis(stub_sxm, precache=True)["channels"]
        dispatch = make_http_dispatcher({"channels": handler})
        response = await dispatch(
            stub_request("/api/channels/octane/live.m3u8", headers=None),
        )

        await asyncio.sleep(0.05)
        await handler.cleanup()

        return response

    with patch("sxm.api.http.channels.sleep", _fast_sleep):
        response = asyncio.run(scenario())

    assert response.status == HTTPStatus.OK
    # beyond the request itself, the precache loop polls and caches segments
    assert len(playlist_calls(stub_sxm, "octane")) > 1
    assert stub_sxm.get_segment.await_count > 0


def test_channel_switch_cancels_previous_precache(stub_sxm: StubSXM) -> None:
    """Test the precache loop cancelling the previous channel on a switch."""
    playlists = {
        "octane": PRECACHE_PLAYLIST,
        # needs a cacheable segment so the loop yields to the event loop
        "bpm": "#EXTM3U\nlive/bpm-guid/primary/0001.aac\n",
    }
    stub_sxm.get_playlist.side_effect = by_path(playlists)
    stub_sxm.get_segment.return_value = b"aac"

    async def scenario() -> None:
        handler = _make_apis(stub_sxm, precache=True)["channels"]
        dispatch = make_http_dispatcher({"channels": handler})

        await dispatch(stub_request("/api/channels/octane/live.m3u8", headers=None))
        await asyncio.sleep(0.02)
        assert len(playlist_calls(stub_sxm, "octane")) > 1

        await dispatch(stub_request("/api/channels/bpm/live.m3u8", headers=None))
        await asyncio.sleep(0.02)
        baseline = len(playlist_calls(stub_sxm, "octane"))

        await asyncio.sleep(0.02)
        assert len(playlist_calls(stub_sxm, "octane")) == baseline

        await handler.cleanup()

    with patch("sxm.api.http.channels.sleep", _fast_sleep):
        asyncio.run(scenario())


def test_unavailable_playlist_stops_precaching(stub_sxm: StubSXM) -> None:
    """Test the precache loop stopping after an unavailable playlist."""
    playlists = {"octane": PRECACHE_PLAYLIST, "bpm": None}
    stub_sxm.get_playlist.side_effect = by_path(playlists)
    stub_sxm.get_segment.return_value = b"aac"

    async def scenario() -> None:
        handler = _make_apis(stub_sxm, precache=True)["channels"]
        dispatch = make_http_dispatcher({"channels": handler})

        ok = await dispatch(
            stub_request("/api/channels/octane/live.m3u8", headers=None),
        )
        await asyncio.sleep(0.02)
        assert ok.status == HTTPStatus.OK

        degraded = await dispatch(
            stub_request("/api/channels/bpm/live.m3u8", headers=None),
        )
        assert degraded.status == HTTPStatus.SERVICE_UNAVAILABLE

        await asyncio.sleep(0.02)
        baseline = len(playlist_calls(stub_sxm, "octane"))
        await asyncio.sleep(0.02)
        assert len(playlist_calls(stub_sxm, "octane")) == baseline

        await handler.cleanup()

    with patch("sxm.api.http.channels.sleep", _fast_sleep):
        asyncio.run(scenario())


def test_cleanup_stops_precache_loop(stub_sxm: StubSXM) -> None:
    """Test ChannelsRequestHandler.cleanup stopping the precache loop."""
    stub_sxm.get_playlist.return_value = PRECACHE_PLAYLIST
    stub_sxm.get_segment.return_value = b"aac"

    async def scenario() -> None:
        handler = _make_apis(stub_sxm, precache=True)["channels"]
        dispatch = make_http_dispatcher({"channels": handler})
        await dispatch(stub_request("/api/channels/octane/live.m3u8", headers=None))
        await asyncio.sleep(0.02)

        await handler.cleanup()

        await asyncio.sleep(0.02)
        baseline = stub_sxm.get_playlist.await_count
        await asyncio.sleep(0.02)
        assert stub_sxm.get_playlist.await_count == baseline

    with patch("sxm.api.http.channels.sleep", _fast_sleep):
        asyncio.run(scenario())


# ----------------------------------------------------------------------
# run_http_server
# ----------------------------------------------------------------------


def test_run_http_server_auth_failure() -> None:
    """Test run_http_server exiting when authentication fails."""
    sxm = MagicMock()
    sxm.authenticate.return_value = False

    with pytest.raises(SystemExit) as exc_info:
        run_http_server(sxm, 9999)

    assert exc_info.value.code == 1


def test_run_http_server_starts_app() -> None:
    """Test run_http_server starting the app on the given host and port."""
    sxm = MagicMock()
    sxm.authenticate.return_value = True

    with patch("sxm.api.http.web.run_app") as run_app:
        run_http_server(sxm, 9999, ip="127.0.0.1", logger=MagicMock())

    run_app.assert_called_once()
    app = run_app.call_args.args[0]
    _, kwargs = run_app.call_args
    assert isinstance(app, web.Application)
    # every app the server runs canonicalizes trailing slashes first
    assert list(app.middlewares) == [trailing_slash_middleware]
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == 9999


def test_run_http_server_exits_when_bind_fails() -> None:
    """Test run_http_server exiting when the port cannot be bound."""
    # a bind failure (port taken) is fatal: exit now instead of limping on
    # with no server
    sxm = MagicMock()
    sxm.authenticate.return_value = True
    logger = MagicMock()

    with (
        patch("sxm.api.http.web.run_app", side_effect=OSError("address in use")),
        pytest.raises(SystemExit) as exc_info,
    ):
        run_http_server(sxm, 9999, logger=logger)

    assert exc_info.value.code == 1
    # the message is lazily formatted: the template plus the bind target
    message, *values = logger.exception.call_args.args
    assert "Could not bind" in message
    assert values == ["0.0.0.0", 9999]


def test_run_http_server_passes_precache_flag() -> None:
    """Test run_http_server passing the precache flag to make_apis."""
    sxm = MagicMock()
    sxm.authenticate.return_value = True

    with patch("sxm.api.http.make_apis") as make_apis_mock:
        make_apis_mock.return_value = {}
        with patch("sxm.api.http.web.run_app"):
            run_http_server(sxm, 9999, precache=False, logger=MagicMock())

    make_apis_mock.assert_called_once_with(
        sxm.async_client,
        precache=False,
        on_segment=None,
    )


def test_run_http_server_registers_cleanup_callback() -> None:
    """Test run_http_server registering its cleanup callbacks."""
    sxm = MagicMock()
    sxm.authenticate.return_value = True
    sxm.async_client.close_session = AsyncMock()
    handler_cleanup = AsyncMock()

    with patch("sxm.api.http.make_apis") as make_apis_mock:
        fake_handler = MagicMock()
        fake_handler.cleanup = handler_cleanup
        make_apis_mock.return_value = {"channels": fake_handler}
        with patch("sxm.api.http.web.run_app") as run_app:
            run_http_server(sxm, 9999, logger=MagicMock())

            app = run_app.call_args.args[0]
            for callback in app.on_cleanup:
                asyncio.run(callback(app))

    handler_cleanup.assert_awaited_once()
    sxm.async_client.close_session.assert_awaited_once()


# ----------------------------------------------------------------------
# api docs
# ----------------------------------------------------------------------


def test_docs_ui_served(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> None:
    """Test the docs route serving the Swagger UI."""
    response = fetch(handler, DOCS_URL)

    assert response.status == HTTPStatus.OK
    assert response.content_type == "text/html"
    assert isinstance(response.body, bytes)
    assert b"swagger-ui" in response.body


def test_docs_ui_served_without_explicit_docs_handler(stub_sxm: StubSXM) -> None:
    """Test make_http_dispatcher serving the docs without a docs handler."""
    dispatch = make_http_dispatcher(_make_apis(stub_sxm, precache=False))

    response = fetch(dispatch, DOCS_URL)

    assert response.status == HTTPStatus.OK
    assert response.content_type == "text/html"


def test_openapi_spec_served(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> None:
    """Test the openapi route serving the OpenAPI spec."""
    response = fetch(handler, OPENAPI_URL)

    assert response.status == HTTPStatus.OK
    assert isinstance(response.body, bytes)
    assert json.loads(response.body) == build_openapi_spec()


def test_openapi_spec_lists_every_documented_route(stub_sxm: StubSXM) -> None:
    """Test build_openapi_spec listing every /api/ route the handlers serve."""
    # the spec documents the /api/ routes the docs catalog: channels, shows
    # and episodes. The /key/ route is not /api/ prefixed and the docs' own
    # routes are excluded, so neither belongs in the spec
    apis = _make_apis(stub_sxm, precache=False)
    handlers = {"docs": DocsRequestHandler(), **apis}
    documented = {
        spec_path(entry.path)
        for name, handler in handlers.items()
        for entry in handler.routes_for(HANDLER_PREFIXES[name])
        if entry.path.startswith("/api/") and not entry.path.startswith(DOCS_URL)
    }

    assert documented == set(build_openapi_spec()["paths"])


def _route_shape(path: str) -> str:
    # the docs, the schema and the handlers each name a path parameter their
    # own way, so only its position is compared
    return ROUTE_PARAM.sub("{}", path)


def _docs_route_table(page: str) -> set[str]:
    # the routes a docs page tables: the paths in backticks in the first cell
    # of each table row
    routes: set[str] = set()
    for line in (DOCS_DIR / page).read_text().splitlines():
        if not line.startswith("|"):
            continue
        for span in re.findall(r"`([^`]+)`", line.split("|")[1]):
            path = span.removeprefix("GET ")
            if path.startswith("/"):
                routes.add(_route_shape(path))
    return routes


def test_docs_usage_route_table_lists_the_openapi_paths() -> None:
    """Test the docs/usage.md route table listing exactly the OpenAPI paths."""
    documented = {_route_shape(path) for path in build_openapi_spec()["paths"]}

    assert _docs_route_table("usage.md") == documented


def test_docs_http_server_route_table_lists_every_route(stub_sxm: StubSXM) -> None:
    """Test the docs/http-server.md route table listing every route served."""
    apis = _make_apis(stub_sxm, precache=False)
    handlers = {"docs": DocsRequestHandler(), **apis}
    served = {
        _route_shape(entry.path)
        for name, handler in handlers.items()
        for entry in handler.routes_for(HANDLER_PREFIXES[name])
    }
    # the dispatcher answers the two roots itself, with a redirect to the docs
    served.update({"/", "/api/"})

    assert _docs_route_table("http-server.md") == served


def _collect_refs(node: object, refs: list[str]) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref":
                refs.append(value)
            else:
                _collect_refs(value, refs)
    elif isinstance(node, list):
        for item in node:
            _collect_refs(item, refs)


def test_openapi_refs_resolve_and_spec_serializes() -> None:
    """Test build_openapi_spec resolving its refs and serializing to JSON."""
    spec = build_openapi_spec()
    schemas = spec["components"]["schemas"]

    refs: list[Any] = []
    _collect_refs(spec, refs)
    for ref in refs:
        assert ref.startswith("#/components/schemas/")
        assert ref.rsplit("/", 1)[1] in schemas

    # the served document is plain serializable data
    assert json.dumps(spec)


def test_openapi_components_match_the_payload_models() -> None:
    """Test build_openapi_spec components matching the payload models."""
    schemas = build_openapi_spec()["components"]["schemas"]

    assert set(schemas) >= {"XMChannel", "NowPlayingPayload", "XMImage"}
    payload = schemas["NowPlayingPayload"]
    assert "channel_id" in payload["required"]
    assert payload["properties"]["channel_id"]["type"] == "string"


# ----------------------------------------------------------------------
# on-demand shows and episodes
# ----------------------------------------------------------------------

SAMPLE_DIR = pathlib.Path(__file__).parent / "sample_data"


# a sample holds the JSON SXM answered with, an object or a list
def sample_json(name: str) -> Any:  # noqa: ANN401
    """Load a sample JSON fixture by name."""
    return json.loads((SAMPLE_DIR / name).read_text())


def _sample_channel(slug: str) -> XMChannel:
    for raw in sample_json("channels.json"):
        entity = raw["entity"]
        if entity.get("texts", {}).get("slug", {}).get("default") == slug:
            return XMChannel.from_dict(raw)
    msg = f"no {slug} channel in fixture"
    raise AssertionError(msg)


def test_shows_search_requires_query(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> None:
    """Test the shows route without a q or channel_id parameter."""
    response = fetch(handler, "/api/shows/")

    assert response.status == HTTPStatus.BAD_REQUEST
    assert isinstance(response.body, bytes)
    assert b"q" in response.body


def test_shows_search_returns_show_payloads(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the shows route searching shows by q."""
    search = sample_json("shows_search.json")
    items = shows_api.search_entities(search, "show")
    stub_sxm.search_shows.return_value = items

    response = fetch(handler, "/api/shows/", query={"q": "howard"})

    assert response.status == HTTPStatus.OK
    assert isinstance(response.body, bytes)
    assert json.loads(response.body) == [show_payload(item) for item in items]
    stub_sxm.search_shows.assert_awaited_once_with("howard")


def test_shows_search_returns_503_when_sxm_fails(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the shows route when the SXM search fails."""
    stub_sxm.search_shows.return_value = None

    response = fetch(handler, "/api/shows/", query={"q": "howard"})

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_shows_search_returns_503_when_sxm_raises(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the shows route when the SXM search raises."""
    stub_sxm.search_shows.side_effect = RuntimeError("boom")

    response = fetch(handler, "/api/shows/", query={"q": "howard"})

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_shows_search_filters_by_channel_lookup(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the shows route filtering a search by channel_id."""
    search = sample_json("shows_search.json")
    items = shows_api.search_entities(search, "show")
    stub_sxm.search_shows.return_value = items
    stub_sxm.get_channel.return_value = _sample_channel("octane")

    response = fetch(handler, "/api/shows/", query={"q": "howard", "channel_id": "37"})

    assert response.status == HTTPStatus.OK
    assert isinstance(response.body, bytes)
    assert json.loads(response.body) == [show_payload(item) for item in items]
    stub_sxm.get_channel.assert_awaited_once_with("37")


def test_shows_search_channel_filter_excludes_other_channels(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the shows route filter excluding the shows of other channels."""
    search = sample_json("shows_search.json")
    stub_sxm.search_shows.return_value = shows_api.search_entities(search, "show")
    stub_sxm.get_channel.return_value = _sample_channel("siriusxm-turbo")

    response = fetch(
        handler,
        "/api/shows/",
        query={"q": "howard", "channel_id": "turbo"},
    )

    assert response.status == HTTPStatus.OK
    assert isinstance(response.body, bytes)
    assert json.loads(response.body) == []


def test_shows_search_unknown_channel_filter_400(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the shows route rejecting an unknown channel filter."""
    stub_sxm.get_channel.return_value = None

    response = fetch(
        handler,
        "/api/shows/",
        query={"q": "howard", "channel_id": "bogus"},
    )

    assert response.status == HTTPStatus.BAD_REQUEST
    assert isinstance(response.body, bytes)
    assert b"No channel found" in response.body
    stub_sxm.search_shows.assert_not_awaited()


def test_shows_search_channel_lookup_failure_503(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the shows route when the channel lookup raises."""
    stub_sxm.get_channel.side_effect = RuntimeError("session gone")

    response = fetch(
        handler,
        "/api/shows/",
        query={"q": "howard", "channel_id": "octane"},
    )

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE
    stub_sxm.search_shows.assert_not_awaited()


def test_shows_by_channel_id_lists_channel_shows(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the shows route listing the shows of one channel."""
    search = sample_json("shows_search.json")
    items = shows_api.search_entities(search, "show")
    stub_sxm.get_channel_shows.return_value = items
    stub_sxm.get_channel.return_value = _sample_channel("octane")

    response = fetch(handler, "/api/shows/", query={"channel_id": "octane"})

    assert response.status == HTTPStatus.OK
    assert isinstance(response.body, bytes)
    assert json.loads(response.body) == [show_payload(item) for item in items]
    stub_sxm.search_shows.assert_not_awaited()
    assert stub_sxm.get_channel_shows.await_count == 1


def test_shows_by_channel_id_unknown_channel_400(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the shows route by channel_id for an unknown channel."""
    stub_sxm.get_channel.return_value = None

    response = fetch(handler, "/api/shows/", query={"channel_id": "bogus"})

    assert response.status == HTTPStatus.BAD_REQUEST
    stub_sxm.get_channel_shows.assert_not_awaited()


def test_shows_by_channel_id_returns_503_on_failure(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the shows route by channel_id when the listing fails."""
    stub_sxm.get_channel_shows.return_value = None
    stub_sxm.get_channel.return_value = _sample_channel("octane")

    response = fetch(handler, "/api/shows/", query={"channel_id": "octane"})

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_shows_by_channel_id_returns_503_when_sxm_raises(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the shows route by channel_id when the listing raises."""
    stub_sxm.get_channel_shows.side_effect = RuntimeError("boom")
    stub_sxm.get_channel.return_value = _sample_channel("octane")

    response = fetch(handler, "/api/shows/", query={"channel_id": "octane"})

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_show_detail_returns_show_with_episodes(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the show route serving a show with its episodes."""
    page = sample_json("show_page.json")
    entity = page["page"]["entity"]
    episodes = shows_api.page_entities(page, "episode-audio")
    stub_sxm.get_show.return_value = entity
    stub_sxm.get_show_episodes.return_value = episodes

    response = fetch(handler, f"/api/shows/{entity['id']}/")

    assert response.status == HTTPStatus.OK
    assert isinstance(response.body, bytes)
    assert json.loads(response.body) == show_detail_payload(entity, episodes)


def test_show_detail_unknown_show_404(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the show route for an unknown show."""
    stub_sxm.get_show.return_value = None

    response = fetch(handler, "/api/shows/bogus/")

    assert response.status == HTTPStatus.NOT_FOUND
    stub_sxm.get_show_episodes.assert_not_awaited()


def test_show_detail_episodes_failure_503(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the show route when its episodes cannot be fetched."""
    page = sample_json("show_page.json")
    stub_sxm.get_show.return_value = page["page"]["entity"]
    stub_sxm.get_show_episodes.return_value = None

    response = fetch(handler, "/api/shows/show-guid/")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_episodes_listing_requires_q_or_show_id(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> None:
    """Test the episodes route without a q, show_id or channel_id parameter."""
    response = fetch(handler, "/api/episodes/")

    assert response.status == HTTPStatus.BAD_REQUEST


def test_episodes_search_returns_episode_payloads(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episodes route searching episodes by q."""
    search = sample_json("shows_search.json")
    items = shows_api.search_entities(search, "episode-audio")
    stub_sxm.search_episodes.return_value = items

    response = fetch(handler, "/api/episodes/", query={"q": "howard"})

    assert response.status == HTTPStatus.OK
    assert isinstance(response.body, bytes)
    assert json.loads(response.body) == [episode_payload(item) for item in items]
    stub_sxm.search_episodes.assert_awaited_once_with("howard")
    stub_sxm.get_show_episodes.assert_not_awaited()


def test_episodes_by_show_id_lists_show_episodes(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episodes route listing the episodes of one show."""
    page = sample_json("show_page.json")
    items = shows_api.page_entities(page, "episode-audio")
    stub_sxm.get_show_episodes.return_value = items

    response = fetch(handler, "/api/episodes/", query={"show_id": "show-guid"})

    assert response.status == HTTPStatus.OK
    assert isinstance(response.body, bytes)
    assert json.loads(response.body) == [episode_payload(item) for item in items]
    stub_sxm.get_show_episodes.assert_awaited_once_with("show-guid")
    stub_sxm.search_episodes.assert_not_awaited()


def test_episodes_listing_returns_503_when_sxm_fails(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episodes route when the SXM search fails."""
    stub_sxm.search_episodes.return_value = None

    response = fetch(handler, "/api/episodes/", query={"q": "howard"})

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_episodes_search_filters_by_channel(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episodes route filtering a search by channel_id."""
    search = sample_json("shows_search.json")
    items = shows_api.search_entities(search, "episode-audio")
    stub_sxm.search_episodes.return_value = items
    stub_sxm.get_channel.return_value = _sample_channel("octane")

    response = fetch(
        handler,
        "/api/episodes/",
        query={"q": "howard", "channel_id": "octane"},
    )

    assert response.status == HTTPStatus.OK
    assert isinstance(response.body, bytes)
    assert json.loads(response.body) == [episode_payload(item) for item in items]
    stub_sxm.get_channel.assert_awaited_once_with("octane")


def test_episodes_by_channel_id_lists_channel_episodes(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episodes route listing the episodes of one channel."""
    search = sample_json("shows_search.json")
    items = shows_api.search_entities(search, "episode-audio")
    stub_sxm.get_channel_episodes.return_value = items
    stub_sxm.get_channel.return_value = _sample_channel("octane")

    response = fetch(handler, "/api/episodes/", query={"channel_id": "octane"})

    assert response.status == HTTPStatus.OK
    assert isinstance(response.body, bytes)
    assert json.loads(response.body) == [episode_payload(item) for item in items]
    stub_sxm.search_episodes.assert_not_awaited()
    stub_sxm.get_show_episodes.assert_not_awaited()
    assert stub_sxm.get_channel_episodes.await_count == 1


def test_episodes_by_channel_id_unknown_channel_400(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episodes route by channel_id for an unknown channel."""
    stub_sxm.get_channel.return_value = None

    response = fetch(handler, "/api/episodes/", query={"channel_id": "bogus"})

    assert response.status == HTTPStatus.BAD_REQUEST
    stub_sxm.get_channel_episodes.assert_not_awaited()


def test_episodes_by_channel_id_returns_503_on_failure(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episodes route by channel_id when the listing fails."""
    stub_sxm.get_channel_episodes.return_value = None
    stub_sxm.get_channel.return_value = _sample_channel("octane")

    response = fetch(handler, "/api/episodes/", query={"channel_id": "octane"})

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_episodes_by_channel_id_returns_503_when_sxm_raises(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episodes route by channel_id when the listing raises."""
    stub_sxm.get_channel_episodes.side_effect = RuntimeError("boom")
    stub_sxm.get_channel.return_value = _sample_channel("octane")

    response = fetch(handler, "/api/episodes/", query={"channel_id": "octane"})

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_episodes_by_show_id_filters_by_channel(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episodes route filtering the episodes of a show by channel_id."""
    page = sample_json("show_page.json")
    items = shows_api.page_entities(page, "episode-audio")
    stub_sxm.get_show_episodes.return_value = items
    stub_sxm.get_channel.return_value = _sample_channel("siriusxm-turbo")

    response = fetch(
        handler,
        "/api/episodes/",
        query={"show_id": "show-guid", "channel_id": "turbo"},
    )

    assert response.status == HTTPStatus.OK
    assert isinstance(response.body, bytes)
    assert json.loads(response.body) == []


def test_episodes_unknown_channel_filter_400(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episodes route rejecting an unknown channel filter."""
    stub_sxm.get_channel.return_value = None

    response = fetch(
        handler,
        "/api/episodes/",
        query={"q": "howard", "channel_id": "bogus"},
    )

    assert response.status == HTTPStatus.BAD_REQUEST
    assert isinstance(response.body, bytes)
    assert b"No channel found" in response.body
    stub_sxm.search_episodes.assert_not_awaited()


def test_episode_detail_returns_episode_payload(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode route serving one episode."""
    page = sample_json("episode_page.json")
    entity = page["page"]["entity"]
    stub_sxm.get_episode.return_value = {"entity": entity}

    response = fetch(handler, f"/api/episodes/{entity['id']}/")

    assert response.status == HTTPStatus.OK
    assert isinstance(response.body, bytes)
    assert json.loads(response.body) == episode_payload({"entity": entity})


def test_episode_detail_unknown_episode_404(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode route for an unknown episode."""
    stub_sxm.get_episode.return_value = None

    response = fetch(handler, "/api/episodes/bogus/")

    assert response.status == HTTPStatus.NOT_FOUND


def test_episode_playlist_served(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode-playlist route serving the playlist."""
    playlist = '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="/key/k"\nseg.aac\n'
    stub_sxm.get_episode_playlist.return_value = playlist

    response = fetch(handler, "/api/episodes/ep1/stream.m3u8")

    assert response.status == HTTPStatus.OK
    assert response.headers["Content-Type"] == "application/x-mpegURL"
    assert response.body == playlist.encode()


def test_episode_playlist_unknown_episode_404(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode-playlist route for an unknown episode."""
    stub_sxm.get_episode_playlist.return_value = None
    stub_sxm.get_episode.return_value = None

    response = fetch(handler, "/api/episodes/bogus/stream.m3u8")

    assert response.status == HTTPStatus.NOT_FOUND


def test_episode_playlist_failure_503(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode-playlist route when the playlist is unavailable."""
    page = sample_json("episode_page.json")
    stub_sxm.get_episode_playlist.return_value = None
    stub_sxm.get_episode.return_value = {"entity": page["page"]["entity"]}

    response = fetch(handler, "/api/episodes/ep1/stream.m3u8")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_episode_segment_proxied(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode-segment route proxying a segment."""
    stub_sxm.get_episode_segment.return_value = b"segment"

    response = fetch(handler, "/api/episodes/ep1/episode-1.aac")

    assert response.status == HTTPStatus.OK
    assert response.headers["Content-Type"] == "audio/x-aac"
    assert response.body == b"segment"
    stub_sxm.get_episode_segment.assert_awaited_once_with("ep1", "episode-1.aac")


def test_episode_segment_failure_503(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode-segment route when the segment is unavailable."""
    stub_sxm.get_episode_segment.return_value = None

    response = fetch(handler, "/api/episodes/ep1/episode-1.aac")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def encrypted_range(data: bytes, range_header: str) -> tuple[bytes, int]:
    # emulates the upstream CDN's single byte-range response
    """Parse a byte-range header into an encrypted range."""
    spec = range_header[len("bytes=") :]
    start_text, end_text = spec.split("-", 1)
    if start_text == "":
        start = max(len(data) - int(end_text), 0)
        end = len(data) - 1
    else:
        start = int(start_text)
        end = min(int(end_text), len(data) - 1) if end_text else len(data) - 1
    return data[start : end + 1], len(data)


def wire_episode_segments(stub_sxm: StubSXM, payloads: list[bytes]) -> dict[str, bytes]:
    """Wire episode segments into a stub SXM client."""
    page = sample_json("episode_page.json")
    stub_sxm.get_episode.return_value = {"entity": page["page"]["entity"]}
    uris = [f"episode-{i}.aac" for i in range(len(payloads))]
    encrypted = {
        uri: encrypt_segment(payload, i.to_bytes(16, "big"))
        for i, (uri, payload) in enumerate(zip(uris, payloads, strict=False))
    }
    stub_sxm.get_episode_playlist.return_value = (
        '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="/key/k"\n' + "\n".join(uris) + "\n"
    )
    stub_sxm.get_episode_segment.side_effect = lambda _episode_id, name: encrypted.get(
        name,
    )

    def ranged(
        _episode_id: str,
        name: str,
        range_header: str,
    ) -> tuple[bytes, int] | None:
        data = encrypted.get(name)
        if data is None:
            return None
        return encrypted_range(data, range_header)

    stub_sxm.get_episode_segment_range = AsyncMock(side_effect=ranged)
    stub_sxm.get_playback_key.return_value = STREAM_KEY
    return encrypted


def wire_episode_audio(stub_sxm: StubSXM, payload: bytes) -> dict[str, bytes]:
    """Wire episode audio into a stub SXM client."""
    return wire_episode_segments(stub_sxm, [payload])


def test_segment_audio_length_matches_full_decrypt() -> None:
    """Test segment_audio_length matching the fully decrypted length."""
    payload = adts_frames(3)
    ciphertext = encrypt_segment(payload, bytes(16))

    length = segment_audio_length(
        ciphertext[: 16 * 1024],
        ciphertext[-64:],
        len(ciphertext),
        STREAM_KEY,
        bytes(16),
    )

    assert length == len(payload)


def test_segment_audio_length_probes_large_segments() -> None:
    """Test segment_audio_length probing a segment larger than its prefix."""
    payload = adts_frames(50)
    ciphertext = encrypt_segment(payload, bytes(16))
    prefix = ciphertext[: 16 * 1024]
    assert len(prefix) < len(ciphertext)

    length = segment_audio_length(
        prefix,
        ciphertext[-64:],
        len(ciphertext),
        STREAM_KEY,
        bytes(16),
    )

    assert length == len(payload)


def test_episode_aac_stream_serves_decrypted_audio(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream serving the decrypted audio."""
    payload = adts_frames(3)
    wire_episode_audio(stub_sxm, payload)

    response = run_stream(handler, "/api/episodes/ep1/stream.aac")

    assert response.status == HTTPStatus.OK
    assert response.headers is not None
    assert response.headers["Content-Type"] == "audio/aac"
    assert response.headers["Content-Length"] == str(len(payload))
    assert response.headers["Accept-Ranges"] == "bytes"
    assert "filename=" in response.headers["Content-Disposition"]
    assert b"".join(response.chunks) == payload


def test_episode_aac_stream_joins_multiple_segments(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream joining multiple segments."""
    payloads = [adts_frames(1), adts_frames(2), adts_frames(3)]
    wire_episode_segments(stub_sxm, payloads)

    response = run_stream(handler, "/api/episodes/ep1/stream.aac")

    assert response.headers is not None
    assert response.headers["Content-Length"] == str(sum(map(len, payloads)))
    assert b"".join(response.chunks) == b"".join(payloads)


def test_episode_aac_stream_supports_byte_ranges(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream serving a byte range."""
    payload = adts_frames(3)
    wire_episode_audio(stub_sxm, payload)
    size = len(payload)

    response = run_stream(
        handler,
        "/api/episodes/ep1/stream.aac",
        headers={"Range": "bytes=10-19"},
    )

    assert response.status == HTTPStatus.PARTIAL_CONTENT
    assert response.headers is not None
    assert response.headers["Content-Range"] == f"bytes 10-19/{size}"
    assert response.headers["Content-Length"] == "10"
    assert b"".join(response.chunks) == payload[10:20]


def test_episode_aac_stream_range_crosses_segments(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream serving a range that crosses segments."""
    payloads = [adts_frames(1), adts_frames(2)]
    wire_episode_segments(stub_sxm, payloads)
    joined = b"".join(payloads)

    response = run_stream(
        handler,
        "/api/episodes/ep1/stream.aac",
        headers={"Range": "bytes=390-410"},
    )

    assert response.status == HTTPStatus.PARTIAL_CONTENT
    assert response.headers is not None
    assert response.headers["Content-Range"] == f"bytes 390-410/{len(joined)}"
    assert response.headers["Content-Length"] == "21"
    assert b"".join(response.chunks) == joined[390:411]


def test_episode_aac_stream_supports_suffix_ranges(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream serving a suffix range."""
    payload = adts_frames(3)
    wire_episode_audio(stub_sxm, payload)
    size = len(payload)

    response = run_stream(
        handler,
        "/api/episodes/ep1/stream.aac",
        headers={"Range": "bytes=-5"},
    )

    assert response.status == HTTPStatus.PARTIAL_CONTENT
    assert response.headers is not None
    assert response.headers["Content-Range"] == f"bytes {size - 5}-{size - 1}/{size}"
    assert b"".join(response.chunks) == payload[-5:]


def test_episode_aac_stream_rejects_unsatisfiable_ranges(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream rejecting an unsatisfiable range."""
    payload = adts_frames(1)
    wire_episode_audio(stub_sxm, payload)

    response = fetch(
        handler,
        "/api/episodes/ep1/stream.aac",
        headers={"Range": "bytes=99999-"},
    )

    assert response.status == HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE
    assert response.headers["Content-Range"] == f"bytes */{len(payload)}"


def test_episode_aac_stream_serves_icy_metadata_chunked(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream serving ICY metadata chunked."""
    payload = adts_frames(50)
    wire_episode_audio(stub_sxm, payload)

    response = run_stream(
        handler,
        "/api/episodes/ep1/stream.aac",
        headers={"Icy-MetaData": "1"},
    )

    assert response.headers is not None
    assert response.headers["Content-Type"] == "audio/aac"
    assert response.headers["icy-metaint"] == str(ICY_METAINT)
    assert "Content-Length" not in response.headers
    body = b"".join(response.chunks)
    assert b"StreamTitle=" in body
    assert len(body) > len(payload)


def test_episode_aac_stream_sizing_failure_503(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream when sizing its segments fails."""
    payload = adts_frames(1)
    wire_episode_audio(stub_sxm, payload)
    stub_sxm.get_episode_segment_range = AsyncMock(return_value=None)

    response = fetch(handler, "/api/episodes/ep1/stream.aac")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_episode_aac_stream_segment_failure_503(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream when a segment cannot be fetched."""
    payload = adts_frames(1)
    wire_episode_audio(stub_sxm, payload)
    stub_sxm.get_episode_segment = AsyncMock(return_value=None)

    response = fetch(handler, "/api/episodes/ep1/stream.aac")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_episode_aac_stream_reuses_plan(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream reusing its sizing plan."""
    payload = adts_frames(3)
    wire_episode_audio(stub_sxm, payload)

    first = run_stream(handler, "/api/episodes/ep1/stream.aac")
    assert b"".join(first.chunks) == payload

    stub_sxm.get_episode_playlist.reset_mock()
    stub_sxm.get_episode_segment_range.reset_mock()
    stub_sxm.get_episode_segment.reset_mock()
    second = run_stream(handler, "/api/episodes/ep1/stream.aac")

    assert b"".join(second.chunks) == payload
    # the sizing plan is reused; audio still streams from upstream
    stub_sxm.get_episode_playlist.assert_not_awaited()
    stub_sxm.get_episode_segment_range.assert_not_awaited()
    assert stub_sxm.get_episode_segment.await_count == 1


@pytest.mark.parametrize("drop_error", DROP_ERRORS)
def test_episode_aac_stream_disconnect_stops_writing(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
    drop_error: type[Exception],
) -> None:
    """Test the episode AAC stream stopping its writes when the listener hangs up."""
    wire_episode_segments(stub_sxm, [adts_frames(1)] * 3)

    # the listener hangs up after the first write
    response = run_stream(
        handler,
        "/api/episodes/ep1/stream.aac",
        writes_limit=1,
        drop_error=drop_error,
    )

    assert len(response.chunks) == 1


def test_episode_aac_stream_disconnect_before_the_response_starts(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream when the listener hangs up before it starts."""
    wire_episode_audio(stub_sxm, adts_frames(3))

    response = run_stream(handler, "/api/episodes/ep1/stream.aac", writes_limit=0)

    assert response.chunks == []


def test_episode_m4a_stream_unknown_episode_404(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode M4A stream for an unknown episode."""
    stub_sxm.get_episode.return_value = None

    response = fetch(handler, "/api/episodes/bogus/stream.m4a")

    assert response.status == HTTPStatus.NOT_FOUND


def test_episode_m4a_stream_remuxes_audio(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode M4A stream remuxing audio to its estimated length."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    proc = FakeTranscoder(chunks=[b"m4a-a", b"m4a-b"])

    with patch_transcoder(proc):
        response = run_stream(handler, "/api/episodes/ep1/stream.m4a")

    assert response.status == HTTPStatus.OK
    assert response.headers is not None
    assert response.headers["Content-Type"] == "audio/mp4"
    length = int(response.headers["Content-Length"])
    assert "filename=" in response.headers["Content-Disposition"]
    assert ".m4a" in response.headers["Content-Disposition"]
    body = b"".join(response.chunks)
    assert len(body) == length
    assert body.startswith(b"m4a-am4a-b")
    # the tail pads the estimate with a valid MP4 free box
    pad = body[len(b"m4a-am4a-b") :]
    assert int.from_bytes(pad[:4], "big") == len(pad)
    assert pad[4:8] == b"free"
    assert set(pad[8:]) <= {0}
    assert proc.finished


def test_episode_m4a_stream_chunked_when_plan_unavailable(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode M4A stream chunking when no plan is available."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    stub_sxm.get_episode_playlist.return_value = None
    proc = FakeTranscoder(chunks=[b"m4a-a", b"m4a-b"])

    with patch_transcoder(proc):
        response = run_stream(handler, "/api/episodes/ep1/stream.m4a")

    assert response.status == HTTPStatus.OK
    assert response.headers is not None
    assert "Content-Length" not in response.headers
    assert response.chunks == [b"m4a-a", b"m4a-b"]
    assert proc.finished


def test_episode_m4a_stream_remuxes_losslessly(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode M4A stream feeding decrypted audio to the remuxer."""
    payload = adts_frames(2)
    wire_episode_audio(stub_sxm, payload)
    proc = FakeTranscoder(chunks=[b"m4a"])

    with patch_transcoder(proc):
        run_stream(handler, "/api/episodes/ep1/stream.m4a")

    assert proc.feeded == [payload]


def test_episode_m4a_stream_does_not_interleave_icy(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode M4A stream not interleaving ICY blocks."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    proc = FakeTranscoder(chunks=[b"M" * (ICY_METAINT + 4000)])

    with patch_transcoder(proc):
        response = run_stream(
            handler,
            "/api/episodes/ep1/stream.m4a",
            headers=ICY_HEADERS,
        )

    assert response.headers is not None
    assert "icy-metaint" not in response.headers
    assert b"StreamTitle=" not in b"".join(response.chunks)


def test_episode_m4a_stream_dead_transcoder_503(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode M4A stream with a transcoder that produces no audio."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    proc = FakeTranscoder(chunks=[])

    with patch_transcoder(proc):
        response = fetch(handler, "/api/episodes/ep1/stream.m4a")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE
    assert proc.finished


def test_episode_mp3_stream_transcodes_audio(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode MP3 stream transcoding the audio."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    proc = FakeTranscoder(chunks=[b"mp3-a", b"mp3-b"])

    with patch_transcoder(proc):
        response = run_stream(handler, "/api/episodes/ep1/stream.mp3")

    assert response.status == HTTPStatus.OK
    assert response.headers is not None
    assert response.headers["Content-Type"] == "audio/mpeg"
    assert "Content-Length" not in response.headers
    assert "filename=" in response.headers["Content-Disposition"]
    assert response.chunks == [b"mp3-a", b"mp3-b"]
    assert proc.finished


def test_episode_mp3_stream_estimates_content_length(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode MP3 stream estimating its Content-Length."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    # a one-second episode: 256k follows from the stub's stream quality
    stub_sxm.get_episode.return_value["metadata"] = {"duration": 1000}
    proc = FakeTranscoder(chunks=[b"mp3-a", b"mp3-b"])

    with patch_transcoder(proc):
        response = run_stream(handler, "/api/episodes/ep1/stream.mp3")

    assert response.status == HTTPStatus.OK
    assert response.headers is not None
    length = int(response.headers["Content-Length"])
    assert length == estimate_mp3_size(1000, "256k")
    body = b"".join(response.chunks)
    assert len(body) == length
    assert body.startswith(b"mp3-amp3-b")
    # an MP3 pads its tail with zero bytes
    assert set(body[len(b"mp3-amp3-b") :]) <= {0}
    assert proc.finished


def test_episode_mp3_stream_icy_skips_estimated_length(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode MP3 stream skipping the estimated length with ICY."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    stub_sxm.get_episode.return_value["metadata"] = {"duration": 1000}
    proc = FakeTranscoder(chunks=[b"mp3-a", b"mp3-b"])

    with patch_transcoder(proc):
        response = run_stream(
            handler,
            "/api/episodes/ep1/stream.mp3",
            headers=ICY_HEADERS,
        )

    assert response.status == HTTPStatus.OK
    assert response.headers is not None
    assert "Content-Length" not in response.headers
    assert response.headers["icy-metaint"] == str(ICY_METAINT)
    assert proc.finished


def test_episode_mp3_stream_truncates_when_estimate_short(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test the episode MP3 stream truncating audio past a short estimate."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    # a one-millisecond duration estimates smaller than this fake audio
    stub_sxm.get_episode.return_value["metadata"] = {"duration": 1}
    proc = FakeTranscoder(chunks=[b"x" * 40000])

    with patch_transcoder(proc):
        response = run_stream(handler, "/api/episodes/ep1/stream.mp3")

    assert response.status == HTTPStatus.OK
    assert response.headers is not None
    length = int(response.headers["Content-Length"])
    body = b"".join(response.chunks)
    assert len(body) == length
    assert body == b"x" * length
    assert "estimated MP3 stream length was too short" in caplog.text
    assert proc.finished


def test_episode_mp3_stream_dead_transcoder_503(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode MP3 stream with a transcoder that produces no audio."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    proc = FakeTranscoder(chunks=[])

    with patch_transcoder(proc):
        response = fetch(handler, "/api/episodes/ep1/stream.mp3")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE
    assert proc.finished


def test_episodes_channel_id_exception_503(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episodes route when resolving the channel raises."""
    stub_sxm.get_channel.side_effect = RuntimeError("boom")

    response = fetch(handler, "/api/episodes/", query={"channel_id": "octane"})

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_episode_detail_exception_404(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode route when fetching the episode raises."""
    stub_sxm.get_episode.side_effect = RuntimeError("boom")

    response = fetch(handler, "/api/episodes/bogus/")

    assert response.status == HTTPStatus.NOT_FOUND


def test_episode_playlist_exception_404(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode-playlist route when the playlist fetch raises."""
    stub_sxm.get_episode_playlist.side_effect = RuntimeError("boom")
    stub_sxm.get_episode.return_value = None

    response = fetch(handler, "/api/episodes/bogus/stream.m3u8")

    assert response.status == HTTPStatus.NOT_FOUND


def test_episode_aac_unknown_episode_404(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream for an unknown episode."""
    stub_sxm.get_episode.return_value = None

    response = fetch(handler, "/api/episodes/bogus/stream.aac")

    assert response.status == HTTPStatus.NOT_FOUND


def test_episode_mp3_unknown_episode_404(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode MP3 stream for an unknown episode."""
    stub_sxm.get_episode.return_value = None

    response = fetch(handler, "/api/episodes/bogus/stream.mp3")

    assert response.status == HTTPStatus.NOT_FOUND


def test_episode_segment_exception_503(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode-segment route when the fetch raises."""
    stub_sxm.get_episode_segment.side_effect = RuntimeError("boom")

    response = fetch(handler, "/api/episodes/ep1/episode-1.aac")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_episode_playlist_exception_with_known_episode_503(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode-playlist route when the episode lookup raises."""
    sample_json("episode_page.json")
    stub_sxm.get_episode_playlist.side_effect = RuntimeError("boom")
    stub_sxm.get_episode.side_effect = RuntimeError("boom")

    response = fetch(handler, "/api/episodes/ep1/stream.m3u8")

    assert response.status == HTTPStatus.NOT_FOUND


def test_episode_aac_plan_playlist_exception_503(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream when planning the playlist raises."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    stub_sxm.get_episode_playlist.side_effect = RuntimeError("boom")

    response = fetch(handler, "/api/episodes/ep1/stream.aac")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_episode_aac_plan_malformed_playlist_503(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream when the playlist is malformed."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    # a media sequence line that is not an integer makes the parse raise
    stub_sxm.get_episode_playlist.return_value = (
        "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:not-a-number\n"
    )

    response = fetch(handler, "/api/episodes/ep1/stream.aac")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_episode_aac_plan_no_segments_503(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream when the playlist lists no segments."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    stub_sxm.get_episode_playlist.return_value = "#EXTM3U\n"

    response = fetch(handler, "/api/episodes/ep1/stream.aac")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_episode_aac_plan_segment_without_key_503(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream when a segment has no key line."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    stub_sxm.get_episode_playlist.return_value = "#EXTM3U\nepd-0.aac\n"

    response = fetch(handler, "/api/episodes/ep1/stream.aac")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_episode_aac_plan_key_fetch_exception_503(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream when the playback key fetch raises."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    stub_sxm.get_playback_key.side_effect = RuntimeError("boom")

    response = fetch(handler, "/api/episodes/ep1/stream.aac")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_episode_aac_plan_probe_exception_503(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream when a segment probe raises."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    stub_sxm.get_episode_segment_range = AsyncMock(side_effect=RuntimeError("boom"))

    response = fetch(handler, "/api/episodes/ep1/stream.aac")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_episode_aac_plan_probe_no_key_503(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream when a probed segment loses its key."""

    # the key-fetch loop sees a keyed segment, then the probe sees an
    # unkeyed one: a list that answers differently on its second pass
    class KeyThenUnkeyed(list[StreamSegment]):
        def __init__(self) -> None:
            super().__init__([StreamSegment(0, "episode-0.aac", "k", None)])
            self._passes = 0

        @override
        def __iter__(self) -> Iterator[StreamSegment]:
            self._passes += 1
            if self._passes == 1:
                return super().__iter__()
            return iter([StreamSegment(0, "episode-0.aac", None, None)])

    wire_episode_audio(stub_sxm, adts_frames(1))
    with patch(
        "sxm.api.http.episodes.parse_stream_playlist",
        return_value=KeyThenUnkeyed(),
    ):
        response = fetch(handler, "/api/episodes/ep1/stream.aac")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_episode_aac_plan_explicit_iv(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream probing a segment with an explicit IV."""
    payload = adts_frames(1)
    encrypted = encrypt_segment(payload, STREAM_IV)
    stub_sxm.get_episode.return_value = {
        "entity": sample_json("episode_page.json")["page"]["entity"],
    }
    stub_sxm.get_episode_playlist.return_value = stream_playlist(
        ["episode-0.aac"],
        iv_hex=STREAM_IV.hex(),
    )
    stub_sxm.get_episode_segment.side_effect = lambda _episode_id, name: encrypted

    def ranged(
        _episode_id: str,
        name: str,
        range_header: str,
    ) -> tuple[bytes, int] | None:
        return encrypted_range(encrypted, range_header)

    stub_sxm.get_episode_segment_range = AsyncMock(side_effect=ranged)
    stub_sxm.get_playback_key.return_value = STREAM_KEY

    response = run_stream(handler, "/api/episodes/ep1/stream.aac")

    assert b"".join(response.chunks) == payload


def test_episode_aac_plan_undecryptable_segment_503(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream when a segment cannot be decrypted."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    # a single byte is not a whole CBC block, so the probe cannot decrypt
    stub_sxm.get_episode_segment_range = AsyncMock(return_value=(b"x", 1))

    response = fetch(handler, "/api/episodes/ep1/stream.aac")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_episode_aac_plan_non_media_probe_error_503(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream wrapping a non-media probe failure."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    stub_sxm.get_episode_segment_range = AsyncMock(return_value=(b"x", 1))
    with patch(
        "sxm.api.http.episodes.segment_audio_length",
        side_effect=RuntimeError("boom"),
    ):
        response = fetch(handler, "/api/episodes/ep1/stream.aac")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_episode_aac_plan_no_audio_503(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream when every segment holds no audio."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    # a zero-length audio length for every segment leaves the total at zero
    with patch("sxm.api.http.episodes.segment_audio_length", return_value=0):
        response = fetch(handler, "/api/episodes/ep1/stream.aac")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_episode_aac_stream_empty_slice(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream serving an empty first slice."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    # the plan overstates the segment by one byte, so a range at the
    # overstated end yields nothing and the first pull is empty
    with patch("sxm.api.http.episodes.segment_audio_length", return_value=401):
        response = run_stream(
            handler,
            "/api/episodes/ep1/stream.aac",
            headers={"Range": "bytes=400-400"},
        )

    assert response.chunks == []


def test_episode_aac_stream_non_byte_range_serves_whole_file(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream serving the whole file on a non-byte range."""
    payload = adts_frames(1)
    wire_episode_audio(stub_sxm, payload)

    response = run_stream(
        handler,
        "/api/episodes/ep1/stream.aac",
        headers={"Range": "items=0-5"},
    )

    assert response.status == HTTPStatus.OK
    assert b"".join(response.chunks) == payload


def test_episode_aac_stream_segment_fetch_fails_mid_stream(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream logging when a later segment fetch fails."""
    payloads = [adts_frames(1), adts_frames(1)]
    wire_episode_segments(stub_sxm, payloads)
    stub_sxm.get_episode_segment.side_effect = [
        encrypt_segment(payloads[0], (0).to_bytes(16, "big")),
        RuntimeError("boom"),
    ]

    response = run_stream(handler, "/api/episodes/ep1/stream.aac")

    assert response.chunks == [payloads[0]]


def test_episode_aac_stream_key_fetch_fails_mid_stream(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream logging when a key fetch fails."""
    payloads = [adts_frames(1), adts_frames(1)]
    wire_episode_segments(stub_sxm, payloads)
    # the plan fetches one key per segment; the slice's second fetch raises
    calls = 0

    def key_fetch(_key_id: str) -> bytes:
        nonlocal calls
        calls += 1
        if calls > 2:
            msg = "boom"
            raise RuntimeError(msg)
        return STREAM_KEY

    stub_sxm.get_playback_key.side_effect = key_fetch

    response = run_stream(handler, "/api/episodes/ep1/stream.aac")

    assert response.chunks == [payloads[0]]


def test_episode_aac_stream_undecryptable_mid_stream(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream logging when a later segment decrypts badly."""
    payloads = [adts_frames(1), adts_frames(1)]
    wire_episode_segments(stub_sxm, payloads)
    stub_sxm.get_episode_segment.side_effect = [
        encrypt_segment(payloads[0], (0).to_bytes(16, "big")),
        b"x",  # one byte is not a whole CBC block
    ]

    response = run_stream(handler, "/api/episodes/ep1/stream.aac")

    assert response.chunks == [payloads[0]]


def test_episode_aac_stream_segment_without_key(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream when a plan segment has no key."""

    # the plan is built from a keyed segment, but the slice indexes an
    # unkeyed one, so the slice raises before fetching anything
    class KeyedThenUnkeyed(list[StreamSegment]):
        def __init__(self) -> None:
            super().__init__([StreamSegment(0, "episode-0.aac", "k", None)])

        @overload
        def __getitem__(self, index: SupportsIndex) -> StreamSegment: ...

        @overload
        def __getitem__(self, index: slice) -> list[StreamSegment]: ...

        @override
        def __getitem__(self, index: SupportsIndex | slice) -> Any:
            return StreamSegment(0, "episode-0.aac", None, None)

    wire_episode_audio(stub_sxm, adts_frames(1))
    with patch(
        "sxm.api.http.episodes.parse_stream_playlist",
        return_value=KeyedThenUnkeyed(),
    ):
        response = fetch(handler, "/api/episodes/ep1/stream.aac")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_episode_aac_stream_segment_fetch_none_mid_stream(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode AAC stream logging when a later segment fetch misses."""
    payloads = [adts_frames(1), adts_frames(1)]
    wire_episode_segments(stub_sxm, payloads)
    stub_sxm.get_episode_segment.side_effect = [
        encrypt_segment(payloads[0], (0).to_bytes(16, "big")),
        None,
    ]

    response = run_stream(handler, "/api/episodes/ep1/stream.aac")

    assert response.chunks == [payloads[0]]


def test_episode_m4a_stream_playlist_exception_chunked(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode M4A stream chunking when the playlist fetch raises."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    stub_sxm.get_episode_playlist.side_effect = RuntimeError("boom")
    proc = FakeTranscoder(chunks=[b"m4a-a", b"m4a-b"])

    with patch_transcoder(proc):
        response = run_stream(handler, "/api/episodes/ep1/stream.m4a")

    assert response.status == HTTPStatus.OK
    assert response.headers is not None
    assert "Content-Length" not in response.headers
    assert response.chunks == [b"m4a-a", b"m4a-b"]


def test_episode_m4a_stream_playlist_malformed_chunked(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode M4A stream chunking when the playlist is malformed."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    stub_sxm.get_episode_playlist.return_value = (
        "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:not-a-number\n"
    )
    proc = FakeTranscoder(chunks=[b"m4a-a", b"m4a-b"])

    with patch_transcoder(proc):
        response = run_stream(handler, "/api/episodes/ep1/stream.m4a")

    assert response.status == HTTPStatus.OK
    assert response.headers is not None
    assert "Content-Length" not in response.headers
    assert response.chunks == [b"m4a-a", b"m4a-b"]


def test_episode_m4a_stream_skips_unkeyed_segment(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode M4A stream skipping a segment with no key line."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    stub_sxm.get_episode_playlist.return_value = "#EXTM3U\nepisode-0.aac\n"
    proc = FakeTranscoder(chunks=[b"m4a-a"])

    with patch_transcoder(proc):
        response = run_stream(handler, "/api/episodes/ep1/stream.m4a")

    assert response.status == HTTPStatus.OK
    assert proc.feeded == []


def test_episode_m4a_stream_skips_missing_segment(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode M4A stream skipping a segment that cannot be fetched."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    stub_sxm.get_episode_segment = AsyncMock(return_value=None)
    proc = FakeTranscoder(chunks=[b"m4a-a"])

    with patch_transcoder(proc):
        response = run_stream(handler, "/api/episodes/ep1/stream.m4a")

    assert response.status == HTTPStatus.OK
    assert proc.feeded == []


def test_episode_m4a_stream_skips_missing_key(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode M4A stream skipping a segment whose key is missing."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    stub_sxm.get_playback_key = AsyncMock(return_value=None)
    proc = FakeTranscoder(chunks=[b"m4a-a"])

    with patch_transcoder(proc):
        response = run_stream(handler, "/api/episodes/ep1/stream.m4a")

    assert response.status == HTTPStatus.OK
    assert proc.feeded == []


def test_episode_m4a_stream_skips_undecryptable_segment(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the episode M4A stream skipping a segment that cannot decrypt."""
    wire_episode_audio(stub_sxm, adts_frames(1))
    stub_sxm.get_episode_segment = AsyncMock(return_value=b"x")
    proc = FakeTranscoder(chunks=[b"m4a-a"])

    with patch_transcoder(proc):
        response = run_stream(handler, "/api/episodes/ep1/stream.m4a")

    assert response.status == HTTPStatus.OK
    assert proc.feeded == []


def test_episode_plan_lock_reuses_lock(stub_sxm: StubSXM) -> None:
    """Test _plan_lock returning the same lock for a key."""
    episodes = EpisodesRequestHandler(cast("SXMClientAsync", stub_sxm))

    first = episodes._plan_lock(("ep1", "256k"))
    second = episodes._plan_lock(("ep1", "256k"))

    assert first is second


def test_episode_plan_concurrent_calls_share_one_build(stub_sxm: StubSXM) -> None:
    """Test concurrent _episode_plan calls building the plan once."""
    episodes = EpisodesRequestHandler(cast("SXMClientAsync", stub_sxm))
    wire_episode_audio(stub_sxm, adts_frames(1))

    async def scenario() -> None:
        first, second = await asyncio.gather(
            episodes._episode_plan("ep1"),
            episodes._episode_plan("ep1"),
        )
        assert first is second
        stub_sxm.get_episode_playlist.assert_awaited_once()

    asyncio.run(scenario())


def test_estimate_mp3_size_is_an_upper_bound() -> None:
    """Test estimate_mp3_size being an upper bound."""
    # 60 seconds at 256k is ~1.92MB; the estimate overshoots deliberately
    size = estimate_mp3_size(60000, "256k")
    assert size is not None
    assert 1920000 < size < 1920000 * 1.05
    # other bitrate spellings scale with the audio size
    smaller = estimate_mp3_size(60000, "128k")
    assert smaller is not None
    assert 960000 < smaller < 1920000
    assert estimate_mp3_size(None, "256k") is None
    assert estimate_mp3_size(0, "256k") is None
    assert estimate_mp3_size(60000, "bogus") is None


def test_estimate_m4a_size_is_an_upper_bound() -> None:
    """Test estimate_m4a_size being an upper bound."""
    size = estimate_m4a_size(1000000)
    assert size is not None
    assert 1000000 < size < 1000000 * 1.1
    assert estimate_m4a_size(None) is None
    assert estimate_m4a_size(0) is None


# ----------------------------------------------------------------------
# Phase 4 coverage: AvTranscoder, parse_byte_range, ICY edges
# ----------------------------------------------------------------------

from sxm.api.http.streaming import (  # noqa: E402
    AvTranscoder,
    StreamingMixin,
    parse_byte_range,
)
from tests._adts import adts_bytes  # noqa: E402


def _drain(encoder: AvTranscoder) -> bytes:
    """Drain an encoder's output queue until the `None` sentinel."""
    chunks = []
    while (item := encoder.output.get()) is not None:
        chunks.append(item)
    return b"".join(chunks)


def test_av_transcoder_m4a_remuxes_real_adts() -> None:
    """Test AvTranscoder remuxing real ADTS into fragmented M4A."""
    encoder = AvTranscoder("m4a")
    encoder.feed(adts_bytes(44100, 3))
    encoder.finish()

    data = _drain(encoder)
    assert data[4:8] == b"ftyp"
    assert len(data) > 0


def test_av_transcoder_mp3_transcodes_real_adts() -> None:
    """Test AvTranscoder transcoding real ADTS into MP3."""
    encoder = AvTranscoder("mp3", "256k")
    encoder.feed(adts_bytes(44100, 3))
    encoder.finish()

    data = _drain(encoder)
    assert len(data) > 0
    assert data[:2] in (b"ID", b"\xff\xfb")


def test_av_transcoder_run_failure_puts_sentinel() -> None:
    """Test AvTranscoder's run loop reporting a dead encoder via the sentinel."""
    # garbage that is not ADTS makes the demuxer fail; the run loop logs
    # and still puts the sentinel so the consumer stops draining
    encoder = AvTranscoder("m4a")
    encoder.feed(b"not adts")
    encoder.finish()

    assert _drain(encoder) == b""


@pytest.mark.parametrize(
    ("header", "size", "expected"),
    [
        ("bytes=-500", 10000, (9500, 9999)),
        ("bytes=0-", 10000, (0, 9999)),
        ("bytes=100-200", 10000, (100, 200)),
        ("bytes=100-99999", 10000, (100, 9999)),
        ("bytes=0-0", 10000, (0, 0)),
        ("items=0-100", 10000, None),
        ("bytes=1-2,3-4", 10000, None),
        ("bytes=--", 10000, None),
        ("bytes=abc-def", 10000, None),
        ("bytes=-xyz", 10000, None),
        ("bytes= -1", 10000, (9999, 9999)),
    ],
)
def test_parse_byte_range(
    header: str, size: int, expected: tuple[int, int] | None
) -> None:
    """Test parse_byte_range parsing headers."""
    assert parse_byte_range(header, size) == expected


@pytest.mark.parametrize(
    ("header", "size"),
    [
        ("bytes=-0", 10000),
        ("bytes=-500", 0),
        ("bytes=10000-", 10000),
        ("bytes=200-100", 10000),
        ("bytes=0-", 0),
    ],
)
def test_parse_byte_range_unsatisfiable(header: str, size: int) -> None:
    """Test parse_byte_range raising for unsatisfiable ranges."""
    with pytest.raises(ValueError, match="unsatisfiable range"):
        parse_byte_range(header, size)


def test_stream_headers_with_genre() -> None:
    """Test _stream_headers including the genre."""
    mixin = StreamingMixin()
    headers = mixin._stream_headers(
        stub_request("/api/channels/octane/live.aac"),
        "Octane",
        "rock",
        "audio/aac",
    )
    assert headers["icy-genre"] == "rock"


def test_stream_headers_without_genre() -> None:
    """Test _stream_headers omitting a missing genre."""
    mixin = StreamingMixin()
    headers = mixin._stream_headers(
        stub_request("/api/channels/octane/live.aac"),
        "Octane",
        None,
        "audio/aac",
    )
    assert "icy-genre" not in headers


def test_stream_headers_icy_disabled() -> None:
    """Test _stream_headers skipping icy-metaint when icy is off."""
    mixin = StreamingMixin()
    headers = mixin._stream_headers(
        stub_request("/api/channels/octane/live.aac", headers=ICY_HEADERS),
        "Octane",
        "rock",
        "audio/mpeg",
        icy=False,
    )
    assert "icy-metaint" not in headers


async def _failing_fetch() -> str:
    msg = "now playing fetch failed"
    raise RuntimeError(msg)


async def _empty_fetch() -> str:
    return ""


def test_icy_stream_title_falls_back_on_fetch_error() -> None:
    """Test _icy_stream_title falling back when the fetch raises."""

    async def scenario() -> str:
        mixin = StreamingMixin()
        mixin._icy_titles = {}
        return await mixin._icy_stream_title("octane", _failing_fetch, "Octane")

    assert asyncio.run(scenario()) == "Octane"


def test_icy_stream_title_falls_back_on_empty_fetch() -> None:
    """Test _icy_stream_title falling back when the fetch is empty."""

    async def scenario() -> str:
        mixin = StreamingMixin()
        mixin._icy_titles = {}
        return await mixin._icy_stream_title("octane", _empty_fetch, "Octane")

    assert asyncio.run(scenario()) == "Octane"


def test_icy_stream_title_uses_fetch_result() -> None:
    """Test _icy_stream_title using the fetched title."""

    async def scenario() -> str:
        mixin = StreamingMixin()
        mixin._icy_titles = {}
        return await mixin._icy_stream_title(
            "octane", lambda: asyncio.sleep(0, result="Artist - Song"), "Octane"
        )

    assert asyncio.run(scenario()) == "Artist - Song"


def test_icy_stream_title_serves_cached_title() -> None:
    """Test _icy_stream_title serving a fresh cached title."""

    async def scenario() -> str:
        mixin = StreamingMixin()
        mixin._icy_titles = {"octane": (1e9, "Cached Title")}
        return await mixin._icy_stream_title("octane", _failing_fetch, "Octane")

    # the cache stamp is far in the future, so it is fresh
    assert asyncio.run(scenario()) == "Cached Title"


def test_icy_block_truncates_long_titles() -> None:
    """Test _icy_block truncating a title past the maximum units."""

    async def scenario() -> bytes:
        mixin = StreamingMixin()
        mixin._icy_titles = {}
        return await mixin._icy_block(
            "octane",
            lambda: asyncio.sleep(0, result="X" * 5000),
            "Octane",
        )

    block = asyncio.run(scenario())
    assert block[0] == 255
    assert len(block) == 1 + 255 * 16


async def _single_chunk(data: bytes) -> AsyncIterator[bytes]:
    yield data


async def _shrink_then_chunk(first: bytes, second: bytes) -> AsyncIterator[bytes]:
    yield first
    # shrinking the boundary below the accumulated `since` makes the next
    # slice empty, exercising the `if part:` false branch
    streaming_module.ICY_METAINT = len(first)  # type: ignore[ty:invalid-assignment]
    yield second


def test_iter_icy_empty_part_at_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test _iter_icy skipping an empty part when the boundary shrinks."""
    monkeypatch.setattr("sxm.api.http.streaming.ICY_METAINT", 8)

    async def scenario() -> list[bytes]:
        mixin = StreamingMixin()
        mixin._icy_titles = {}
        return [
            part
            async for part in mixin._iter_icy(
                "octane",
                _failing_fetch,
                "Octane",
                _shrink_then_chunk(b"A" * 4, b"B" * 2),
            )
        ]

    chunks = asyncio.run(scenario())
    assert chunks[0] == b"A" * 4
    assert chunks[1][0] == (len("StreamTitle='Octane';") + 15) // 16
    assert chunks[2] == b"B" * 2
    assert len(chunks) == 3


def test_serve_transcoded_pads_to_content_length() -> None:
    """Test _serve_transcoded padding a short stream to its Content-Length."""
    # a chunk longer than the remaining estimate is truncated and the
    # warning fires (streaming.py:516-524)
    proc = FakeTranscoder(chunks=[b"x" * 1000, b"y" * 1000])

    async def scenario() -> web.StreamResponse:
        with (
            patch("sxm.api.http.streaming.AvTranscoder", return_value=proc),
            patch("sxm.api.http.web.StreamResponse", FakeStreamResponse),
        ):
            handler = ChannelsRequestHandler(cast("SXMClientAsync", StubSXM()))
            return await handler._serve_transcoded(
                stub_request("/api/episodes/ep1/stream.mp3"),
                name="Ep1",
                genre=None,
                content_type="audio/mpeg",
                label="MP3",
                kind="mp3",
                bitrate="256k",
                audio_factory=lambda: _single_chunk(b"x" * 1000),
                content_length=1000,
                icy=None,
            )

    response = asyncio.run(scenario())
    assert isinstance(response, FakeStreamResponse)
    assert b"".join(response.chunks) == b"x" * 1000


# ----------------------------------------------------------------------
# Phase 4 coverage: channels precache / error edges
# ----------------------------------------------------------------------


def test_set_active_cancels_existing_task(stub_sxm: StubSXM) -> None:
    """Test _set_active cancelling the previous precache task."""

    async def scenario() -> None:
        handler = ChannelsRequestHandler(
            cast("SXMClientAsync", stub_sxm), precache=True
        )
        handler._cache_task = asyncio.create_task(asyncio.sleep(60))
        handler._set_active("bpm", "#EXTM3U\nlive/bpm-guid/primary/0001.aac\n")
        assert handler._active_channel_id == "bpm"
        assert handler._cache_task is not None
        await handler.cleanup()

    asyncio.run(scenario())


def test_cache_playlist_chunks_stops_at_deadline(
    channels_handler: ChannelsRequestHandler, stub_sxm: StubSXM
) -> None:
    """Test _cache_playlist_chunks returning when the window ends."""
    stub_sxm.get_segment.return_value = b"aac"

    async def scenario() -> None:
        with patch("sxm.api.http.channels.sleep", _fast_sleep):
            await channels_handler._cache_playlist_chunks(
                "octane",
                0.0,
                ["live/octane-guid/primary/0001.aac"],
            )
        assert channels_handler._aac_cache == {}

    asyncio.run(scenario())


def test_cache_playlist_chunks_waits_for_cache_pressure(
    channels_handler: ChannelsRequestHandler, stub_sxm: StubSXM
) -> None:
    """Test _cache_playlist_chunks waiting while the cache is full."""
    stub_sxm.get_segment.return_value = b"aac"
    channels_handler._aac_cache = {f"live/guid/{i}.aac": b"x" for i in range(11)}
    sleep_calls: list[float] = []

    async def recording_sleep(delay: float) -> None:
        sleep_calls.append(delay)
        if len(sleep_calls) >= 2:
            raise asyncio.CancelledError

    async def scenario() -> None:
        with (
            patch("sxm.api.http.channels.sleep", recording_sleep),
            pytest.raises(asyncio.CancelledError),
        ):
            await channels_handler._cache_playlist_chunks(
                "octane",
                1e9,
                ["live/octane-guid/primary/0001.aac"],
            )

    asyncio.run(scenario())
    assert sleep_calls == [1, 1]


def test_cache_playlist_chunks_caches_segments(
    channels_handler: ChannelsRequestHandler, stub_sxm: StubSXM
) -> None:
    """Test _cache_playlist_chunks caching fetched segments."""
    stub_sxm.get_segment.return_value = b"aac"

    async def scenario() -> None:
        with patch("sxm.api.http.channels.sleep", _fast_sleep):
            await channels_handler._cache_playlist_chunks(
                "octane",
                1e9,
                ["#EXTM3U", "live/octane-guid/primary/0001.aac"],
            )

    asyncio.run(scenario())
    assert channels_handler._aac_cache == {"live/octane-guid/primary/0001.aac": b"aac"}


def test_cache_playlist_returns_when_deactivated(
    channels_handler: ChannelsRequestHandler, stub_sxm: StubSXM
) -> None:
    """Test _cache_playlist returning once the channel is deactivated."""
    stub_sxm.get_playlist.return_value = None
    stub_sxm.get_segment.return_value = b"aac"
    channels_handler._active_channel_id = "octane"

    sleep_calls = 0

    async def recording_sleep(_delay: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls > 2:
            channels_handler._active_channel_id = "other"

    async def scenario() -> None:
        with patch("sxm.api.http.channels.sleep", recording_sleep):
            await channels_handler._cache_playlist(
                "octane",
                ["live/octane-guid/primary/0001.aac"],
            )

    asyncio.run(scenario())


def test_cache_playlist_refreshes_playlist(
    channels_handler: ChannelsRequestHandler, stub_sxm: StubSXM
) -> None:
    """Test _cache_playlist refreshing the playlist when it resolves."""
    playlists = iter([None, "#EXTM3U\nlive/b.aac\n"])

    def next_playlist(*_args: object, **_kwargs: object) -> str | None:
        return next(playlists, None)

    stub_sxm.get_playlist.side_effect = next_playlist
    stub_sxm.get_segment.return_value = b"aac"
    channels_handler._active_channel_id = "octane"
    calls = 0

    async def recording_sleep(_delay: float) -> None:
        nonlocal calls
        calls += 1
        if calls > 6:
            channels_handler._active_channel_id = "other"
            raise asyncio.CancelledError

    async def scenario() -> None:
        with (
            patch("sxm.api.http.channels.sleep", recording_sleep),
            pytest.raises(asyncio.CancelledError),
        ):
            await channels_handler._cache_playlist(
                "octane",
                ["live/octane-guid/primary/0001.aac"],
            )

    asyncio.run(scenario())
    assert channels_handler._playlist_cache["octane"] == "#EXTM3U\nlive/b.aac\n"


def test_cache_playlist_chunks_skips_missing_segments(
    channels_handler: ChannelsRequestHandler, stub_sxm: StubSXM
) -> None:
    """Test _cache_playlist_chunks skipping a segment fetch that returns None."""
    stub_sxm.get_segment.return_value = None

    async def scenario() -> None:
        with patch("sxm.api.http.channels.sleep", _fast_sleep):
            await channels_handler._cache_playlist_chunks(
                "octane",
                1e9,
                ["live/octane-guid/primary/0001.aac"],
            )
        assert channels_handler._aac_cache == {}

    asyncio.run(scenario())


def test_cache_playlist_exits_when_inactive(
    channels_handler: ChannelsRequestHandler, stub_sxm: StubSXM
) -> None:
    """Test _cache_playlist returning when the channel is not active."""
    channels_handler._active_channel_id = "other"

    async def scenario() -> None:
        await channels_handler._cache_playlist(
            "octane",
            ["live/octane-guid/primary/0001.aac"],
        )
        stub_sxm.get_playlist.assert_not_awaited()
        stub_sxm.get_segment.assert_not_awaited()

    asyncio.run(scenario())


def test_fetch_segment_returns_none_on_retrieval_exception(
    channels_handler: ChannelsRequestHandler, stub_sxm: StubSXM
) -> None:
    """Test _fetch_segment returning None on a SegmentRetrievalException."""
    stub_sxm.get_segment.side_effect = SegmentRetrievalException("lapsed")

    async def scenario() -> bytes | None:
        return await channels_handler._fetch_segment("live/x/0001.aac", "octane")

    assert asyncio.run(scenario()) is None


def test_get_playlist_chunk_deletes_cache_hit(
    channels_handler: ChannelsRequestHandler, stub_sxm: StubSXM
) -> None:
    """Test _get_playlist_chunk deleting a cache hit."""
    channels_handler._aac_cache["live/x/0001.aac"] = b"cached"

    async def scenario() -> bytes | None:
        return await channels_handler._get_playlist_chunk("live/x/0001.aac", "octane")

    assert asyncio.run(scenario()) == b"cached"
    assert "live/x/0001.aac" not in channels_handler._aac_cache
    stub_sxm.get_segment.assert_not_awaited()


def test_get_playlist_deletes_playlist_cache_hit(
    channels_handler: ChannelsRequestHandler, stub_sxm: StubSXM
) -> None:
    """Test _get_playlist deleting a playlist cache hit."""
    channels_handler._playlist_cache["octane"] = "#EXTM3U\nlive/x.aac\n"

    async def scenario() -> str | None:
        return await channels_handler._get_playlist("octane")

    assert asyncio.run(scenario()) == "#EXTM3U\nlive/x.aac\n"
    assert "octane" not in channels_handler._playlist_cache
    stub_sxm.get_playlist.assert_not_awaited()


def test_fetch_title_returns_empty_without_payload(
    channels_handler: ChannelsRequestHandler, stub_sxm: StubSXM
) -> None:
    """Test _fetch_title returning empty when now-playing has no payload."""
    stub_sxm.get_now_playing.return_value = {"items": []}

    async def scenario() -> str:
        with patch("sxm.api.http.channels.now_playing_payload", return_value=None):
            return await channels_handler._fetch_title(
                cast("XMChannel", fake_channel())
            )

    assert asyncio.run(scenario()) == ""


def test_iter_audio_waits_when_playlist_unavailable(
    channels_handler: ChannelsRequestHandler, stub_sxm: StubSXM
) -> None:
    """Test _iter_audio sleeping and retrying when the playlist is None."""
    playlists = iter([None])

    def next_playlist(*_args: object, **_kwargs: object) -> str | None:
        return next(playlists, "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:abc\nlive/x.aac\n")

    stub_sxm.get_playlist.side_effect = next_playlist
    stub_sxm.get_segment.return_value = b"aac"
    stub_sxm.get_playback_key.return_value = STREAM_KEY
    calls = 0

    async def recording_sleep(_delay: float) -> None:
        nonlocal calls
        calls += 1
        if calls > 3:
            raise CancelledError

    async def scenario() -> None:
        with (
            patch("sxm.api.http.channels.sleep", recording_sleep),
            pytest.raises(CancelledError),
        ):
            await _drain_audio(channels_handler, "octane")

    asyncio.run(scenario())


async def _drain_audio(handler: ChannelsRequestHandler, channel_id: str) -> list[bytes]:
    """Collect one `_iter_audio` pass into a list."""
    return [chunk async for chunk in handler._iter_audio(channel_id)]


def test_iter_audio_skips_segment_with_missing_key(
    channels_handler: ChannelsRequestHandler, stub_sxm: StubSXM
) -> None:
    """Test _iter_audio skipping a segment whose key fetch returns None."""
    uris, segments = encrypted_segments([adts_frames(1)])
    stub_sxm.get_playlist.return_value = stream_playlist(uris, iv_hex=STREAM_IV.hex())
    stub_sxm.get_segment.side_effect = by_path(segments)
    stub_sxm.get_playback_key.return_value = None
    calls = 0

    async def recording_sleep(_delay: float) -> None:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise CancelledError

    async def scenario() -> list[bytes]:
        with (
            patch("sxm.api.http.channels.sleep", recording_sleep),
            pytest.raises(CancelledError),
        ):
            return await _drain_audio(channels_handler, "octane")
        return []

    assert asyncio.run(scenario()) == []


def test_segment_route_reports_air_time(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the segment route reporting the air time when configured."""
    reported: list[tuple[str, float, str]] = []
    stub_sxm.get_segment.return_value = b"audio-bytes"
    stub_sxm.segment_air_time.return_value = 1797468238.0

    def report(tail: str, air: float, channel_id: str) -> None:
        reported.append((tail, air, channel_id))

    apis = make_apis(
        cast("SXMClientAsync", stub_sxm), precache=False, on_segment=report
    )
    dispatch = make_http_dispatcher(apis)

    response = fetch(dispatch, "/api/channels/octane/live/octane-guid/primary/0001.aac")

    assert response.status == HTTPStatus.OK
    assert reported == [("live/octane-guid/primary/0001.aac", 1797468238.0, "octane")]
    assert stub_sxm.segment_air_time.call_count == 1


def test_segment_route_skips_air_time_when_none(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    stub_sxm: StubSXM,
) -> None:
    """Test the segment route skipping the callback when air time is None."""
    reported: list[tuple[str, float, str]] = []
    stub_sxm.get_segment.return_value = b"audio-bytes"
    stub_sxm.segment_air_time.return_value = None

    def report(tail: str, air: float, channel_id: str) -> None:
        reported.append((tail, air, channel_id))

    apis = make_apis(
        cast("SXMClientAsync", stub_sxm), precache=False, on_segment=report
    )
    dispatch = make_http_dispatcher(apis)

    response = fetch(dispatch, "/api/channels/octane/live/octane-guid/primary/0001.aac")

    assert response.status == HTTPStatus.OK
    assert reported == []
