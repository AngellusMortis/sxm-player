"""Tests for `sxm.api.xtra`: XTRA channel playback and clip stitching."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from sxm.api import xtra
from sxm.api.xtra import XtraPlaybackState
from sxm.models import QualitySize, XMChannel

if TYPE_CHECKING:
    from collections.abc import Callable

    import pytest


class FakeSession:
    # minimal SXMSession stand-in: records every call and answers with
    # the response (or callable) the test wired in
    """Fake session recording requests for the xtra tests."""

    def __init__(
        self,
        request_response: httpx.Response
        | Callable[[str, str, dict[str, Any] | None], httpx.Response]
        | None = None,
        get_response: httpx.Response | Callable[[str], httpx.Response] | None = None,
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

    async def get(self, url: str) -> httpx.Response | None:
        """Record a GET and return a canned response."""
        self.calls.append(("get", url))
        if callable(self.get_response):
            return self.get_response(url)  # type: ignore[ty:invalid-explicit-return]
        return self.get_response


def fake_session(
    request_response: httpx.Response
    | Callable[[str, str, dict[str, Any] | None], httpx.Response]
    | None = None,
    get_response: httpx.Response | Callable[[str], httpx.Response] | None = None,
) -> Any:  # noqa: ANN401
    """Provide a fake session for the xtra tests."""
    return FakeSession(request_response=request_response, get_response=get_response)


def xtra_channel() -> XMChannel:
    """Build an XTRA channel."""
    return XMChannel(
        guid="xtra-guid",
        id="octane-top-hits",
        name="Octane Top Hits",
        short_description="",
        medium_description="",
        is_available=True,
        is_favorite=False,
        is_mature=False,
        ip_only=True,
        channel_number=17,
        images=[],
        is_xtra=True,
    )


def adts_frames(count: int, frame_len: int = 400) -> bytes:
    # each frame is a 7-byte adts header whose length field spans the same
    # bytes the sync finder reads
    """Build ADTS frames for an encrypted segment."""
    header = bytearray([0xFF, 0xF1, 0x50, 0x80, 0x00, 0x1F, 0xFC])
    header[3] = (header[3] & 0xFC) | ((frame_len >> 11) & 0x03)
    header[4] = (frame_len >> 3) & 0xFF
    header[5] = (header[5] & 0x1F) | ((frame_len & 0x07) << 5)
    return (bytes(header) + b"\x00" * (frame_len - 7)) * count


def encrypt_segment(payload: bytes, iv: bytes, key: bytes) -> bytes:
    """Encrypt a segment payload for a clip."""
    pad = 16 - len(payload) % 16
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return encryptor.update(payload + bytes([pad]) * pad) + encryptor.finalize()


KEY = bytes(range(16))


def stream_with(
    urls: list[dict[str, Any]],
    stream_id: str = "clip-1",
) -> dict[str, Any]:
    """Build a tune/peek stream entry."""
    return {"id": stream_id, "urls": urls}


def tune_response(
    streams: list[dict[str, Any]],
    token: str | None = None,
) -> httpx.Response:
    """Build a tune response carrying the given streams."""
    body: dict[str, Any] = {"streams": streams}
    if token is not None:
        body["sequenceToken"] = token
    return httpx.Response(200, json=body)


def clip_master(variant: str = "clip_256k.m3u8") -> str:
    """Build a clip master playlist listing one variant."""
    return f"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=281600\n{variant}\n"


def clip_playlist(names: list[str], key_id: str = "key-1") -> str:
    """Build a clip variant playlist with one segment per name."""
    lines = [
        "#EXTM3U",
        f'#EXT-X-KEY:METHOD=AES-128,URI="/playback/key/v1/{key_id}"',
    ]
    for name in names:
        lines.append("#EXTINF:10.0,")
        lines.append(name)
    return "\n".join(lines)


def clip_get(
    master: str,
    playlist: str,
    segments: dict[str, bytes] | None = None,
) -> Callable[[str], httpx.Response]:
    """Build a GET responder serving a clip's master, playlist and segments."""
    segments = segments or {}

    def respond(url: str) -> httpx.Response:
        if (
            url.endswith(".m3u8")
            and "256k" not in url
            and "96k" not in url
            and "64k" not in url
        ):
            return httpx.Response(200, text=master)
        if url.endswith(".m3u8"):
            return httpx.Response(200, text=playlist)
        return httpx.Response(200, content=segments.get(url.rsplit("/", 1)[-1], b""))

    return respond


