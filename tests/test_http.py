import asyncio
from http import HTTPStatus
from types import SimpleNamespace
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
        self.close_session = AsyncMock()
        self.reset_session = MagicMock()
        self.authenticate = AsyncMock(return_value=True)


def fetch(handler, path):
    # the handler only reads `request.path`, so a namespace stands in for
    # a real aiohttp request without touching any sockets
    return asyncio.run(handler(SimpleNamespace(path=path)))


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
