"""Tests for the server worker."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator
from multiprocessing import Event
from time import monotonic
from types import SimpleNamespace
from typing import (
    TYPE_CHECKING,
    Any,
)

import pytest
from aiohttp import web

from sxm import QualitySize
from sxm.api.session import METRONOME_INTERVAL
from sxm.player import TerminateInterrupt
from sxm.player.event_queue import EventTypes, Queue
from sxm.player.workers import ServerWorker
from sxm.player.workers.server import (
    DISCONNECT_AFTER_SEGMENTS,
    LIVE_SEGMENT_SECONDS,
    PLAYLIST_POLL_DISCONNECT_SECONDS,
    PLAYLIST_POLL_HEADROOM,
    SEGMENT_CHANNEL_TTL_SECONDS,
    XTRA_SEGMENT_SECONDS,
    _describe_user_agent,
)

if TYPE_CHECKING:
    from sxm.api import ProxyRoute


class FakeAsyncClient:
    """
    Stand in for the async SXM client the proxy serves.

    channel fetches are recorded, offset polls return queued values (None,
    a float, or an exception to raise), and the session close is recorded.
    """

    def __init__(self) -> None:
        self.authenticated = False
        self.authentication_error = None
        self.auth_loop = None
        self.channel_calls = []
        self.channels = []
        self.offsets = []
        self.closed = False

    async def authenticate(self) -> None:
        """Record an authentication call."""
        self.auth_loop = asyncio.get_running_loop()
        if self.authentication_error is not None:
            raise self.authentication_error
        self.authenticated = True

    async def get_channels(self, xtra_channels: bool) -> list[dict[str, Any]]:
        """Record a channel fetch and return the queued channels."""
        self.channel_calls.append(xtra_channels)
        return self.channels

    async def get_offset(self) -> float | None:
        """Return the next queued offset value."""
        value = self.offsets.pop(0)
        if isinstance(value, Exception):
            raise value
        return value  # type: ignore[ty:unsound-return]  # offsets holds float | None | Exception

    async def close(self) -> None:
        """Mark the client closed."""
        self.closed = True


class FakeSXMClient:
    """
    Stand in for the sync SXM client.

    recorded and the async client is faked; nothing touches the network.
    """

    def __init__(self, **kwargs: Any) -> None:
        self.constructor_kwargs = kwargs
        self.async_client = FakeAsyncClient()


# in-process stand-in for what `Runner` hands a spawned worker
class Runtime:
    """Build workers in-process for the server worker tests."""

    def __init__(self) -> None:
        self.startup_event = Event()
        self.shutdown_event = Event()
        self.local_shutdown_event = Event()
        self.event_queue = Queue()

    def build(
        self, worker_class: type[ServerWorker], *lead_args: Any, **kwargs: Any
    ) -> ServerWorker:
        # mirrors how Runner.worker_wrapper builds workers: lead args
        # first, base-worker arguments as keywords
        """Build a worker with the fake runtime wired in."""
        return worker_class(
            *lead_args,
            startup_event=self.startup_event,
            shutdown_event=self.shutdown_event,
            local_shutdown_event=self.local_shutdown_event,
            event_queue=self.event_queue,
            **kwargs,
        )


@pytest.fixture(name="runtime")
def runtime_fixture() -> Iterator[Runtime]:
    """Provide a fresh runtime for the server worker tests."""
    rt = Runtime()
    yield rt

    rt.event_queue.safe_close()


def _build_server_worker(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> tuple[ServerWorker, FakeSXMClient]:
    """
    Build a ServerWorker with the SXM client patched out.

    alongside the fake client it was handed.
    """
    created = []

    def fake_client(**kwargs: Any) -> FakeSXMClient:
        client = FakeSXMClient(**kwargs)
        created.append(client)
        return client

    monkeypatch.setattr("sxm.player.workers.server.SXMClient", fake_client)

    worker = runtime.build(
        ServerWorker,
        59999,
        "127.0.0.1",
        QualitySize.LARGE_256k,
        False,
    )
    return worker, created[0]  # type: ignore[ty:unsound-return]  # created holds Any


class FakeRequest:
    """Carries just the request attributes the stream tracking reads."""

    def __init__(self, path: str, remote: str, user_agent: str = "") -> None:
        self.path = path
        self.remote = remote
        self.headers = {"User-Agent": user_agent}


def _track(
    worker: ServerWorker,
    handler: Callable[[FakeRequest], Awaitable[web.Response | None]],
) -> Callable[[FakeRequest], Awaitable[web.Response | None]]:
    # `FakeRequest` stands in for `web.Request` on both sides of the wrapper
    return worker._wrap_with_stream_tracking(handler)  # type: ignore[ty:invalid-argument-type, ty:invalid-explicit-return]


CHROME_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
FFMPEG_USER_AGENT = "Lavf/58.76.100"

OCTANE_XTRA_PLAYLIST = (
    b"#EXTM3U\n"
    b"#EXT-X-TARGETDURATION:10\n"
    b"#EXTINF:10,\n"
    b"xtra/octane-stream/octane_clip1.aac\n"
    b"#EXTINF:10,\n"
    b"xtra/octane-stream/octane_clip2.aac\n"
)
NITRO_XTRA_PLAYLIST = (
    b"#EXTM3U\n"
    b"#EXT-X-TARGETDURATION:10\n"
    b"#EXTINF:10,\n"
    b"xtra/nitro-stream/nitro_clip1.aac\n"
    b"#EXTINF:10,\n"
    b"xtra/nitro-stream/nitro_clip2.aac\n"
)
# live playlists on token-style urls carry relative segment paths with no
# channel in them, mirroring what SXM serves today
OCTANE_LIVE_PLAYLIST = (
    b"#EXTM3U\n"
    b"#EXT-X-TARGETDURATION:10\n"
    b"#EXTINF:9.75,\n"
    b"v1/token-octane/256k/octane_seg1.aac\n"
)
NITRO_LIVE_PLAYLIST = (
    b"#EXTM3U\n"
    b"#EXT-X-TARGETDURATION:10\n"
    b"#EXTINF:9.75,\n"
    b"v1/token-nitro/256k/nitro_seg1.aac\n"
)
# some clips end on a segment about twice the usual length, and the
# stitched playlist's target duration grows to cover it
LONG_SEGMENT_TARGET_DURATION = 20
OCTANE_LONG_SEGMENT_PLAYLIST = (
    b"#EXTM3U\n"
    b"#EXT-X-TARGETDURATION:%d\n"
    b"#EXTINF:9.750,\n"
    b"xtra/octane-stream/octane_clip1.aac\n"
    b"#EXTINF:19.750,\n"
    b"xtra/octane-stream/octane_clip2.aac\n"
) % LONG_SEGMENT_TARGET_DURATION


def test_describe_user_agent_summarizes_client_types() -> None:
    """Test _describe_user_agent summarizing ffmpeg, browser and unknown agents."""
    # ffmpeg is named as a client type by recognizing its `Lavf/...` agent;
    # a browser summarizes to its family, version and OS; unknown agents say so
    assert _describe_user_agent(FFMPEG_USER_AGENT) == "ffmpeg 58.76.100"
    assert _describe_user_agent(CHROME_USER_AGENT) == "Chrome 120, Windows"
    assert _describe_user_agent("") == "unknown client"


def test_describe_user_agent_parses_each_string_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test _describe_user_agent caching its result per user agent string."""
    # descriptions are cached per user agent string, so a stream that fetches
    # segments for hours never repeats the ua_parser work
    parses = []

    def fake_parse(user_agent: str) -> dict[str, dict[str, str]]:
        parses.append(user_agent)
        return {
            "user_agent": {"family": "Widget", "major": "3"},
            "os": {"family": "WidgOS"},
            "device": {"family": "Other"},
        }

    monkeypatch.setattr("sxm.player.workers.server.user_agent_parser.Parse", fake_parse)

    assert _describe_user_agent("widget-ua/3") == "Widget 3, WidgOS"
    assert _describe_user_agent("widget-ua/3") == "Widget 3, WidgOS"

    assert parses == ["widget-ua/3"]