# ----------------------------------------------------------------------
# segment_url
# ----------------------------------------------------------------------


def test_segment_url_uses_preferred_channel_state() -> None:
    """Test segment_url resolving through the preferred channel's state."""
    states = {"guid-1": XtraPlaybackState(), "guid-2": XtraPlaybackState()}
    states["guid-1"].bases["clip-1"] = "https://cdn.test/clip-1"
    states["guid-2"].bases["clip-1"] = "https://cdn.test/other"

    state, url = xtra.segment_url(states, "xtra/clip-1/seg.aac", channel="guid-1")

    assert state is states["guid-1"]
    assert url == "https://cdn.test/clip-1/seg.aac"


def test_segment_url_rejects_wrong_part_count() -> None:
    """Test segment_url rejecting a path without three parts."""
    assert xtra.segment_url({}, "xtra/clip-1") == (None, None)


def test_segment_url_returns_none_when_no_state_holds_the_clip() -> None:
    """Test segment_url returning None when no state holds the clip."""
    states = {"guid-1": XtraPlaybackState()}

    assert xtra.segment_url(states, "xtra/clip-1/seg.aac") == (None, None)


def test_segment_url_falls_back_to_first_state_holding_the_clip() -> None:
    """Test segment_url searching other states when the preferred one misses."""
    states = {"guid-1": XtraPlaybackState(), "guid-2": XtraPlaybackState()}
    states["guid-2"].bases["clip-1"] = "https://cdn.test/other"

    state, url = xtra.segment_url(states, "xtra/clip-1/seg.aac", channel="guid-1")

    assert state is states["guid-2"]
    assert url == "https://cdn.test/other/seg.aac"


# ----------------------------------------------------------------------
# _track_item / _live_payload
# ----------------------------------------------------------------------


def test_track_item_returns_first_whole_track_item() -> None:
    """Test _track_item picking the first xtra-channel-track item."""
    stream = {
        "metadata": {
            "xtra": {
                "items": [
                    {"type": "xtra-channel-interstitial", "id": "i1", "name": "Ad"},
                    {
                        "type": "xtra-channel-track",
                        "id": "t1",
                        "name": "Song",
                        "artistName": "Artist",
                    },
                ],
            },
        },
    }

    item = xtra._track_item(stream)

    assert item is not None
    assert item["id"] == "t1"


def test_live_payload_returns_none_without_epoch_wall() -> None:
    """Test _live_payload returning None before the timeline starts."""
    state = XtraPlaybackState()
    state.clips.append(
        {"item": {"id": "t1", "name": "Song"}, "start": 0.0, "duration": 10.0},
    )

    assert xtra._live_payload(xtra_channel(), state, 0) is None


def test_live_payload_skips_clips_without_items() -> None:
    """Test _live_payload skipping clips that carry no whole-track item."""
    state = XtraPlaybackState()
    state.epoch_wall = 1_700_000_000.0
    state.clips.append({"item": None, "start": 0.0, "duration": 10.0})

    assert xtra._live_payload(xtra_channel(), state, 0) is None


