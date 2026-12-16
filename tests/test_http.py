import asyncio
import json
from http import HTTPStatus
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web

from sxm.client import HLS_AES_KEY, SegmentRetrievalException
from sxm.http import make_http_handler, run_http_server


class StubSXM:
    """Async-client stand-in; only the members `make_http_handler` touches"""

    def __init__(self):
        self.get_channel = AsyncMock(return_value=object())
        self.get_playlist = AsyncMock()
        self.get_segment = AsyncMock()
        self.get_channels = AsyncMock()
        self.get_playback_key = AsyncMock()
        self.get_now_playing = AsyncMock()
        self.close_session = AsyncMock()
        self.reset_session = MagicMock()
        self.authenticate = AsyncMock(return_value=True)


# one cacheable segment keeps the precache loop iterating without real sleeps
PRECACHE_PLAYLIST = "#EXTM3U\nAAC_Data/octane/0001.aac\n"


def fetch(handler, path, query=None):
    # the handler only reads `request.path` and `request.query`, so a
    # namespace stands in for a real aiohttp request without sockets
    return asyncio.run(handler(SimpleNamespace(path=path, query=query or {})))


async def _fast_sleep(_delay: float):
    # stands in for `sleep` so the precache loop ticks at loop speed
    await asyncio.sleep(0)


def playlist_calls(stub, channel_id):
    return [c for c in stub.get_playlist.await_args_list if c.args[0] == channel_id]


@pytest.fixture
def stub_sxm():
    return StubSXM()


@pytest.fixture
def handler(stub_sxm):
    return make_http_handler(stub_sxm, precache=False)


def test_aes_key(handler):
    response = fetch(handler, "/key/1")

    assert response.status == HTTPStatus.OK
    assert response.body == HLS_AES_KEY
    assert response.headers["Content-Type"] == "text/plain"


def test_xtra_playback_key(handler, stub_sxm):
    # XTRA playlists reference per-key AES keys by id; the proxy resolves
    # them through the client
    stub_sxm.get_playback_key.return_value = b"x" * 16

    response = fetch(handler, "/key/deadbeef-0000-0000-0000-000000000001")

    assert response.status == HTTPStatus.OK
    assert response.body == b"x" * 16
    assert response.headers["Content-Type"] == "text/plain"
    stub_sxm.get_playback_key.assert_awaited_once_with(
        "deadbeef-0000-0000-0000-000000000001"
    )


def test_xtra_playback_key_unavailable(handler, stub_sxm):
    stub_sxm.get_playback_key.return_value = None

    response = fetch(handler, "/key/deadbeef-0000-0000-0000-000000000001")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_playlist(handler, stub_sxm):
    stub_sxm.get_playlist.return_value = "#EXTM3U\nsegment.aac\n"

    response = fetch(handler, "/octane.m3u8")

    assert response.status == HTTPStatus.OK
    assert response.body == b"#EXTM3U\nsegment.aac\n"
    assert response.headers["Content-Type"] == "application/x-mpegURL"
    stub_sxm.get_playlist.assert_awaited_once_with("octane")


def test_playlist_service_unavailable(handler, stub_sxm):
    stub_sxm.get_playlist.return_value = None

    response = fetch(handler, "/octane.m3u8")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_playlist_unknown_channel_404(handler, stub_sxm):
    # an unknown channel is a permanent miss, not a service failure
    stub_sxm.get_channel.return_value = None

    response = fetch(handler, "/bogus.m3u8")

    assert response.status == HTTPStatus.NOT_FOUND
    stub_sxm.get_playlist.assert_not_awaited()


def test_segment(handler, stub_sxm):
    stub_sxm.get_segment.return_value = b"audio-bytes"

    response = fetch(handler, "/AAC_Data/octane/0001.aac")

    assert response.status == HTTPStatus.OK
    assert response.body == b"audio-bytes"
    assert response.headers["Content-Type"] == "audio/x-aac"
    # the leading slash is stripped before hitting the SXM client
    stub_sxm.get_segment.assert_awaited_once_with("AAC_Data/octane/0001.aac")


def test_segment_service_unavailable(handler, stub_sxm):
    stub_sxm.get_segment.return_value = None

    response = fetch(handler, "/AAC_Data/octane/0001.aac")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_segment_reconnects_after_retrieval_error(handler, stub_sxm):
    stub_sxm.get_segment.side_effect = [
        SegmentRetrievalException("403 on segment"),
        b"audio-bytes",
    ]

    response = fetch(handler, "/AAC_Data/octane/0001.aac")

    assert response.status == HTTPStatus.OK
    assert response.body == b"audio-bytes"
    stub_sxm.close_session.assert_awaited_once()
    stub_sxm.reset_session.assert_called_once()
    stub_sxm.authenticate.assert_awaited_once()


