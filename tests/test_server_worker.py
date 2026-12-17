import asyncio
import logging
from multiprocessing import Event

import pytest
from aiohttp import web
from sxm import QualitySize, RegionChoice
from sxm.client import METRONOME_INTERVAL

from sxm_player import TerminateInterrupt
from sxm_player.queue import EventTypes, Queue
from sxm_player.workers import ServerWorker


class FakeAsyncClient:
    """Stands in for the async SXM client the proxy serves: auth and
    channel fetches are recorded, offset polls return queued values (None,
    a float, or an exception to raise), and the session close is recorded."""

    def __init__(self):
        self.authenticated = False
        self.authentication_error = None
        self.auth_loop = None
        self.channel_calls = []
        self.channels = []
        self.configuration = {}
        self.offsets = []
        self.closed = False

    async def authenticate(self):
        self.auth_loop = asyncio.get_running_loop()
        if self.authentication_error is not None:
            raise self.authentication_error
        self.authenticated = True

    async def get_configuration(self):
        return self.configuration

    async def get_channels(self, xtra_channels):
        self.channel_calls.append(xtra_channels)
        return self.channels

    async def get_offset(self):
        value = self.offsets.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    async def close(self):
        self.closed = True


class FakeSXMClient:
    """Stands in for the sync SXM client: construction parameters are
    recorded and the async client is faked; nothing touches the network."""

    def __init__(self, **kwargs):
        self.constructor_kwargs = kwargs
        self.async_client = FakeAsyncClient()


@pytest.fixture
def runtime():
    # in-process stand-in for what `Runner` hands a spawned worker
    class Runtime:
        def __init__(self):
            self.startup_event = Event()
            self.shutdown_event = Event()
            self.local_shutdown_event = Event()
            self.event_queue = Queue()

        def build(self, worker_class, *lead_args, **kwargs):
            # mirrors how Runner.worker_wrapper builds workers: lead args
            # first, base-worker arguments as keywords
            return worker_class(
                *lead_args,
                startup_event=self.startup_event,
                shutdown_event=self.shutdown_event,
                local_shutdown_event=self.local_shutdown_event,
                event_queue=self.event_queue,
                **kwargs,
            )

    rt = Runtime()
    yield rt

    rt.event_queue.safe_close()


def _build_server_worker(runtime, monkeypatch):
    """ServerWorker with the SXM client patched out; returns the worker
    alongside the fake client it was handed."""

    created = []

    def fake_client(**kwargs):
        client = FakeSXMClient(**kwargs)
        created.append(client)
        return client

    monkeypatch.setattr("sxm_player.workers.server.SXMClient", fake_client)

    worker = runtime.build(
        ServerWorker,
        59999,
        "127.0.0.1",
        "user",
        "password",
        RegionChoice.US,
        QualitySize.LARGE_256k,
        False,
    )
    return worker, created[0]


def test_server_worker_hands_credentials_to_sxm_client(runtime, monkeypatch):
    # the CLI's connection parameters reach the SXM client, which also gets
    # the worker's metadata hook to call on playlist updates
    _, sxm = _build_server_worker(runtime, monkeypatch)

    assert sxm.constructor_kwargs["username"] == "user"
    assert sxm.constructor_kwargs["password"] == "password"
    assert sxm.constructor_kwargs["region"] == RegionChoice.US
    assert sxm.constructor_kwargs["quality"] == QualitySize.LARGE_256k
    assert callable(sxm.constructor_kwargs["update_handler"])


def test_server_worker_update_hook_ships_playlist_metadata(runtime, monkeypatch):
    # metadata the SXM client reports on playlist updates lands on the
    # shared event queue as UPDATE_METADATA
    _, sxm = _build_server_worker(runtime, monkeypatch)

    sxm.constructor_kwargs["update_handler"]({"song": {"name": "New Song"}})

    event = runtime.event_queue.safe_get(timeout=5)
    assert event is not None
    assert event.msg_type == EventTypes.UPDATE_METADATA
    assert event.msg == {"song": {"name": "New Song"}}