def test_live_payload_builds_cut_markers() -> None:
    """Test _live_payload building timestamped cut markers."""
    state = XtraPlaybackState()
    state.epoch_wall = 1_700_000_000.0
    state.clips.append(
        {
            "item": {"id": "t1", "name": "Song", "artistName": "Artist"},
            "start": 5.0,
            "duration": 10.0,
        },
    )

    payload = xtra._live_payload(xtra_channel(), state, 0)

    assert payload is not None
    assert payload["type"] == "channel-xtra"
    assert payload["items"][0]["id"] == "t1"
    assert payload["items"][0]["cutFlags"] == ["SONG"]


# ----------------------------------------------------------------------
# get_playlist
# ----------------------------------------------------------------------


def test_get_playlist_returns_none_when_tune_fails() -> None:
    """Test get_playlist returning None when the initial tune fails."""
    session = fake_session(request_response=httpx.Response(500))

    assert (
        asyncio.run(
            xtra.get_playlist(
                session,
                XtraPlaybackState(),
                xtra_channel(),
                quality=QualitySize.LARGE_256k,
                update_handler=None,
            ),
        )
        is None
    )


def test_get_playlist_notifies_handler_for_new_clips() -> None:
    """Test get_playlist forwarding synthesized live data to the handler."""

    def request_response(_m: str, _p: str, _b: dict[str, Any] | None) -> httpx.Response:
        stream = stream_with(
            [{"url": "https://cdn.test/master.m3u8", "isPrimary": True}],
        )
        stream["metadata"] = {
            "xtra": {
                "items": [
                    {
                        "type": "xtra-channel-track",
                        "id": "t1",
                        "name": "Song",
                        "artistName": "Artist",
                    },
                ],
            },
        }
        return tune_response([stream], token="tok")

    session = fake_session(
        request_response=request_response,
        get_response=clip_get(clip_master(), clip_playlist(["seg.aac"])),
    )
    state = XtraPlaybackState()
    seen: list[dict[str, Any]] = []
    # a distinct pre-seeded clip: the tune's clip-1 must stay queueable,
    # or `ingest` dedupes it and the tune reports zero new streams
    state.clips.append(
        {
            "id": "clip-0",
            "item": {"id": "t0", "name": "Earlier", "artistName": "Artist"},
            "start": 0.0,
            "duration": 10.0,
        },
    )
    state.notified_clips = 0

    playlist = asyncio.run(
        xtra.get_playlist(
            session,
            state,
            xtra_channel(),
            quality=QualitySize.LARGE_256k,
            update_handler=seen.append,
        ),
    )

    assert playlist is not None
    assert state.notified_clips == len(state.clips)
    assert seen[-1]["type"] == "channel-xtra"
    assert [item["id"] for item in seen[-1]["items"]] == ["t0", "t1"]


def test_get_playlist_returns_none_when_buffering_fails() -> None:
    """Test get_playlist returning None when no clips can be buffered."""
    session = fake_session(
        request_response=lambda _m, _p, _b: tune_response([]),
    )
    state = XtraPlaybackState()
    state.tuned = True

    assert (
        asyncio.run(
            xtra.get_playlist(
                session,
                state,
                xtra_channel(),
                quality=QualitySize.LARGE_256k,
                update_handler=None,
            ),
        )
        is None
    )


def test_get_playlist_returns_none_for_zero_duration_timeline() -> None:
    """Test get_playlist returning None when no audio has been appended."""

    def request_response(
        _m: str,
        path: str,
        _b: dict[str, Any] | None,
    ) -> httpx.Response:
        if "peek" in path:
            return tune_response([])
        return tune_response(
            [stream_with([{"url": "https://cdn.test/master.m3u8", "isPrimary": True}])],
            token="tok",
        )

    session = fake_session(
        request_response=request_response,
        get_response=clip_get(
            clip_master(),
            clip_playlist(["seg.aac"]).replace("#EXTINF:10.0,", "#EXTINF:0.0,"),
        ),
    )
    state = XtraPlaybackState()

    assert (
        asyncio.run(
            xtra.get_playlist(
                session,
                state,
                xtra_channel(),
                quality=QualitySize.LARGE_256k,
                update_handler=None,
            ),
        )
        is None
    )