def test_channels(handler, stub_sxm):
    stub_sxm.get_channels.return_value = [{"channelId": "octane"}]

    response = fetch(handler, "/channels/")

    assert response.status == HTTPStatus.OK
    assert b'"channelId": "octane"' in response.body
    assert response.headers["Content-Type"] == "application/json; charset=utf-8"
    # the unified lineup served over the proxy includes XTRA channels
    stub_sxm.get_channels.assert_awaited_once_with(xtra_channels=True)


def test_channels_unavailable(handler, stub_sxm):
    # an empty lineup means the SXM session is broken, so it is a service
    # failure, not a permission problem
    stub_sxm.get_channels.return_value = []

    response = fetch(handler, "/channels/")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_channels_retrieval_error(handler, stub_sxm):
    stub_sxm.get_channels.side_effect = RuntimeError("session gone")

    response = fetch(handler, "/channels/")

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_unknown_path(handler):
    response = fetch(handler, "/does/not/match")

    assert response.status == HTTPStatus.NOT_FOUND


def test_now_playing_requires_channel_param(handler):
    response = fetch(handler, "/now-playing")

    assert response.status == HTTPStatus.BAD_REQUEST


def test_now_playing_unknown_channel(handler, stub_sxm):
    stub_sxm.get_channel.return_value = None

    response = fetch(handler, "/now-playing", query={"channel": "bogus"})

    assert response.status == HTTPStatus.NOT_FOUND
    stub_sxm.get_now_playing.assert_not_awaited()


def test_now_playing(handler, stub_sxm, xm_live_channel_response):
    stub_sxm.get_channel.return_value = MagicMock(id="octane")
    stub_sxm.get_now_playing.return_value = xm_live_channel_response

    response = fetch(handler, "/now-playing", query={"channel": "octane"})

    assert response.status == HTTPStatus.OK
    assert response.headers["Content-Type"] == "application/json; charset=utf-8"

    payload = json.loads(response.body)
    assert payload == {
        "channel_id": "octane",
        "title": "Ten Thousand Fists",
        "artist": "Disturbed",
        "album": "Ten Thousand Fists",
        "played_at_ms": 1626294400000,
    }
    stub_sxm.get_channel.assert_awaited_once_with("octane")


def test_now_playing_no_data(handler, stub_sxm):
    stub_sxm.get_channel.return_value = MagicMock(id="octane")
    stub_sxm.get_now_playing.return_value = None

    response = fetch(handler, "/now-playing", query={"channel": "octane"})

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_now_playing_declined_response(handler, stub_sxm, xm_live_channel_response):
    # SXM replies 100 = success; anything else means the lookup was declined
    xm_live_channel_response["messages"][0]["code"] = 115
    stub_sxm.get_channel.return_value = MagicMock(id="octane")
    stub_sxm.get_now_playing.return_value = xm_live_channel_response

    response = fetch(handler, "/now-playing", query={"channel": "octane"})

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_now_playing_malformed_payload(handler, stub_sxm):
    stub_sxm.get_channel.return_value = MagicMock(id="octane")
    stub_sxm.get_now_playing.return_value = {"messages": [{"code": 100}]}

    response = fetch(handler, "/now-playing", query={"channel": "octane"})

    assert response.status == HTTPStatus.INTERNAL_SERVER_ERROR


def test_now_playing_without_cuts(handler, stub_sxm, xm_live_channel_response):
    live_data = xm_live_channel_response["moduleList"]["modules"][0]
    live_data["moduleResponse"]["liveChannelData"]["markerLists"] = []
    stub_sxm.get_channel.return_value = MagicMock(id="octane")
    stub_sxm.get_now_playing.return_value = xm_live_channel_response

    response = fetch(handler, "/now-playing", query={"channel": "octane"})

    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE


def test_precache_task_refreshes_live_playlist(stub_sxm):
    stub_sxm.get_playlist.return_value = PRECACHE_PLAYLIST
    stub_sxm.get_segment.return_value = b"aac"

    async def scenario():
        # the cleanup attribute rides on a Callable; the handler is typed Any
        handler: Any = make_http_handler(stub_sxm, precache=True)
        response = await handler(SimpleNamespace(path="/octane.m3u8"))

        await asyncio.sleep(0.05)
        await handler.cleanup()

        return response

    with patch("sxm.http.sleep", _fast_sleep):
        response = asyncio.run(scenario())

    assert response.status == HTTPStatus.OK
    # beyond the request itself, the precache loop polls and caches segments
    assert len(playlist_calls(stub_sxm, "octane")) > 1
    assert stub_sxm.get_segment.await_count > 0