def test_server_worker_publishes_channel_list(runtime, monkeypatch):
    # send_channel_list ships the startup lineup with the extra channels
    # included, matching what the proxy serves at /channels/
    worker, sxm = _build_server_worker(runtime, monkeypatch)
    sxm.async_client.channels = [{"channelId": "octane", "name": "Octane"}]

    asyncio.run(worker.send_channel_list())

    assert sxm.async_client.channel_calls == [True]
    event = runtime.event_queue.safe_get(timeout=5)
    assert event is not None
    assert event.msg_type == EventTypes.UPDATE_CHANNELS
    assert event.msg == [{"channelId": "octane", "name": "Octane"}]


def test_server_worker_run_serves_the_proxy_until_terminated(
    runtime, monkeypatch, caplog
):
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

    def fake_make_http_handler(client, precache=None):
        handlers.append((client, precache))

        async def handler(request):
            return None

        return handler

    def fake_run_app(app, **kwargs):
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

    monkeypatch.setattr(
        "sxm_player.workers.server.make_http_handler", fake_make_http_handler
    )
    monkeypatch.setattr("sxm_player.workers.server.web.run_app", fake_run_app)

    request_logger = logging.getLogger("sxm_player.server.request")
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
    assert handlers == [(sxm.async_client, False)]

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


def test_server_worker_run_raises_when_auth_fails(runtime, monkeypatch, caplog):
    # a failed login is fatal for the worker: run re-raises so the parent
    # reaps it, and the channel list is never shipped
    worker, sxm = _build_server_worker(runtime, monkeypatch)
    sxm.async_client.authentication_error = RuntimeError("bad credentials")
    caplog.set_level(logging.ERROR)

    def fake_run_app(app, **kwargs):
        loop = asyncio.new_event_loop()
        app.on_startup.freeze()
        try:
            loop.run_until_complete(app.startup())
        finally:
            loop.run_until_complete(app.cleanup())
            loop.close()

    monkeypatch.setattr("sxm_player.workers.server.web.run_app", fake_run_app)

    with pytest.raises(RuntimeError, match="bad credentials"):
        worker.run()

    assert "SXM authentication failed" in caplog.text
    assert sxm.async_client.channel_calls == []


def test_server_worker_metronome_ships_offsets(runtime, monkeypatch, caplog):
    # the metronome poller ships measured offsets and rides out failed
    # measurements; None offsets are not shipped. Driven through the
    # worker's own poller loop (the only entry point that runs it)
    worker, sxm = _build_server_worker(runtime, monkeypatch)
    sxm.async_client.offsets = [12.5, None, RuntimeError("flaky measurement")]
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= 3:
            raise TerminateInterrupt

    monkeypatch.setattr("sxm_player.workers.server.asyncio.sleep", fake_sleep)

    with pytest.raises(TerminateInterrupt):
        asyncio.run(worker._metronome_loop())

    assert sleeps == [METRONOME_INTERVAL, METRONOME_INTERVAL, METRONOME_INTERVAL]
    assert "Metronome offset refresh failed" in caplog.text

    events = list(runtime.event_queue.drain())
    assert [event.msg for event in events] == [12.5]
    assert all(event.msg_type == EventTypes.UPDATE_OFFSET for event in events)


def test_server_worker_cleanup_context_releases_client(runtime, monkeypatch):
    # while the app serves, the metronome runs; once aiohttp finishes the
    # cleanup context, the poller is cancelled and the SXM session closed
    # on the still-alive loop
    worker, sxm = _build_server_worker(runtime, monkeypatch)
    sxm.async_client.offsets = [7.0]
    drive_loops = []

    async def drive_context():
        ctx = worker._sxm_client_ctx(web.Application())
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