def test_get_playlist_clamps_future_epoch() -> None:
    """Test get_playlist clamping a play position before the timeline start."""
    session = fake_session(
        request_response=lambda _m, _p, _b: tune_response(
            [stream_with([{"url": "https://cdn.test/master.m3u8", "isPrimary": True}])],
            token="tok",
        ),
        get_response=clip_get(clip_master(), clip_playlist(["seg.aac"])),
    )
    state = XtraPlaybackState()
    playlist = asyncio.run(
        xtra.get_playlist(
            session,
            state,
            xtra_channel(),
            quality=QualitySize.LARGE_256k,
            update_handler=None,
        ),
    )
    assert playlist is not None
    state.epoch = time.monotonic() + 10

    again = asyncio.run(
        xtra.get_playlist(
            session,
            state,
            xtra_channel(),
            quality=QualitySize.LARGE_256k,
            update_handler=None,
        ),
    )

    assert again is not None
    assert "#EXTM3U" in again


def test_get_playlist_clamps_past_epoch() -> None:
    """Test get_playlist clamping a play position past the timeline end."""
    session = fake_session(
        request_response=lambda _m, _p, _b: tune_response(
            [stream_with([{"url": "https://cdn.test/master.m3u8", "isPrimary": True}])],
            token="tok",
        ),
        get_response=clip_get(clip_master(), clip_playlist(["seg.aac"])),
    )
    state = XtraPlaybackState()
    asyncio.run(
        xtra.get_playlist(
            session,
            state,
            xtra_channel(),
            quality=QualitySize.LARGE_256k,
            update_handler=None,
        ),
    )
    state.epoch = time.monotonic() - 10000

    again = asyncio.run(
        xtra.get_playlist(
            session,
            state,
            xtra_channel(),
            quality=QualitySize.LARGE_256k,
            update_handler=None,
        ),
    )

    assert again is not None


# ----------------------------------------------------------------------
# _peek
# ----------------------------------------------------------------------


def test_peek_returns_none_without_sequence_token() -> None:
    """Test _peek returning None when there is no sequence token yet."""
    session = fake_session(request_response=httpx.Response(200, json={}))

    assert (
        asyncio.run(xtra._peek(session, XtraPlaybackState(), xtra_channel(), None))
        is None
    )
    assert session.calls == []


def test_peek_notifies_update_handler() -> None:
    """Test _peek forwarding its response to the update handler."""
    state = XtraPlaybackState()
    state.sequence_token = "tok"
    seen: list[dict[str, Any]] = []
    session = fake_session(request_response=tune_response([], token="tok-2"))

    assert asyncio.run(xtra._peek(session, state, xtra_channel(), seen.append)) == 0
    assert seen == [{"streams": [], "sequenceToken": "tok-2"}]


# ----------------------------------------------------------------------
# XtraPlaybackState.invalidate
# ----------------------------------------------------------------------


def test_invalidate_drops_bases_pending_and_tuned_flag() -> None:
    """Test invalidate dropping the clip bases, queue and tuned flag."""
    state = XtraPlaybackState()
    state.bases["clip-1"] = "https://cdn.test/clip-1"
    state.pending.append({"id": "clip-1"})
    state.tuned = True

    state.invalidate()

    assert state.bases == {}
    assert len(state.pending) == 0
    assert state.tuned is False


# ----------------------------------------------------------------------
# _held_seconds / _measure_clip
# ----------------------------------------------------------------------


def test_held_seconds_returns_none_on_request_error() -> None:
    """Test _held_seconds returning None when the fetch fails."""

    def failing(_url: str) -> httpx.Response:
        msg = ""
        raise httpx.ConnectError(msg)

    session = fake_session(get_response=failing)

    assert (
        asyncio.run(xtra._held_seconds(session, "https://cdn.test/seg.aac", KEY, 0))
        is None
    )