def test_channel_switch_cancels_previous_precache(stub_sxm):
    playlists = {
        "octane": PRECACHE_PLAYLIST,
        # needs a cacheable segment so the loop yields to the event loop
        "bpm": "#EXTM3U\nAAC_Data/bpm/0001.aac\n",
    }
    stub_sxm.get_playlist.side_effect = lambda channel_id: playlists[channel_id]
    stub_sxm.get_segment.return_value = b"aac"

    async def scenario():
        # the cleanup attribute rides on a Callable; the handler is typed Any
        handler: Any = make_http_handler(stub_sxm, precache=True)

        await handler(SimpleNamespace(path="/octane.m3u8"))
        await asyncio.sleep(0.02)
        assert len(playlist_calls(stub_sxm, "octane")) > 1

        await handler(SimpleNamespace(path="/bpm.m3u8"))
        await asyncio.sleep(0.02)
        baseline = len(playlist_calls(stub_sxm, "octane"))

        await asyncio.sleep(0.02)
        assert len(playlist_calls(stub_sxm, "octane")) == baseline

        await handler.cleanup()

    with patch("sxm.http.sleep", _fast_sleep):
        asyncio.run(scenario())


def test_unavailable_playlist_stops_precaching(stub_sxm):
    playlists = {"octane": PRECACHE_PLAYLIST, "bpm": None}
    stub_sxm.get_playlist.side_effect = lambda channel_id: playlists[channel_id]
    stub_sxm.get_segment.return_value = b"aac"

    async def scenario():
        # the cleanup attribute rides on a Callable; the handler is typed Any
        handler: Any = make_http_handler(stub_sxm, precache=True)

        ok = await handler(SimpleNamespace(path="/octane.m3u8"))
        await asyncio.sleep(0.02)
        assert ok.status == HTTPStatus.OK

        degraded = await handler(SimpleNamespace(path="/bpm.m3u8"))
        assert degraded.status == HTTPStatus.SERVICE_UNAVAILABLE

        await asyncio.sleep(0.02)
        baseline = len(playlist_calls(stub_sxm, "octane"))
        await asyncio.sleep(0.02)
        assert len(playlist_calls(stub_sxm, "octane")) == baseline

        await handler.cleanup()

    with patch("sxm.http.sleep", _fast_sleep):
        asyncio.run(scenario())


def test_cleanup_stops_precache_loop(stub_sxm):
    stub_sxm.get_playlist.return_value = PRECACHE_PLAYLIST
    stub_sxm.get_segment.return_value = b"aac"

    async def scenario():
        # the cleanup attribute rides on a Callable; the handler is typed Any
        handler: Any = make_http_handler(stub_sxm, precache=True)
        await handler(SimpleNamespace(path="/octane.m3u8"))
        await asyncio.sleep(0.02)

        await handler.cleanup()

        await asyncio.sleep(0.02)
        baseline = stub_sxm.get_playlist.await_count
        await asyncio.sleep(0.02)
        assert stub_sxm.get_playlist.await_count == baseline

    with patch("sxm.http.sleep", _fast_sleep):
        asyncio.run(scenario())


def test_run_http_server_auth_failure():
    sxm = MagicMock()
    sxm.authenticate.return_value = False

    with pytest.raises(SystemExit) as exc_info:
        run_http_server(sxm, 9999)

    assert exc_info.value.code == 1


def test_run_http_server_configuration_failure():
    sxm = MagicMock()
    sxm.authenticate.return_value = True
    sxm.configuration = None

    with pytest.raises(SystemExit) as exc_info:
        run_http_server(sxm, 9999)

    assert exc_info.value.code == 1


def test_run_http_server_starts_app():
    sxm = MagicMock()
    sxm.authenticate.return_value = True
    sxm.configuration = {"relativeUrls": {}}

    with patch("sxm.http.web.run_app") as run_app:
        run_http_server(sxm, 9999, ip="127.0.0.1", logger=MagicMock())

    run_app.assert_called_once()
    app = run_app.call_args.args[0]
    _, kwargs = run_app.call_args
    assert isinstance(app, web.Application)
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == 9999


def test_run_http_server_passes_precache_flag():
    sxm = MagicMock()
    sxm.authenticate.return_value = True
    sxm.configuration = {"relativeUrls": {}}

    with patch("sxm.http.make_http_handler") as make_handler:
        make_handler.return_value = AsyncMock()
        with patch("sxm.http.web.run_app"):
            run_http_server(sxm, 9999, precache=False, logger=MagicMock())

    make_handler.assert_called_once_with(sxm.async_client, precache=False)


def test_run_http_server_registers_cleanup_callback():
    sxm = MagicMock()
    sxm.authenticate.return_value = True
    sxm.configuration = {"relativeUrls": {}}
    sxm.async_client.close_session = AsyncMock()
    handler_cleanup = AsyncMock()

    with patch("sxm.http.make_http_handler") as make_handler:
        make_handler.return_value = AsyncMock()
        make_handler.return_value.cleanup = handler_cleanup
        with patch("sxm.http.web.run_app") as run_app:
            run_http_server(sxm, 9999, logger=MagicMock())

            app = run_app.call_args.args[0]
            for callback in app.on_cleanup:
                asyncio.run(callback(app))

    handler_cleanup.assert_awaited_once()
    sxm.async_client.close_session.assert_awaited_once()