def test_server_worker_tracks_client_stream_lifecycle(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test ServerWorker stream tracking over a client's stream lifecycle."""
    # the first segment fetch of a client logs a start naming the channel and
    # the client; playlist fetches and non-stream requests stay silent, and
    # repeat segment fetches only reschedule the disconnect timer
    worker, _ = _build_server_worker(runtime, monkeypatch)
    caplog.set_level(logging.INFO)
    served = []

    async def handler(request: FakeRequest) -> None:
        served.append(request.path)

    tracked = _track(worker, handler)

    async def fetches() -> None:
        await tracked(
            FakeRequest(
                "/api/channels/octane/live.m3u8", "127.0.0.1", CHROME_USER_AGENT
            )
        )
        await tracked(
            FakeRequest(
                "/api/channels/octane/live/seg1.aac", "127.0.0.1", CHROME_USER_AGENT
            )
        )
        await tracked(
            FakeRequest(
                "/api/channels/octane/live/seg2.aac", "127.0.0.1", CHROME_USER_AGENT
            )
        )
        # channel catalog and now-playing probes do not count as streaming
        await tracked(FakeRequest("/api/channels/", "127.0.0.1", CHROME_USER_AGENT))
        await tracked(
            FakeRequest(
                "/api/channels/octane/now-playing/", "127.0.0.1", CHROME_USER_AGENT
            )
        )

    asyncio.run(fetches())

    assert caplog.text.count("started streaming") == 1
    assert (
        "client 127.0.0.1 started streaming channel octane (Chrome 120, Windows)"
        in caplog.text
    )
    # the disconnect timer never fired inside the fetch window
    assert "stopped streaming" not in caplog.text
    assert len(served) == 5


def test_server_worker_segment_fetches_reset_the_disconnect_timer(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test ServerWorker segment fetches resetting the disconnect timer."""
    # every segment fetch cancels the pending disconnect timer and schedules a
    # fresh one, so a steady stream never logs a stop
    worker, _ = _build_server_worker(runtime, monkeypatch)
    caplog.set_level(logging.INFO)

    async def handler(request: FakeRequest) -> None:
        pass

    tracked = _track(worker, handler)
    stream_key = ("127.0.0.1", CHROME_USER_AGENT, "octane")

    async def fetches() -> None:
        await tracked(
            FakeRequest(
                "/api/channels/octane/live.m3u8", "127.0.0.1", CHROME_USER_AGENT
            )
        )
        await tracked(
            FakeRequest(
                "/api/channels/octane/live/seg1.aac", "127.0.0.1", CHROME_USER_AGENT
            )
        )
        first_timer = worker._active_streams[stream_key]
        await tracked(
            FakeRequest(
                "/api/channels/octane/live/seg2.aac", "127.0.0.1", CHROME_USER_AGENT
            )
        )
        second_timer = worker._active_streams[stream_key]
        # let the cancelled timer settle
        await asyncio.sleep(0)

        assert second_timer is not first_timer
        assert first_timer.cancelled()
        assert not second_timer.done()

    asyncio.run(fetches())

    assert caplog.text.count("started streaming") == 1
    assert "stopped streaming" not in caplog.text


def test_server_worker_playlist_polls_renew_active_streams(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test ServerWorker playlist polls renewing active streams."""
    # segment fetches land in bursts (a playlist rotation can hand a client
    # several at once), while a streaming client polls its playlist steadily
    # about once per target-duration window; those polls renew an active
    # stream's disconnect timer and stay silent in the logs. Polling alone
    # never starts a stream, since players preload playlists they never play
    worker, _ = _build_server_worker(runtime, monkeypatch)
    caplog.set_level(logging.INFO)

    async def handler(request: FakeRequest) -> None:
        pass

    tracked = _track(worker, handler)
    stream_key = ("127.0.0.1", CHROME_USER_AGENT, "octane")

    async def fetches() -> None:
        # a playlist poll before any segment fetch starts nothing
        await tracked(
            FakeRequest(
                "/api/channels/octane/live.m3u8", "127.0.0.1", CHROME_USER_AGENT
            )
        )
        assert worker._active_streams == {}

        await tracked(
            FakeRequest(
                "/api/channels/octane/live/seg1.aac", "127.0.0.1", CHROME_USER_AGENT
            )
        )
        segment_timer = worker._active_streams[stream_key]

        # a poll after the segment burst renews the stream on the poll window
        await tracked(
            FakeRequest(
                "/api/channels/octane/live.m3u8", "127.0.0.1", CHROME_USER_AGENT
            )
        )
        poll_timer = worker._active_streams[stream_key]
        await asyncio.sleep(0)

        assert poll_timer is not segment_timer
        assert segment_timer.cancelled()
        assert not poll_timer.done()

    asyncio.run(fetches())

    assert caplog.text.count("started streaming") == 1
    assert "stopped streaming" not in caplog.text


def test_server_worker_playlist_polls_use_the_poll_window(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test ServerWorker playlist polls renewing on the poll window."""
    # a poll renews the stream on the playlist poll window, sized for the
    # steady poll cadence rather than the segment window; the response here
    # carries no playlist to read a target duration from, so that is the
    # nominal window
    worker, _ = _build_server_worker(runtime, monkeypatch)
    caplog.set_level(logging.INFO)
    sleeps = []
    real_sleep = asyncio.sleep
    # the release event must belong to the loop scenario() runs on, so it
    # is created inside scenario and stashed here for gated_sleep
    holder = {}

    async def gated_sleep(seconds: float) -> None:
        # record the window, then park so the poll can cancel the timer
        # before it fires
        sleeps.append(seconds)
        await holder["release"].wait()

    monkeypatch.setattr("sxm.player.workers.server.asyncio.sleep", gated_sleep)

    async def handler(request: FakeRequest) -> None:
        pass

    tracked = _track(worker, handler)
    stream_key = ("127.0.0.1", CHROME_USER_AGENT, "octane")

    async def scenario() -> None:
        holder["release"] = asyncio.Event()
        # the client tunes its channel, starts streaming, then keeps polling
        await tracked(
            FakeRequest(
                "/api/channels/octane/live.m3u8", "127.0.0.1", CHROME_USER_AGENT
            )
        )
        await tracked(
            FakeRequest(
                "/api/channels/octane/live/seg1.aac", "127.0.0.1", CHROME_USER_AGENT
            )
        )
        # let the segment timer start and park
        await real_sleep(0)
        await tracked(
            FakeRequest(
                "/api/channels/octane/live.m3u8", "127.0.0.1", CHROME_USER_AGENT
            )
        )
        # release the parked poll timer and let the stop land
        holder["release"].set()
        await asyncio.wait_for(worker._active_streams[stream_key], timeout=1)

    asyncio.run(scenario())

    # the segment started the segment window and the poll replaced it with
    # the poll window; the cancelled segment timer never fired, so the one
    # stop comes from the poll window
    assert sleeps == [
        LIVE_SEGMENT_SECONDS * DISCONNECT_AFTER_SEGMENTS,
        PLAYLIST_POLL_DISCONNECT_SECONDS,
    ]
    assert caplog.text.count("started streaming") == 1
    assert "stopped streaming" in caplog.text


def test_server_worker_playlist_poll_window_follows_the_target_duration(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test ServerWorker sizing the poll window from the target duration."""
    # ffmpeg waits out the last listed segment before it reloads a playlist,
    # which is 19.75s once a clip's long final segment is listed; the poll
    # window follows the target duration of the playlist it served, so that
    # wait does not read as a disconnect
    worker, _ = _build_server_worker(runtime, monkeypatch)
    sleeps = []
    real_sleep = asyncio.sleep
    # the release event must belong to the loop scenario() runs on, so it
    # is created inside scenario and stashed here for gated_sleep
    holder = {}

    async def gated_sleep(seconds: float) -> None:
        # record the window, then park so the poll can cancel the timer
        # before it fires
        sleeps.append(seconds)
        await holder["release"].wait()

    monkeypatch.setattr("sxm.player.workers.server.asyncio.sleep", gated_sleep)

    async def handler(request: FakeRequest) -> web.Response:
        if request.path.endswith("/live.m3u8"):
            return web.Response(body=OCTANE_LONG_SEGMENT_PLAYLIST)
        return web.Response(body=b"")

    tracked = _track(worker, handler)
    stream_key = ("127.0.0.1", FFMPEG_USER_AGENT, "octane")

    async def scenario() -> None:
        holder["release"] = asyncio.Event()
        await tracked(
            FakeRequest(
                "/api/channels/octane/live.m3u8", "127.0.0.1", FFMPEG_USER_AGENT
            )
        )
        await tracked(
            FakeRequest(
                "/api/channels/octane/xtra/octane-stream/octane_clip1.aac",
                "127.0.0.1",
                FFMPEG_USER_AGENT,
            )
        )
        # let the segment timer start and park
        await real_sleep(0)
        await tracked(
            FakeRequest(
                "/api/channels/octane/live.m3u8", "127.0.0.1", FFMPEG_USER_AGENT
            )
        )
        # release the parked poll timer and let the stop land
        holder["release"].set()
        await asyncio.wait_for(worker._active_streams[stream_key], timeout=1)

    asyncio.run(scenario())

    # 30s, which outlasts the 19.75s the client waits before its next poll
    assert sleeps == [
        XTRA_SEGMENT_SECONDS * DISCONNECT_AFTER_SEGMENTS,
        LONG_SEGMENT_TARGET_DURATION * PLAYLIST_POLL_HEADROOM,
    ]


def test_server_worker_segment_touches_never_shorten_a_poll_deadline(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test ServerWorker segment fetches never shortening a poll deadline."""
    # ffmpeg fetches a playlist then its first segment moments later; the
    # poll renews the stream on the longer poll window and the segment
    # touch that follows must not shrink that deadline back to the segment
    # window, or a normal fetch gap (~12s once upstream latency jitters)
    # would fire a bogus disconnect
    worker, _ = _build_server_worker(runtime, monkeypatch)
    caplog.set_level(logging.INFO)

    async def handler(request: FakeRequest) -> None:
        pass

    tracked = _track(worker, handler)
    stream_key = ("127.0.0.1", FFMPEG_USER_AGENT, "octane")

    async def scenario() -> None:
        await tracked(
            FakeRequest(
                "/api/channels/octane/live/octane/HLS_octane_256k_v3/octane_256k_1.aac",
                "127.0.0.1",
                FFMPEG_USER_AGENT,
            )
        )
        await tracked(
            FakeRequest(
                "/api/channels/octane/live.m3u8", "127.0.0.1", FFMPEG_USER_AGENT
            )
        )
        poll_timer = worker._active_streams[stream_key]
        poll_deadline = worker._stream_deadlines[stream_key]

        # the segment touch lands ~40ms after the poll; its window is
        # shorter, so the poll deadline stands
        await tracked(
            FakeRequest(
                "/api/channels/octane/live/octane/HLS_octane_256k_v3/octane_256k_2.aac",
                "127.0.0.1",
                FFMPEG_USER_AGENT,
            )
        )
        assert worker._active_streams[stream_key] is poll_timer
        assert worker._stream_deadlines[stream_key] == poll_deadline

    asyncio.run(scenario())

    assert caplog.text.count("started streaming") == 1
    assert "stopped streaming" not in caplog.text


def test_server_worker_logs_disconnect_after_a_missed_window(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test ServerWorker logging a disconnect after a missed window."""
    # the disconnect timer fires DISCONNECT_AFTER_SEGMENTS segment windows
    # after the last fetch, logs the stop once, and a resumed fetch logs a
    # fresh start
    worker, _ = _build_server_worker(runtime, monkeypatch)
    caplog.set_level(logging.INFO)
    sleeps = []
    real_sleep = asyncio.sleep

    async def quick_sleep(seconds: float) -> None:
        # record the window, then yield once so the timer still runs as a task
        sleeps.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr("sxm.player.workers.server.asyncio.sleep", quick_sleep)

    async def handler(request: FakeRequest) -> None:
        pass

    tracked = _track(worker, handler)
    stream_key = ("127.0.0.1", CHROME_USER_AGENT, "octane")

    async def scenario() -> None:
        await tracked(
            FakeRequest(
                "/api/channels/octane/live.m3u8", "127.0.0.1", CHROME_USER_AGENT
            )
        )
        await tracked(
            FakeRequest(
                "/api/channels/octane/live/seg1.aac", "127.0.0.1", CHROME_USER_AGENT
            )
        )
        await asyncio.wait_for(worker._active_streams[stream_key], timeout=1)
        # a fetch after the disconnect starts a fresh session
        await tracked(
            FakeRequest(
                "/api/channels/octane/live/seg2.aac", "127.0.0.1", CHROME_USER_AGENT
            )
        )

    asyncio.run(scenario())

    # only the first timer runs to completion; the resumed session's timer
    # gets cancelled at loop shutdown, though the loop may give it a first
    # step first, so later recordings are not asserted
    assert sleeps[0] == LIVE_SEGMENT_SECONDS * DISCONNECT_AFTER_SEGMENTS
    assert caplog.text.count("started streaming") == 2
    assert caplog.text.count("stopped streaming") == 1
    assert (
        "client 127.0.0.1 stopped streaming channel octane (Chrome 120, Windows)"
        in caplog.text
    )


def test_server_worker_keeps_clients_sharing_an_ip_distinct(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test ServerWorker keeping clients that share an IP distinct."""
    # a stream is keyed by IP, user agent and channel, so the player's own
    # ffmpeg recorder and a browser behind the same IP stream separately
    # and each keeps its own channel attribution
    worker, _ = _build_server_worker(runtime, monkeypatch)
    caplog.set_level(logging.INFO)

    async def handler(request: FakeRequest) -> None:
        pass

    tracked = _track(worker, handler)

    async def fetches() -> None:
        await tracked(
            FakeRequest(
                "/api/channels/octane/live.m3u8", "127.0.0.1", CHROME_USER_AGENT
            )
        )
        await tracked(
            FakeRequest("/api/channels/nitro/live.m3u8", "127.0.0.1", FFMPEG_USER_AGENT)
        )
        await tracked(
            FakeRequest(
                "/api/channels/octane/live/seg1.aac", "127.0.0.1", CHROME_USER_AGENT
            )
        )
        await tracked(
            FakeRequest(
                "/api/channels/octane/live/seg1.aac", "127.0.0.1", FFMPEG_USER_AGENT
            )
        )

    asyncio.run(fetches())

    assert caplog.text.count("started streaming") == 2
    assert (
        "client 127.0.0.1 started streaming channel octane (Chrome 120, Windows)"
        in caplog.text
    )
    assert (
        "client 127.0.0.1 started streaming channel nitro (ffmpeg 58.76.100)"
        in caplog.text
    )
    assert set(worker._active_streams) == {
        ("127.0.0.1", CHROME_USER_AGENT, "octane"),
        ("127.0.0.1", FFMPEG_USER_AGENT, "nitro"),
    }


@pytest.mark.parametrize("route", ["live.aac", "live.m4a", "live.mp3"])
def test_server_worker_continuous_streams_log_start_and_stop(
    runtime: Runtime,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    route: str,
) -> None:
    """Test ServerWorker logging start and stop for continuous streams."""
    # a live.aac/live.m4a/live.mp3 request is one continuous stream: its own
    # request lifetime brackets the start/stop log pair and no inactivity
    # timer applies
    worker, _ = _build_server_worker(runtime, monkeypatch)
    caplog.set_level(logging.INFO)
    served = []

    async def handler(request: FakeRequest) -> web.Response:
        served.append(request.path)
        return web.Response(body=b"")

    tracked = _track(worker, handler)

    async def fetches() -> None:
        await tracked(
            FakeRequest(f"/api/channels/octane/{route}", "127.0.0.1", FFMPEG_USER_AGENT)
        )

    asyncio.run(fetches())

    assert caplog.text.count("started streaming") == 1
    assert caplog.text.count("stopped streaming") == 1
    assert "channel octane (ffmpeg 58.76.100)" in caplog.text
    # a continuous listen needs no inactivity timer
    assert worker._active_streams == {}
    assert len(served) == 1


def test_server_worker_ignores_unrouted_paths(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test ServerWorker stream tracking ignoring unrouted paths."""
    # paths outside the routed API (canonicalized redirects, 404s that
    # slipped through, unknown routes) touch neither the tracker nor the
    # disconnect timers
    worker, _ = _build_server_worker(runtime, monkeypatch)
    caplog.set_level(logging.INFO)
    served = []

    async def handler(request: FakeRequest) -> web.Response:
        served.append(request.path)
        return web.Response(body=b"")

    tracked = _track(worker, handler)

    async def fetches() -> None:
        await tracked(FakeRequest("/", "127.0.0.1", CHROME_USER_AGENT))
        await tracked(
            FakeRequest(
                "/api/channels/octane/live.m3u8/", "127.0.0.1", CHROME_USER_AGENT
            )
        )

    asyncio.run(fetches())

    assert "started streaming" not in caplog.text
    assert worker._active_streams == {}
    assert len(served) == 2


def test_server_worker_attributes_live_segments_from_their_path(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test ServerWorker attributing live segments from their path."""
    # live segment paths embed their channel, so a segment fetch attributes
    # with no playlist fetch at all and interleaved playlists of another
    # channel cannot steal the attribution
    worker, _ = _build_server_worker(runtime, monkeypatch)
    caplog.set_level(logging.INFO)

    async def handler(_request: FakeRequest) -> web.Response:
        return web.Response(body=b"")

    tracked = _track(worker, handler)

    async def fetches() -> None:
        # the client tunes nitro first; the octane segment still attributes to
        # octane because the channel comes from the segment path
        await tracked(
            FakeRequest("/api/channels/nitro/live.m3u8", "127.0.0.1", FFMPEG_USER_AGENT)
        )
        await tracked(
            FakeRequest(
                "/api/channels/octane/live/octane/HLS_octane_256k_v3/octane_256k_1.aac",
                "127.0.0.1",
                FFMPEG_USER_AGENT,
            )
        )
        await tracked(
            FakeRequest(
                "/api/channels/nitro/live/nitro/HLS_nitro_256k_v3/nitro_256k_1.aac",
                "127.0.0.1",
                FFMPEG_USER_AGENT,
            )
        )

    asyncio.run(fetches())

    assert caplog.text.count("started streaming") == 2
    assert (
        "client 127.0.0.1 started streaming channel octane (ffmpeg 58.76.100)"
        in caplog.text
    )
    assert (
        "client 127.0.0.1 started streaming channel nitro (ffmpeg 58.76.100)"
        in caplog.text
    )
    assert set(worker._active_streams) == {
        ("127.0.0.1", FFMPEG_USER_AGENT, "octane"),
        ("127.0.0.1", FFMPEG_USER_AGENT, "nitro"),
    }


def test_server_worker_resolves_guid_segment_paths_to_catalog_ids(
    runtime: Runtime,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    xm_channels_response: list[dict[str, Any]],
) -> None:
    """Test ServerWorker resolving guid segment paths to catalog ids."""
    # live segment paths name their channel by guid while playlist files use
    # the channel id; the catalog folds every channel key onto the id so one
    # physical stream keeps one key and the logs name the id
    worker, _ = _build_server_worker(runtime, monkeypatch)
    worker._index_channels(xm_channels_response)
    caplog.set_level(logging.INFO)

    async def handler(_request: FakeRequest) -> web.Response:
        return web.Response(body=b"")

    tracked = _track(worker, handler)

    async def fetches() -> None:
        await tracked(
            FakeRequest(
                "/api/channels/octane/live/0fed9647-cc82-24d7-526d-98762e8a52cd/"
                "HLS_octane_256k_v3/octane_256k_1.aac",
                "127.0.0.1",
                FFMPEG_USER_AGENT,
            )
        )

    asyncio.run(fetches())

    assert caplog.text.count("started streaming") == 1
    assert (
        "client 127.0.0.1 started streaming channel octane (ffmpeg 58.76.100)"
        in caplog.text
    )
    assert set(worker._active_streams) == {("127.0.0.1", FFMPEG_USER_AGENT, "octane")}


def test_server_worker_playlist_polls_renew_guid_attributed_segment_stream(
    runtime: Runtime,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    xm_channels_response: list[dict[str, Any]],
) -> None:
    """Test ServerWorker playlist polls renewing a guid-attributed stream."""
    # a stream whose segments are attributed by guid and whose playlist is
    # requested by id is still one stream: the polls renew the segment
    # stream's timer instead of letting it fire between segment bursts
    worker, _ = _build_server_worker(runtime, monkeypatch)
    worker._index_channels(xm_channels_response)
    caplog.set_level(logging.INFO)

    async def handler(_request: FakeRequest) -> web.Response:
        return web.Response(body=b"")

    tracked = _track(worker, handler)
    stream_key = ("127.0.0.1", FFMPEG_USER_AGENT, "octane")

    async def fetches() -> None:
        await tracked(
            FakeRequest(
                "/api/channels/octane/live/0fed9647-cc82-24d7-526d-98762e8a52cd/"
                "HLS_octane_256k_v3/octane_256k_1.aac",
                "127.0.0.1",
                FFMPEG_USER_AGENT,
            )
        )
        segment_timer = worker._active_streams[stream_key]

        await tracked(
            FakeRequest(
                "/api/channels/octane/live.m3u8", "127.0.0.1", FFMPEG_USER_AGENT
            )
        )
        poll_timer = worker._active_streams[stream_key]
        await asyncio.sleep(0)

        assert poll_timer is not segment_timer
        assert segment_timer.cancelled()
        assert not poll_timer.done()

    asyncio.run(fetches())

    assert caplog.text.count("started streaming") == 1
    assert "stopped streaming" not in caplog.text


def test_server_worker_attributes_live_segments_from_playlist_contents(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test ServerWorker attributing live segments from playlist contents."""
    # live playlists served from token-style urls carry relative segment
    # paths with no channel in them, so serving a playlist records the
    # channel of each segment name it handed out; identical clients (same IP,
    # same ffmpeg user agent) streaming different live channels interleave
    # their playlist refreshes and each segment still attributes to the
    # channel of the playlist that carried it
    worker, _ = _build_server_worker(runtime, monkeypatch)
    caplog.set_level(logging.INFO)

    playlist_bodies = {
        "/api/channels/octane/live.m3u8": OCTANE_LIVE_PLAYLIST,
        "/api/channels/nitro/live.m3u8": NITRO_LIVE_PLAYLIST,
    }

    async def handler(request: FakeRequest) -> web.Response:
        if request.path in playlist_bodies:
            return web.Response(body=playlist_bodies[request.path])
        return web.Response(body=b"")

    tracked = _track(worker, handler)

    async def fetches() -> None:
        await tracked(
            FakeRequest(
                "/api/channels/octane/live.m3u8", "127.0.0.1", FFMPEG_USER_AGENT
            )
        )
        await tracked(
            FakeRequest("/api/channels/nitro/live.m3u8", "127.0.0.1", FFMPEG_USER_AGENT)
        )
        await tracked(
            FakeRequest(
                "/api/channels/nitro/v1/token-nitro/256k/nitro_seg1.aac",
                "127.0.0.1",
                FFMPEG_USER_AGENT,
            )
        )
        await tracked(
            FakeRequest(
                "/api/channels/octane/v1/token-octane/256k/octane_seg1.aac",
                "127.0.0.1",
                FFMPEG_USER_AGENT,
            )
        )

    asyncio.run(fetches())

    assert caplog.text.count("started streaming") == 2
    # nitro's segment was fetched first even though octane's playlist was
    # served last, so nitro's start lands before octane's
    assert caplog.text.index("channel nitro") < caplog.text.index("channel octane")
    assert set(worker._active_streams) == {
        ("127.0.0.1", FFMPEG_USER_AGENT, "octane"),
        ("127.0.0.1", FFMPEG_USER_AGENT, "nitro"),
    }


def test_server_worker_attributes_xtra_segments_from_playlist_contents(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test ServerWorker attributing XTRA segments from playlist contents."""
    # xtra segment paths carry no channel, so serving a playlist records the
    # channel of each segment name it handed out; identical clients (same IP,
    # same ffmpeg user agent) streaming different xtra channels interleave
    # their playlist refreshes and each segment still attributes to the channel
    # of the playlist that carried it
    worker, _ = _build_server_worker(runtime, monkeypatch)
    caplog.set_level(logging.INFO)

    playlist_bodies = {
        "/api/channels/octane/live.m3u8": OCTANE_XTRA_PLAYLIST,
        "/api/channels/nitro/live.m3u8": NITRO_XTRA_PLAYLIST,
    }

    async def handler(request: FakeRequest) -> web.Response:
        if request.path in playlist_bodies:
            return web.Response(body=playlist_bodies[request.path])
        return web.Response(body=b"")

    tracked = _track(worker, handler)

    async def fetches() -> None:
        await tracked(
            FakeRequest(
                "/api/channels/octane/live.m3u8", "127.0.0.1", FFMPEG_USER_AGENT
            )
        )
        await tracked(
            FakeRequest("/api/channels/nitro/live.m3u8", "127.0.0.1", FFMPEG_USER_AGENT)
        )
        await tracked(
            FakeRequest(
                "/api/channels/octane/xtra/octane-stream/octane_clip1.aac",
                "127.0.0.1",
                FFMPEG_USER_AGENT,
            )
        )
        await tracked(
            FakeRequest(
                "/api/channels/nitro/xtra/nitro-stream/nitro_clip1.aac",
                "127.0.0.1",
                FFMPEG_USER_AGENT,
            )
        )

    asyncio.run(fetches())

    assert caplog.text.count("started streaming") == 2
    # octane's segment was fetched first even though nitro's playlist was
    # served last, so octane's start lands before nitro's
    assert caplog.text.index("channel octane") < caplog.text.index("channel nitro")
    assert set(worker._active_streams) == {
        ("127.0.0.1", FFMPEG_USER_AGENT, "octane"),
        ("127.0.0.1", FFMPEG_USER_AGENT, "nitro"),
    }


def test_server_worker_ships_anchors_for_live_segment_paths(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test ServerWorker shipping anchors for live segment paths."""
    # a live segment path names its channel, so its air time anchors that
    # channel's stream file without any per-client bookkeeping
    worker, _ = _build_server_worker(runtime, monkeypatch)
    monkeypatch.setattr("sxm.player.workers.server.monotonic", lambda: 100.0)

    worker._on_segment_air("live/octane/primary/seg1.aac", 1000.0)

    event = runtime.event_queue.safe_get(timeout=5)
    assert event is not None
    assert event.msg_type == EventTypes.UPDATE_STREAM_ANCHOR
    assert event.msg == ("octane", 1000.0, 100.0)


def test_server_worker_prefers_requesting_channel_for_xtra_anchors(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test ServerWorker preferring the requesting channel for XTRA anchors."""
    # xtra paths are shared across channels, so the requesting URL channel
    # wins over the playlist-content attribution when no path embeds one
    worker, _ = _build_server_worker(runtime, monkeypatch)
    monkeypatch.setattr("sxm.player.workers.server.monotonic", lambda: 100.0)
    worker._note_playlist_segments("octane", SimpleNamespace(body=OCTANE_XTRA_PLAYLIST))

    worker._on_segment_air("xtra/octane-stream/octane_clip1.aac", 1000.0, "nitro")

    event = runtime.event_queue.safe_get(timeout=5)
    assert event is not None
    assert event.msg_type == EventTypes.UPDATE_STREAM_ANCHOR
    assert event.msg == ("nitro", 1000.0, 100.0)


def test_server_worker_ships_anchors_for_xtra_segments_from_playlist_contents(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test ServerWorker shipping XTRA anchors from playlist contents."""
    # xtra segment paths carry no channel of their own, so the anchor rides
    # on the playlist-content attribution the same way segment fetches do
    worker, _ = _build_server_worker(runtime, monkeypatch)
    monkeypatch.setattr("sxm.player.workers.server.monotonic", lambda: 100.0)
    worker._note_playlist_segments("octane", SimpleNamespace(body=OCTANE_XTRA_PLAYLIST))

    worker._on_segment_air("xtra/octane-stream/octane_clip1.aac", 1000.0)

    event = runtime.event_queue.safe_get(timeout=5)
    assert event is not None
    assert event.msg_type == EventTypes.UPDATE_STREAM_ANCHOR
    assert event.msg == ("octane", 1000.0, 100.0)


def test_server_worker_folds_guid_anchor_channels_onto_catalog_ids(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test ServerWorker folding guid anchor channels onto catalog ids."""
    # live segment paths name their channel by guid; the anchor identifies
    # the same stream file the scoped pipeline uses, so it must carry the
    # catalog id
    worker, _ = _build_server_worker(runtime, monkeypatch)
    monkeypatch.setattr("sxm.player.workers.server.monotonic", lambda: 100.0)
    worker._channel_name_map = {"0fed9647-cc82-24d7-526d-98762e8a52cd": "octane"}

    worker._on_segment_air(
        "live/0fed9647-cc82-24d7-526d-98762e8a52cd/primary/seg1.aac", 1000.0
    )

    event = runtime.event_queue.safe_get(timeout=5)
    assert event is not None
    assert event.msg_type == EventTypes.UPDATE_STREAM_ANCHOR
    assert event.msg == ("octane", 1000.0, 100.0)


def test_server_worker_skips_anchor_broadcasts_within_a_second_of_drift(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test ServerWorker skipping anchor broadcasts within a second of drift."""
    # a segment's air time plus the local clock implies the stream file's
    # radio-time position 0; that relationship is stable while a stream
    # plays straight through, so only a real discontinuity re-anchors it
    worker, _ = _build_server_worker(runtime, monkeypatch)
    clock = iter([100.0, 110.0, 120.0, 130.0])
    monkeypatch.setattr("sxm.player.workers.server.monotonic", lambda: next(clock))

    # radio 1009 @ mono 110 sits at the same file position as radio 1000 @
    # mono 100, so the second segment is skipped; radio 1012 @ mono 120 and
    # radio 1032 @ mono 130 both imply a moved file position and re-anchor
    worker._on_segment_air("live/octane/primary/seg1.aac", 1000.0)
    worker._on_segment_air("live/octane/primary/seg2.aac", 1009.0)
    worker._on_segment_air("live/octane/primary/seg3.aac", 1012.0)
    worker._on_segment_air("live/octane/primary/seg4.aac", 1032.0)

    events = [
        runtime.event_queue.safe_get(timeout=5),
        runtime.event_queue.safe_get(timeout=5),
        runtime.event_queue.safe_get(timeout=5),
    ]
    assert [event.msg for event in events if event is not None] == [
        ("octane", 1000.0, 100.0),
        ("octane", 1012.0, 120.0),
        ("octane", 1032.0, 130.0),
    ]
    assert runtime.event_queue.safe_get() is None


def test_server_worker_ignores_unattributable_segment_anchors(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test ServerWorker ignoring segment anchors it cannot attribute."""
    # a segment no playlist carried and no live path names cannot anchor
    # any stream, so it broadcasts nothing instead of guessing
    worker, _ = _build_server_worker(runtime, monkeypatch)
    monkeypatch.setattr("sxm.player.workers.server.monotonic", lambda: 100.0)

    worker._on_segment_air("xtra/unknown-stream/clip.aac", 1000.0)
    worker._on_segment_air("live/seg1.aac", 1000.0)

    assert runtime.event_queue.safe_get() is None


def test_server_worker_forgets_stale_segment_mappings(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test ServerWorker forgetting stale segment mappings."""
    # an xtra segment name no playlist has carried recently is gone from the
    # map, so a client replaying it attributes nothing
    worker, _ = _build_server_worker(runtime, monkeypatch)
    stale_seen = monotonic() - SEGMENT_CHANNEL_TTL_SECONDS - 1
    worker._segment_channels["xtra/stream/gone.aac"] = ("octane", stale_seen)

    assert worker._segment_channel("xtra/stream/gone.aac") is None
    assert "xtra/stream/gone.aac" not in worker._segment_channels
    assert worker._segment_channel("xtra/stream/unknown.aac") is None


def test_server_worker_xtra_streams_disconnect_on_xtra_windows(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test ServerWorker disconnecting XTRA streams on XTRA windows."""
    # XTRA playlists carry longer segments than live channels, so an xtra
    # stream's disconnect timer waits 1.5 xtra windows, not live ones
    worker, _ = _build_server_worker(runtime, monkeypatch)
    caplog.set_level(logging.INFO)
    sleeps = []
    real_sleep = asyncio.sleep

    async def quick_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr("sxm.player.workers.server.asyncio.sleep", quick_sleep)

    async def handler(request: FakeRequest) -> None:
        pass

    tracked = _track(worker, handler)
    stream_key = ("127.0.0.1", CHROME_USER_AGENT, "bleeps")

    async def scenario() -> None:
        await tracked(
            FakeRequest(
                "/api/channels/bleeps/live.m3u8", "127.0.0.1", CHROME_USER_AGENT
            )
        )
        await tracked(
            FakeRequest(
                "/api/channels/bleeps/xtra/clip/seg.aac", "127.0.0.1", CHROME_USER_AGENT
            )
        )
        await asyncio.wait_for(worker._active_streams[stream_key], timeout=1)

    asyncio.run(scenario())

    assert sleeps == [XTRA_SEGMENT_SECONDS * DISCONNECT_AFTER_SEGMENTS]
    assert "client 127.0.0.1 stopped streaming channel bleeps" in caplog.text


def test_server_worker_hands_credentials_to_sxm_client(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test ServerWorker handing the connection parameters to the SXM client."""
    # the CLI's connection parameters reach the SXM client, which also gets
    # the worker's metadata hook to call on playlist updates
    _, sxm = _build_server_worker(runtime, monkeypatch)
    assert sxm.constructor_kwargs["quality"] == QualitySize.LARGE_256k
    assert callable(sxm.constructor_kwargs["update_handler"])


def test_server_worker_update_hook_ships_playlist_metadata(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test ServerWorker update hook shipping playlist metadata."""
    # metadata the SXM client reports on playlist updates lands on the
    # shared event queue as UPDATE_METADATA
    _, sxm = _build_server_worker(runtime, monkeypatch)

    sxm.constructor_kwargs["update_handler"]({"song": {"name": "New Song"}})

    event = runtime.event_queue.safe_get(timeout=5)
    assert event is not None
    assert event.msg_type == EventTypes.UPDATE_METADATA
    assert event.msg == {"song": {"name": "New Song"}}


def test_server_worker_publishes_channel_list(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test ServerWorker.send_channel_list publishing the channel list."""
    # send_channel_list ships the startup lineup with the extra channels
    # included, matching what the proxy serves at /api/channels/
    worker, sxm = _build_server_worker(runtime, monkeypatch)
    channels = [
        {
            "entity": {
                "id": "0fed9647-cc82-24d7-526d-98762e8a52cd",
                "texts": {
                    "title": {"default": "Octane"},
                    "slug": {"default": "octane"},
                    "description": {},
                },
                "images": {},
            },
            "decorations": {},
        }
    ]
    sxm.async_client.channels = channels

    asyncio.run(worker.send_channel_list())

    assert sxm.async_client.channel_calls == [True]
    event = runtime.event_queue.safe_get(timeout=5)
    assert event is not None
    assert event.msg_type == EventTypes.UPDATE_CHANNELS
    assert event.msg == channels
    # the catalog lineup also primes the channel-key lookup used by the
    # stream tracking
    assert worker._canonical_channel("0fed9647-cc82-24d7-526d-98762e8a52cd") == "octane"


def test_server_worker_run_serves_the_proxy_until_terminated(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test ServerWorker.run serving the proxy until terminated."""
    # run wires the whole server: authenticate on the serving loop, ship
    # the channel list, mount the proxy handler on every route, serve on
    # the CLI host/port; a termination during run_app is swallowed so
    # shutdown stays graceful
    worker, sxm = _build_server_worker(runtime, monkeypatch)
    sxm.async_client.channels = []
    handlers = []
    apps = []
    loops = []
    caplog.set_level(logging.INFO)

    def fake_make_apis(
        client: FakeAsyncClient,
        precache: bool | None = None,
        on_segment: Callable[[str, float, str], None] | None = None,
    ) -> dict[str, object]:
        handlers.append((client, precache, on_segment))

        class FakeHandler:
            def routes_for(self, _prefix: str) -> list[ProxyRoute]:
                return []

        return {"channels": FakeHandler()}

    def fake_run_app(app: web.Application, **kwargs: object) -> None:
        apps.append((app, kwargs))
        loop = asyncio.new_event_loop()
        loops.append(loop)
        # mirrors AppRunner.setup: freeze the startup signal, run startup,
        # then unwind the entered cleanup contexts on the same loop
        app.on_startup.freeze()
        try:
            loop.run_until_complete(app.startup())
            raise TerminateInterrupt
        finally:
            loop.run_until_complete(app.cleanup())
            loop.close()

    monkeypatch.setattr("sxm.player.workers.server.make_apis", fake_make_apis)
    monkeypatch.setattr("sxm.player.workers.server.web.run_app", fake_run_app)

    request_logger = logging.getLogger("sxm.player.server.request")
    try:
        worker.run()

        # access logs are demoted to debug while the server runs
        assert request_logger.info.__func__ is request_logger.debug.__func__
        assert "has started on http://127.0.0.1:59999" in caplog.text
    finally:
        request_logger.__dict__.pop("info", None)
        request_logger.__dict__.pop("_info", None)

    assert sxm.async_client.authenticated is True
    # the session authenticates on the loop that serves it, so the shared
    # HTTP session never opens connections on a foreign event loop
    assert sxm.async_client.auth_loop is loops[0]
    assert sxm.async_client.channel_calls == [True]
    assert sxm.async_client.closed is True
    assert handlers == [(sxm.async_client, False, worker._on_segment_air)]

    app, kwargs = apps[0]
    assert isinstance(app, web.Application)
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == 59999
    assert kwargs["print"] is None
    assert kwargs["access_log"] is request_logger

    # every path is mounted on the proxy handler: one catch-all resource
    # carrying both the GET route and its HEAD twin
    resources = list(app.router.resources())
    assert [resource.canonical for resource in resources] == ["/{_}"]
    assert {route.method for route in app.router.routes()} == {"GET", "HEAD"}


def test_server_worker_run_raises_when_auth_fails(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test ServerWorker.run raising when authentication fails."""
    # a failed login is fatal for the worker: run re-raises so the parent
    # reaps it, and the channel list is never shipped
    worker, sxm = _build_server_worker(runtime, monkeypatch)
    sxm.async_client.authentication_error = RuntimeError("bad credentials")
    caplog.set_level(logging.ERROR)

    def fake_run_app(app: web.Application, **_kwargs: object) -> None:
        loop = asyncio.new_event_loop()
        app.on_startup.freeze()
        try:
            loop.run_until_complete(app.startup())
        finally:
            loop.run_until_complete(app.cleanup())
            loop.close()

    monkeypatch.setattr("sxm.player.workers.server.web.run_app", fake_run_app)

    with pytest.raises(RuntimeError, match="bad credentials"):
        worker.run()

    assert "SXM authentication failed" in caplog.text
    assert sxm.async_client.channel_calls == []
    assert not worker.startup_event.is_set()


def test_server_worker_run_raises_when_bind_fails(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test ServerWorker.run dying right away when the port cannot be bound."""
    # a bind failure is fatal for the worker: run re-raises so the process
    # dies before it signals ready, and the parent's startup wait notices
    # the dead process and fails immediately instead of waiting out the
    # startup timeout
    worker, _sxm = _build_server_worker(runtime, monkeypatch)
    caplog.set_level(logging.ERROR)

    def fake_run_app(_app: web.Application, **_kwargs: object) -> None:
        msg = "address already in use"
        raise OSError(msg)

    monkeypatch.setattr("sxm.player.workers.server.web.run_app", fake_run_app)

    with pytest.raises(OSError, match="address already in use"):
        worker.run()

    assert "Could not bind 127.0.0.1:59999" in caplog.text
    assert not worker.startup_event.is_set()


def test_server_worker_signals_ready_once_client_is_ready(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test ServerWorker signaling startup once the client is ready."""
    # the startup event is the "client ready" signal: it fires from the
    # aiohttp startup context after authentication and the channel lineup
    # ship, not when the worker process launches
    worker, sxm = _build_server_worker(runtime, monkeypatch)
    assert not worker.startup_event.is_set()

    async def drive_context() -> None:
        ctx = worker._sxm_client_ctx(web.Application())
        assert isinstance(ctx, AsyncGenerator)
        # the ready signal fires before the yield hands control back to
        # aiohttp, i.e. before the listener accepts requests
        await ctx.__anext__()
        assert worker.startup_event.is_set()
        await ctx.aclose()

    asyncio.run(drive_context())

    assert worker.startup_event.is_set()
    assert sxm.async_client.authenticated


def test_server_worker_metronome_ships_offsets(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test ServerWorker metronome loop shipping measured offsets."""
    # the metronome poller ships measured offsets and rides out failed
    # measurements; None offsets are not shipped. Driven through the
    # worker's own poller loop (the only entry point that runs it)
    worker, sxm = _build_server_worker(runtime, monkeypatch)
    sxm.async_client.offsets = [12.5, None, RuntimeError("flaky measurement")]
    sleeps = []

    async def fake_sleep(seconds: int) -> None:
        sleeps.append(seconds)
        if len(sleeps) >= 3:
            raise TerminateInterrupt

    monkeypatch.setattr("sxm.player.workers.server.asyncio.sleep", fake_sleep)

    with pytest.raises(TerminateInterrupt):
        asyncio.run(worker._metronome_loop())

    assert sleeps == [METRONOME_INTERVAL, METRONOME_INTERVAL, METRONOME_INTERVAL]
    assert "Metronome offset refresh failed" in caplog.text

    events = list(runtime.event_queue.drain())
    assert [event.msg for event in events] == [12.5]
    assert all(event.msg_type == EventTypes.UPDATE_OFFSET for event in events)


def test_server_worker_cleanup_context_releases_client(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test ServerWorker cleanup context releasing the SXM client."""
    # while the app serves, the metronome runs; once aiohttp finishes the
    # cleanup context, the poller is cancelled and the SXM session closed
    # on the still-alive loop
    worker, sxm = _build_server_worker(runtime, monkeypatch)
    sxm.async_client.offsets = [7.0]
    drive_loops = []

    async def drive_context() -> None:
        ctx = worker._sxm_client_ctx(web.Application())
        assert isinstance(ctx, AsyncGenerator)
        drive_loops.append(asyncio.get_running_loop())
        await ctx.__anext__()
        # let the metronome task take its first step
        await asyncio.sleep(0)
        await ctx.aclose()

    asyncio.run(drive_context())

    assert sxm.async_client.auth_loop is drive_loops[0]
    assert sxm.async_client.closed is True

    # the startup lineup ships before the first metronome offset
    events = list(runtime.event_queue.drain())
    assert [event.msg_type for event in events] == [
        EventTypes.UPDATE_CHANNELS,
        EventTypes.UPDATE_OFFSET,
    ]
    assert events[-1].msg == 7.0


def test_server_worker_cleanup_context_cancels_stream_timers(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test ServerWorker cleanup context cancelling stream timers."""
    # streams still live at shutdown lose their disconnect timers silently;
    # a stop would be misleading once the server has already stopped
    worker, sxm = _build_server_worker(runtime, monkeypatch)
    sxm.async_client.offsets = []
    caplog.set_level(logging.INFO)

    async def handler(request: FakeRequest) -> None:
        pass

    async def drive_context() -> asyncio.Task[None]:
        ctx = worker._sxm_client_ctx(web.Application())
        assert isinstance(ctx, AsyncGenerator)
        await ctx.__anext__()
        tracked = _track(worker, handler)
        await tracked(
            FakeRequest(
                "/api/channels/octane/live.m3u8", "127.0.0.1", CHROME_USER_AGENT
            )
        )
        await tracked(
            FakeRequest(
                "/api/channels/octane/live/seg1.aac", "127.0.0.1", CHROME_USER_AGENT
            )
        )
        timer = next(iter(worker._active_streams.values()))
        await ctx.aclose()
        return timer

    timer = asyncio.run(drive_context())

    assert timer.cancelled()
    assert sxm.async_client.closed is True
    assert "started streaming channel octane" in caplog.text
    assert "stopped streaming" not in caplog.text


def test_server_worker_builds_client_with_http_cache_scope(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test ServerWorker building its client with the http cache scope."""
    _, client = _build_server_worker(runtime, monkeypatch)
    assert client.constructor_kwargs["channel_cache"] is True
    assert client.constructor_kwargs["channel_cache_scope"] == "http"