def test_held_seconds_returns_none_for_empty_audio() -> None:
    """Test _held_seconds returning None when the segment holds no ADTS audio."""
    segment = encrypt_segment(b"\x00" * 16, (0).to_bytes(16, "big"), KEY)
    session = fake_session(
        get_response=lambda _url: httpx.Response(200, content=segment),
    )

    assert (
        asyncio.run(xtra._held_seconds(session, "https://cdn.test/seg.aac", KEY, 0))
        is None
    )


async def get_key(_key_id: str) -> bytes | None:
    """Return the test key for any key id."""
    return KEY


async def no_key(_key_id: str) -> bytes | None:
    """Return no key for any key id."""
    return None


def test_measure_clip_returns_none_when_first_segment_fails() -> None:
    """Test _measure_clip returning None when the first segment fetch fails."""
    session = fake_session(get_response=lambda _url: httpx.Response(404))

    assert (
        asyncio.run(
            xtra._measure_clip(
                session,
                "https://cdn.test",
                "key-1",
                [(10.0, "seg.aac")],
                get_key,
            ),
        )
        is None
    )


def test_measure_clip_returns_none_without_key() -> None:
    """Test _measure_clip returning None when the key cannot be fetched."""
    session = fake_session(get_response=httpx.Response(200, content=b""))

    assert (
        asyncio.run(
            xtra._measure_clip(
                session,
                "https://cdn.test",
                "key-1",
                [(10.0, "seg.aac")],
                no_key,
            ),
        )
        is None
    )


def test_measure_clip_single_segment_returns_its_held_time() -> None:
    """Test _measure_clip measuring a one-segment clip by itself."""
    segment = encrypt_segment(adts_frames(2), (0).to_bytes(16, "big"), KEY)
    session = fake_session(
        get_response=lambda _url: httpx.Response(200, content=segment),
    )

    held = asyncio.run(
        xtra._measure_clip(
            session,
            "https://cdn.test",
            "key-1",
            [(10.0, "seg.aac")],
            get_key,
        ),
    )

    assert held is not None
    assert len(held) == 1


def test_measure_clip_uses_first_segment_ratio() -> None:
    """Test _measure_clip scaling middle segments by the first segment's ratio."""
    first = encrypt_segment(adts_frames(2), (0).to_bytes(16, "big"), KEY)
    last = encrypt_segment(adts_frames(1), (2).to_bytes(16, "big"), KEY)

    def respond(url: str) -> httpx.Response:
        if url.endswith("seg1.aac"):
            return httpx.Response(200, content=first)
        return httpx.Response(200, content=last)

    session = fake_session(get_response=respond)

    held = asyncio.run(
        xtra._measure_clip(
            session,
            "https://cdn.test",
            "key-1",
            [(20.0, "seg1.aac"), (20.0, "seg2.aac"), (20.0, "seg3.aac")],
            get_key,
        ),
    )

    assert held is not None
    assert len(held) == 3
    assert held[0] == held[1]
    assert held[2] != held[1]


def test_measure_clip_returns_none_when_last_segment_fails() -> None:
    """Test _measure_clip returning None when the last segment fetch fails."""
    first = encrypt_segment(adts_frames(2), (0).to_bytes(16, "big"), KEY)

    def respond(url: str) -> httpx.Response:
        if url.endswith("seg1.aac"):
            return httpx.Response(200, content=first)
        return httpx.Response(404)

    session = fake_session(get_response=respond)

    assert (
        asyncio.run(
            xtra._measure_clip(
                session,
                "https://cdn.test",
                "key-1",
                [(10.0, "seg1.aac"), (10.0, "seg2.aac")],
                get_key,
            ),
        )
        is None
    )


# ----------------------------------------------------------------------
# _tune / _peek error paths
# ----------------------------------------------------------------------


def test_tune_returns_zero_and_skips_handler_when_tune_fails() -> None:
    """Test _tune returning 0 when the tune request fails."""
    session = fake_session(request_response=httpx.Response(500))
    state = XtraPlaybackState()
    seen: list[dict[str, Any]] = []

    assert asyncio.run(xtra._tune(session, state, xtra_channel(), seen.append)) == 0
    assert seen == []


def test_tune_notifies_update_handler() -> None:
    """Test _tune forwarding its response to the update handler."""
    session = fake_session(
        request_response=tune_response(
            [stream_with([{"url": "https://cdn.test/master.m3u8"}])],
            token="tok",
        ),
    )
    state = XtraPlaybackState()
    seen: list[dict[str, Any]] = []

    assert asyncio.run(xtra._tune(session, state, xtra_channel(), seen.append)) == 1
    assert seen == [
        {
            "streams": [
                {"id": "clip-1", "urls": [{"url": "https://cdn.test/master.m3u8"}]},
            ],
            "sequenceToken": "tok",
        },
    ]


def test_peek_returns_none_on_error_response() -> None:
    """Test _peek returning None on an error response."""
    state = XtraPlaybackState()
    state.sequence_token = "tok"
    session = fake_session(request_response=httpx.Response(500, text="boom"))

    assert asyncio.run(xtra._peek(session, state, xtra_channel(), None)) is None


def test_held_seconds_returns_none_on_error_status() -> None:
    """Test _held_seconds returning None on an HTTP error status."""
    session = fake_session(get_response=lambda _url: httpx.Response(404))

    assert (
        asyncio.run(xtra._held_seconds(session, "https://cdn.test/seg.aac", KEY, 0))
        is None
    )


def test_held_seconds_returns_none_on_bad_ciphertext() -> None:
    """Test _held_seconds returning None when the segment does not decrypt."""
    session = fake_session(
        get_response=lambda _url: httpx.Response(200, content=b"short"),
    )

    assert (
        asyncio.run(xtra._held_seconds(session, "https://cdn.test/seg.aac", KEY, 0))
        is None
    )


# ----------------------------------------------------------------------
# _append_stream
# ----------------------------------------------------------------------


def test_append_stream_falls_back_to_first_url() -> None:
    """Test _append_stream using the first url when none is primary."""
    session = fake_session(
        get_response=clip_get(clip_master(), clip_playlist(["seg.aac"])),
    )
    state = XtraPlaybackState()

    assert (
        asyncio.run(
            xtra._append_stream(
                session,
                state,
                stream_with([{"url": "https://cdn.test/master.m3u8"}]),
                QualitySize.LARGE_256k,
            ),
        )
        is True
    )


def test_append_stream_rejects_missing_id_or_urls() -> None:
    """Test _append_stream rejecting a stream with no id or no urls."""
    session = fake_session()
    state = XtraPlaybackState()

    assert (
        asyncio.run(
            xtra._append_stream(session, state, {"urls": []}, QualitySize.LARGE_256k),
        )
        is False
    )
    assert (
        asyncio.run(
            xtra._append_stream(
                session, state, stream_with([]), QualitySize.LARGE_256k
            ),
        )
        is False
    )


def test_append_stream_rejects_error_master() -> None:
    """Test _append_stream rejecting an error master response."""
    session = fake_session(get_response=lambda _url: httpx.Response(500))

    assert (
        asyncio.run(
            xtra._append_stream(
                session,
                XtraPlaybackState(),
                stream_with(
                    [{"url": "https://cdn.test/master.m3u8", "isPrimary": True}],
                ),
                QualitySize.LARGE_256k,
            ),
        )
        is False
    )


def test_append_stream_rejects_master_without_variants() -> None:
    """Test _append_stream rejecting a master with no variant lines."""
    session = fake_session(
        get_response=lambda _url: httpx.Response(200, text="#EXTM3U\n"),
    )

    assert (
        asyncio.run(
            xtra._append_stream(
                session,
                XtraPlaybackState(),
                stream_with(
                    [{"url": "https://cdn.test/master.m3u8", "isPrimary": True}],
                ),
                QualitySize.LARGE_256k,
            ),
        )
        is False
    )


def test_append_stream_rejects_error_variant() -> None:
    """Test _append_stream rejecting an error variant response."""

    def respond(url: str) -> httpx.Response:
        if url.endswith(".m3u8") and "256k" not in url:
            return httpx.Response(200, text=clip_master())
        return httpx.Response(500)

    session = fake_session(get_response=respond)

    assert (
        asyncio.run(
            xtra._append_stream(
                session,
                XtraPlaybackState(),
                stream_with(
                    [{"url": "https://cdn.test/master.m3u8", "isPrimary": True}],
                ),
                QualitySize.LARGE_256k,
            ),
        )
        is False
    )


def test_append_stream_falls_back_to_first_variant() -> None:
    """Test _append_stream falling back to the first variant listed."""
    master = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=105600\nclip_96k.m3u8\n"
    session = fake_session(get_response=clip_get(master, clip_playlist(["seg.aac"])))

    assert (
        asyncio.run(
            xtra._append_stream(
                session,
                XtraPlaybackState(),
                stream_with(
                    [{"url": "https://cdn.test/master.m3u8", "isPrimary": True}],
                ),
                QualitySize.LARGE_256k,
            ),
        )
        is True
    )


def test_append_stream_uses_quality_variant() -> None:
    """Test _append_stream picking the variant matching the quality."""
    # variant URIs carry the token between underscores so the
    # `_{token}_` match can hit; `clip_96k.m3u8` would never match
    master = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=281600\n"
        "clip_256k_playlist.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=105600\n"
        "clip_96k_playlist.m3u8\n"
    )
    session = fake_session(get_response=clip_get(master, clip_playlist(["seg.aac"])))
    state = XtraPlaybackState()

    assert (
        asyncio.run(
            xtra._append_stream(
                session,
                state,
                stream_with(
                    [{"url": "https://cdn.test/master.m3u8", "isPrimary": True}],
                ),
                QualitySize.MEDIUM_128k,
            ),
        )
        is True
    )
    assert state.bases["clip-1"] == "https://cdn.test"


def test_append_stream_measures_audio_when_get_key_given() -> None:
    """Test _append_stream trusting the playlist when measurement fails."""
    segment = encrypt_segment(adts_frames(2), (0).to_bytes(16, "big"), KEY)
    session = fake_session(
        get_response=clip_get(
            clip_master(),
            clip_playlist(["seg.aac"]),
            segments={"seg.aac": segment},
        ),
    )
    state = XtraPlaybackState()

    assert (
        asyncio.run(
            xtra._append_stream(
                session,
                state,
                stream_with(
                    [{"url": "https://cdn.test/master.m3u8", "isPrimary": True}],
                ),
                QualitySize.LARGE_256k,
                get_key=get_key,
            ),
        )
        is True
    )
    assert state.segments[0]["duration"] != 10.0


def test_append_stream_trusts_playlist_when_measurement_fails() -> None:
    """Test _append_stream trusting the playlist when the key is missing."""
    session = fake_session(
        get_response=clip_get(clip_master(), clip_playlist(["seg.aac"])),
    )
    state = XtraPlaybackState()

    assert (
        asyncio.run(
            xtra._append_stream(
                session,
                state,
                stream_with(
                    [{"url": "https://cdn.test/master.m3u8", "isPrimary": True}],
                ),
                QualitySize.LARGE_256k,
                get_key=no_key,
            ),
        )
        is True
    )
    assert state.segments[0]["duration"] == 10.0


def test_append_stream_skips_non_aac_and_bad_extinf() -> None:
    """Test _append_stream skipping non-aac names and malformed EXTINF lines."""
    playlist = (
        "#EXTM3U\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="/playback/key/v1/key-1"\n'
        "#EXTINF:10.0,\n"
        "seg.mp3\n"
        "#EXTINF:abc,\n"
        "seg2.aac\n"
        "#EXTINF:10.0,\n"
        "seg3.aac\n"
    )
    session = fake_session(get_response=clip_get(clip_master(), playlist))
    state = XtraPlaybackState()

    assert (
        asyncio.run(
            xtra._append_stream(
                session,
                state,
                stream_with(
                    [{"url": "https://cdn.test/master.m3u8", "isPrimary": True}],
                ),
                QualitySize.LARGE_256k,
            ),
        )
        is True
    )
    assert [seg["path"] for seg in state.segments] == ["xtra/clip-1/seg3.aac"]


# ----------------------------------------------------------------------
# _ensure_buffer
# ----------------------------------------------------------------------


def test_ensure_buffer_stops_at_max_streams(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test _ensure_buffer stopping after the per-playlist stream cap."""
    monkeypatch.setattr(xtra, "MAX_STREAMS_PER_PLAYLIST", 1)

    def request_response(_m: str, _p: str, _b: dict[str, Any] | None) -> httpx.Response:
        return tune_response(
            [
                stream_with(
                    [{"url": "https://cdn.test/master.m3u8", "isPrimary": True}],
                    stream_id="clip-1",
                ),
                stream_with(
                    [{"url": "https://cdn.test/master2.m3u8", "isPrimary": True}],
                    stream_id="clip-2",
                ),
            ],
        )

    session = fake_session(
        request_response=request_response,
        get_response=clip_get(clip_master(), clip_playlist(["seg.aac"])),
    )
    state = XtraPlaybackState()

    assert asyncio.run(
        xtra._ensure_buffer(
            session,
            state,
            xtra_channel(),
            QualitySize.LARGE_256k,
            None,
        ),
    )
    assert len(state.segments) == 1


def test_get_playlist_skips_notify_when_payload_has_no_cuts() -> None:
    """Test get_playlist leaving item-less clips unnotified."""
    state = XtraPlaybackState()
    state.tuned = True
    state.epoch = time.monotonic()
    state.epoch_wall = 1_700_000_000.0
    state.add_segment(100.0, "xtra/clip-0/seg.aac", "key-1", 0)
    state.clips.append({"id": "clip-0", "item": None, "start": 0.0, "duration": 100.0})
    state.notified_clips = 0
    seen: list[dict[str, Any]] = []
    session = fake_session()

    playlist = asyncio.run(
        xtra.get_playlist(
            session,
            state,
            xtra_channel(),
            quality=QualitySize.LARGE_256k,
            update_handler=seen.append,
        ),
    )

    assert playlist is not None
    assert state.notified_clips == 1
    assert seen == []


def test_append_stream_returns_false_for_empty_playlist() -> None:
    """Test _append_stream returning False when a clip has no segments."""
    session = fake_session(get_response=clip_get(clip_master(), clip_playlist([])))
    state = XtraPlaybackState()

    assert (
        asyncio.run(
            xtra._append_stream(
                session,
                state,
                stream_with(
                    [{"url": "https://cdn.test/master.m3u8", "isPrimary": True}],
                ),
                QualitySize.LARGE_256k,
            ),
        )
        is False
    )
    assert state.clips == []


def test_ensure_buffer_skips_failed_streams() -> None:
    """Test _ensure_buffer continuing past a stream whose master fails."""

    def request_response(_m: str, _p: str, _b: dict[str, Any] | None) -> httpx.Response:
        return tune_response([])

    def get_response(url: str) -> httpx.Response:
        return httpx.Response(500, text="boom")

    state = XtraPlaybackState()
    state.sequence_token = "tok"
    state.pending.append(
        stream_with([{"url": "https://cdn.test/master.m3u8", "isPrimary": True}]),
    )
    session = fake_session(request_response=request_response, get_response=get_response)

    assert (
        asyncio.run(
            xtra._ensure_buffer(
                session,
                state,
                xtra_channel(),
                QualitySize.LARGE_256k,
                None,
            ),
        )
        is False
    )
