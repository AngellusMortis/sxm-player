"""End-to-end tests for the public SXM clients against a fake SXM server.

The fake server serves the same response shapes as the SXM REST API from
the sample fixtures in `tests/sample_data`, so every flow below runs the
real client code fully offline and only through the public API.
"""

import asyncio
import json
import urllib.parse
from unittest.mock import MagicMock

import httpx
import pytest
from tenacity import RetryError

from sxm import (
    ConfigurationError,
    QualitySize,
    RegionChoice,
    SXMClient,
    SXMClientAsync,
)
from sxm.client import FALLBACK_UA

TEST_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/92.0.4515.107 Safari/537.36"
)

# the CDN roots the sample configuration fixture hands out
PRIMARY_HLS_URL = "https://siriusxm-priprodlive.akamaized.net"
SECONDARY_HLS_URL = "https://siriusxm-secprodlive.akamaized.net"

# the raw request path for every REST call the clients make
LOGIN_PATH = "/rest/v2/experience/modules/modify/authentication"
RESUME_PATH = "/rest/v2/experience/modules/resume"
CHANNELS_PATH = "/rest/v4/experience/modules/get"
LEGACY_CHANNELS_PATH = "/rest/v2/experience/modules/get"
CONFIG_PATH = "/rest/v2/experience/modules/get/configuration"
NOW_PLAYING_PATH = "/rest/v2/experience/modules/tune/now-playing-live"

SESSION_EXPIRED_CODE = 201
MULTI_LOGIN_CODE = 204


def _status_message(code):
    return {"messages": [{"code": code, "message": "SXM status message"}]}


MASTER_PLAYLIST = b"#EXTM3U\nlqe_v3.m3u8\n"
VARIANT_PLAYLIST = b"#EXTM3U\n/media/128k/chunk_1.aac\n/media/128k/chunk_2.aac"
SEGMENT_BODY = b"segment-bytes"


class FakeSXM:
    """Fake `player.siriusxm.com` backed by the sample fixtures.

    Supports the minimum surface the clients exercise: logging in,
    resuming a session, the channel lineup, configuration, now-playing
    data, and the HLS playlists and segments.

    State knobs for failure scenarios:
      * `login_status` -- status value returned by the login endpoint
      * `login_body` -- replacement login endpoint payload
      * `resume_body` -- replacement resume endpoint payload
      * `resume_body_queue` -- resume payloads served in order; a `None`
        entry means the default successful response
      * `error_paths` -- paths that respond with a server error
      * `channels_body` -- replacement channel endpoint body
      * `now_playing_queue` -- payloads served in order by the
        now-playing endpoint (falls back to the live fixture)
      * `playlist_statuses` -- HTTP statuses served in order for HLS
        playlist requests (falls back to 200)
      * `master_playlist` -- replacement master playlist body
      * `raise_on_variant_playlist` -- raise a connection error when the
        variant playlist (not the master) is requested
      * `config_raw` -- replacement raw (non-JSON) configuration body
      * `segment_status` -- HTTP status for segment requests
    """

    def __init__(self, channels, live_channel, config):
        self.channels = channels
        self.live_channel = live_channel
        self.config = config

        self.login_status = 1
        self.login_body = None
        self.resume_body = None
        self.resume_body_queue = []
        self.error_paths = set()
        self.channels_body = None
        self.now_playing_queue = []
        self.playlist_statuses = []
        self.master_playlist = MASTER_PLAYLIST
        self.raise_on_variant_playlist = False
        self.config_raw = None
        self.segment_status = 200
        self.requests = []
        self.urls = []
        self.user_agents = []

    def count(self, path):
        return self.requests.count(path)

    @staticmethod
    def _login_cookies():
        return ["SXMAUTHNEW=auth-cookie; Path=/"]

    @staticmethod
    def _resume_cookies():
        return [
            "AWSALB=alb-cookie; Path=/",
            "JSESSIONID=jsession-id; Path=/",
            "SXMAKTOKEN=token=ak12345,other-data; Path=/",
            "SXMDATA="
            + urllib.parse.quote(json.dumps({"gupId": "g-123"}))
            + "; Path=/",
        ]

    def handler(self, request):
        self.requests.append(request.url.path)
        self.urls.append(str(request.url))
        self.user_agents.append(request.headers.get("user-agent"))
        path = request.url.path

        if path in self.error_paths:
            return httpx.Response(500)

        if path == LOGIN_PATH:
            if self.login_body is not None:
                return self._json(self.login_body)
            cookies = self._login_cookies() if self.login_status == 1 else []
            return self._json({"status": self.login_status}, cookies=cookies)

        if path == RESUME_PATH:
            body = self.resume_body
            if self.resume_body_queue:
                body = self.resume_body_queue.pop(0)
            if body is None:
                # the default response carries the cookies a real resume sets
                return self._json({"status": 1}, cookies=self._resume_cookies())
            return self._json(body)

        if path in (CHANNELS_PATH, LEGACY_CHANNELS_PATH):
            if self.channels_body is not None:
                return self._json(self.channels_body)
            return self._json(
                {
                    "moduleList": {
                        "modules": [
                            {
                                "moduleResponse": {
                                    "contentData": {
                                        "channelListing": {"channels": self.channels}
                                    }
                                }
                            }
                        ]
                    }
                }
            )

        if path == CONFIG_PATH:
            if self.config_raw is not None:
                return httpx.Response(200, content=self.config_raw)
            return self._json(self.config["ModuleListResponse"])

        if path == NOW_PLAYING_PATH:
            if self.now_playing_queue:
                return self._json(self.now_playing_queue.pop(0))
            return self._json(self.live_channel)

        if path.endswith(".m3u8"):
            if self.raise_on_variant_playlist and "variant" not in path:
                # the variant playlist is the request `get_playlist` makes
                # inside its own try block, so this stays recoverable
                raise httpx.ConnectError(
                    "variant playlist unreachable", request=request
                )

            status = self.playlist_statuses.pop(0) if self.playlist_statuses else 200
            if status != 200:
                return httpx.Response(status)

            # the master playlist advertises variants; the variant playlist
            # lists the AAC segments
            if "variant" in path:
                return httpx.Response(200, content=self.master_playlist)
            return httpx.Response(200, content=VARIANT_PLAYLIST)

        if path.endswith(".aac"):
            if self.segment_status != 200:
                return httpx.Response(self.segment_status)
            return httpx.Response(200, content=SEGMENT_BODY)

        return httpx.Response(404)

    @staticmethod
    def _json(module_response, cookies=()):
        headers = [("Content-Type", "application/json")]
        headers.extend(("Set-Cookie", cookie) for cookie in cookies)
        # the clients unwrap response.json()["ModuleListResponse"]
        body = json.dumps({"ModuleListResponse": module_response}).encode()
        return httpx.Response(200, content=body, headers=headers)


def run(coro):
    return asyncio.run(coro)


def attach_fake(client, fake):
    # replace the real session with one served by the fake server, keeping
    # the user-agent header `reset_session` would have set
    client._session = httpx.AsyncClient(
        transport=httpx.MockTransport(fake.handler),
        headers={"User-Agent": client._ua["string"]},
    )
    return client


def make_async_client(fake, update_handler=None):
    return attach_fake(
        SXMClientAsync(
            "user",
            "password",
            user_agent=TEST_UA,
            update_handler=update_handler,
        ),
        fake,
    )


def make_sync_client(fake, update_handler=None):
    client = SXMClient(
        "user",
        "password",
        user_agent=TEST_UA,
        update_handler=update_handler,
    )
    attach_fake(client.async_client, fake)
    return client


@pytest.fixture
def fake_sxm(xm_channels_response, xm_live_channel_response, xm_config_response):
    return FakeSXM(xm_channels_response, xm_live_channel_response, xm_config_response)


def test_client_defaults(fake_sxm):
    async def scenario():
        client = make_async_client(fake_sxm)
        return (
            client.region,
            client.stream_quality,
            client.primary,
            client.update_interval,
            client.last_renew,
            client.is_logged_in,
            client.is_session_authenticated,
        )

    (
        region,
        quality,
        primary,
        update_interval,
        last_renew,
        logged_in,
        authenticated,
    ) = run(scenario())

    assert region == RegionChoice.US
    assert quality == QualitySize.LARGE_256k
    assert primary is True
    assert update_interval == 30
    assert last_renew is None
    assert logged_in is False
    assert authenticated is False


def test_login_and_authentication(fake_sxm):
    async def scenario():
        client = make_async_client(fake_sxm)
        logged_in = await client.login()
        authenticated = await client.authenticate()

        return client, logged_in, authenticated

    client, logged_in, authenticated = run(scenario())

    assert logged_in is True
    assert client.is_logged_in is True
    assert authenticated is True
    assert client.is_session_authenticated is True

    # session credentials come from the SXM cookies
    assert client.sxmak_token == "ak12345"
    assert client.gup_id == "g-123"

    # the configured user agent is what SXM sees
    assert fake_sxm.user_agents[0] == TEST_UA


def test_login_rejected(fake_sxm):
    fake_sxm.login_status = 0

    async def scenario():
        client = make_async_client(fake_sxm)
        return await client.login(), client.is_logged_in

    assert run(scenario()) == (False, False)


def test_login_server_error(fake_sxm):
    fake_sxm.error_paths.add(LOGIN_PATH)

    async def scenario():
        client = make_async_client(fake_sxm)
        return await client.login()

    assert run(scenario()) is False


def test_fallback_user_agent(monkeypatch):
    # the browser user-agent generator needs network access; when it is
    # unavailable the client still works with the hard-coded fallback
    monkeypatch.setattr(
        "sxm.client.UserAgent", MagicMock(side_effect=RuntimeError("offline"))
    )

    # reuse the fake server without the explicit user agent
    fake = FakeSXM([], None, None)

    async def scenario():
        client = attach_fake(SXMClientAsync("user", "password"), fake)
        return await client.login(), client

    logged_in, _client = run(scenario())

    assert logged_in is True
    assert fake.user_agents[0] == FALLBACK_UA


def test_browse_channels(fake_sxm):
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        channels = await client.channels
        by_id = await client.get_channel("octane")
        by_name = await client.get_channel("Octane")
        favorites = await client.favorite_channels
        miss = await client.get_channel("does-not-exist")
        await client.close_session()

        return channels, by_id, by_name, favorites, miss

    channels, by_id, by_name, favorites, miss = run(scenario())

    assert len(channels) == 363
    numbers = [channel.channel_number for channel in channels]
    assert numbers == sorted(numbers)
    assert by_id is not None
    assert by_id.id == "octane"
    assert by_id.pretty_name == "#37 Octane"
    assert by_name is not None
    assert by_name.id == "octane"
    # no channel in the sample data is a favorite
    assert favorites == []
    assert miss is None


def test_channels_are_cached(fake_sxm):
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        first = await client.channels
        second = await client.channels
        return len(first), len(second)

    assert run(scenario()) == (363, 363)
    # the second access is served from the client's cache
    assert fake_sxm.count(CHANNELS_PATH) == 1


def test_channels_survive_bad_responses(xm_live_channel_response, xm_config_response):
    async def scenario(channels_body):
        fake = FakeSXM([], xm_live_channel_response, xm_config_response)
        fake.channels_body = channels_body

        client = attach_fake(
            SXMClientAsync("user", "password", user_agent=TEST_UA), fake
        )
        await client.authenticate()

        raw = await client.get_channels()
        parsed = await client.channels
        await client.close_session()
        return raw, parsed

    # a response missing the expected nesting keys yields no channels
    raw, parsed = run(scenario({"moduleList": {"modules": [{}]}}))
    assert raw == []
    assert parsed == []

    # so does a server outage
    fake = FakeSXM([], xm_live_channel_response, xm_config_response)
    fake.error_paths.add(CHANNELS_PATH)

    async def outage_scenario():
        client = attach_fake(
            SXMClientAsync("user", "password", user_agent=TEST_UA), fake
        )
        await client.authenticate()
        raw = await client.get_channels()
        await client.close_session()
        return raw

    assert run(outage_scenario()) == []


def test_configuration_and_hls_roots(fake_sxm):
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        config = await client.configuration
        primary = await client.get_primary_hls_root()
        secondary = await client.get_secondary_hls_root()
        hls_root = await client.get_hls_root()

        client.set_primary(False)
        hls_root_secondary = await client.get_hls_root()

        # repeated access is served from the same cached fetch
        await client.configuration

        return config, primary, secondary, hls_root, hls_root_secondary, client

    config, primary, secondary, hls_root, hls_root_secondary, client = run(scenario())

    assert "relativeUrls" in config
    assert primary == "https://siriusxm-priprodlive.akamaized.net"
    assert secondary == "https://siriusxm-secprodlive.akamaized.net"
    assert hls_root == primary
    assert hls_root_secondary == secondary
    assert client.primary is False
    assert fake_sxm.count(CONFIG_PATH) == 1


def test_configuration_error(fake_sxm):
    fake_sxm.error_paths.add(CONFIG_PATH)

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        raw = await client.get_configuration()

        errored = False
        try:
            await client.configuration
        except ConfigurationError:
            errored = True

        return raw, errored

    raw, errored = run(scenario())

    assert raw is None
    assert errored is True


def test_now_playing(fake_sxm):
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        octane = await client.get_channel("octane")
        data = await client.get_now_playing(octane)
        await client.close_session()

        return data

    data = run(scenario())

    assert data is not None
    assert data["messages"][0]["code"] == 100
    assert (
        data["moduleList"]["modules"][0]["moduleResponse"]["liveChannelData"][
            "channelId"
        ]
        == "octane"
    )


def test_playlist_stream(fake_sxm):
    update_handler = MagicMock()

    async def scenario():
        client = make_async_client(fake_sxm, update_handler=update_handler)
        await client.authenticate()

        playlist = await client.get_playlist("octane")
        # served from the playlist cache while fresh
        cached = await client.get_playlist("octane")
        await client.close_session()

        return playlist, cached

    playlist, cached = run(scenario())

    assert playlist is not None
    assert "#EXTM3U" in playlist
    assert "chunk_1.aac" in playlist
    assert "chunk_2.aac" in playlist
    assert cached == playlist

    # the live channel data flows to the registered update handler
    update_handler.assert_called_once()
    assert (
        update_handler.call_args.args[0]["moduleResponse"]["liveChannelData"][
            "channelId"
        ]
        == "octane"
    )

    # the now-playing data is only fetched once despite two playlist calls
    assert fake_sxm.count(NOW_PLAYING_PATH) == 1


def test_playlist_unknown_channel(fake_sxm):
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        return await client.get_playlist("bogus")

    assert run(scenario()) is None


def test_playlist_now_playing_server_error(fake_sxm):
    fake_sxm.error_paths.add(NOW_PLAYING_PATH)

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        return await client.get_playlist("octane")

    assert run(scenario()) is None


def test_playlist_session_expired_message(fake_sxm):
    # the first now-playing response reports an expired session; the
    # re-authenticated retry succeeds
    fake_sxm.now_playing_queue.append(
        {"messages": [{"message": "Expired", "code": 201}]}
    )

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        playlist = await client.get_playlist("octane")
        await client.close_session()
        return playlist

    playlist = run(scenario())

    assert playlist is not None
    assert "chunk_1.aac" in playlist
    # the expired-session message triggers a re-fetch
    assert fake_sxm.count(NOW_PLAYING_PATH) == 2


def test_playlist_unknown_message_code(fake_sxm):
    fake_sxm.now_playing_queue.append({"messages": [{"message": "?", "code": 300}]})

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        return await client.get_playlist("octane")

    assert run(scenario()) is None


def test_get_segment(fake_sxm):
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        return await client.get_segment("AAC_Data/octane/0001.aac")

    assert run(scenario()) == SEGMENT_BODY


def test_reset_session_clears_credentials(fake_sxm):
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        was_authenticated = client.is_session_authenticated

        client.reset_session()
        return was_authenticated, client

    was_authenticated, client = run(scenario())

    assert was_authenticated is True
    assert client.is_logged_in is False
    assert client.is_session_authenticated is False


def test_sync_client_end_to_end(fake_sxm):
    update_handler = MagicMock()
    client = make_sync_client(fake_sxm)
    client.async_client.update_handler = update_handler

    assert client.login() is True
    assert client.authenticate() is True
    assert client.is_logged_in is True
    assert client.is_session_authenticated is True
    assert client.sxmak_token == "ak12345"
    assert client.gup_id == "g-123"

    channels = client.channels
    assert len(channels) == 363
    assert client.get_channel("octane").pretty_name == "#37 Octane"
    assert client.favorite_channels == []
    assert client.get_channel("bogus") is None

    assert (
        client.configuration["relativeUrls"]["settings"][0]["relativeUrls"][0]["name"]
        == "Image"
    )
    assert client.get_hls_root() == "https://siriusxm-priprodlive.akamaized.net"

    playlist = client.get_playlist("octane")
    assert "chunk_1.aac" in playlist
    assert client.get_segment("AAC_Data/octane/0001.aac") == SEGMENT_BODY

    octane = client.get_channel("octane")
    assert client.get_now_playing(octane)["messages"][0]["code"] == 100

    # the raw accessor forms stay available alongside the parsed views
    assert len(client.get_channels()) == 363
    assert "moduleList" in client.get_configuration()

    update_handler.assert_called_once()

    client.close_session()
    client.reset_session()


def test_close_releases_the_session(fake_sxm):
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        await client.close()
        closed = client._session is None
        await client.close()  # closing an already-closed client is safe

        return closed

    assert run(scenario()) is True


def test_sync_client_close(fake_sxm):
    client = make_sync_client(fake_sxm)
    assert client.authenticate() is True

    client.close()
    client.close()  # closing an already-closed client is safe

    assert client.async_client._session is None


def test_del_inside_running_loop_cleans_up(fake_sxm):
    # garbage collection inside async code cannot block on a running loop;
    # teardown must run on that loop instead of blowing up
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        client.__del__()
        await asyncio.sleep(0)  # let the scheduled teardown task run

        return client._session is None

    assert run(scenario()) is True


def test_del_after_loop_closed(fake_sxm):
    # the normal short-script case: the client outlives its event loop
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    client = make_async_client(fake_sxm)
    loop.run_until_complete(client.authenticate())
    loop.close()

    client.__del__()  # must not raise despite the dead loop

    assert client._session is None
    asyncio.set_event_loop(asyncio.new_event_loop())


def test_del_abandons_session_when_teardown_fails(fake_sxm):
    # if every teardown path fails, __del__ drops the session quietly
    # instead of raising
    async def boom():
        raise RuntimeError("teardown exploded")

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    client = make_async_client(fake_sxm)
    loop.run_until_complete(client.authenticate())
    loop.close()
    client.close_session = boom

    client.__del__()

    assert client._session is None
    asyncio.set_event_loop(asyncio.new_event_loop())


def test_playlist_retries_transient_errors(fake_sxm):
    # one transient upstream blip should not surface to the caller
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        real = client._get_playlist_url
        missed = {"yet": True}

        async def flaky_url(channel_id, use_cache=True, max_attempts=5):
            if missed["yet"]:
                missed["yet"] = False
                raise httpx.ConnectError("transient blip")
            return await real(channel_id, use_cache, max_attempts)

        client._get_playlist_url = flaky_url
        playlist = await client.get_playlist("octane")
        await client.close()
        return playlist

    playlist = run(scenario())
    assert "chunk_1.aac" in playlist


def test_playlist_gives_up_quickly_on_dead_upstream(fake_sxm, monkeypatch):
    # a dead upstream must exhaust quickly (~4s), not hang for ~25s
    sleeps = []
    attempts = []

    async def record_sleep(delay):
        sleeps.append(float(delay))

    # tenacity attaches the retry controller as a dynamic `.retry` attribute
    retrying = SXMClientAsync.get_playlist.retry  # type: ignore[ty:missing-attribute]
    monkeypatch.setattr(retrying, "sleep", record_sleep)

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        async def dead_upstream(_channel_id, _use_cache=True):
            attempts.append(1)
            raise httpx.ConnectError("upstream gone")

        client._get_playlist_url = dead_upstream
        try:
            await client.get_playlist("octane")
            raised = False
        except RetryError:
            raised = True
        await client.close()
        return raised

    assert run(scenario()) is True
    # five attempts with exponential backoff (0.25s doubling to a 2s cap)
    assert len(attempts) == 5
    assert sleeps == [0.25, 0.5, 1.0, 2.0]
    assert sum(sleeps) < 5


def test_sync_client_configuration_error(fake_sxm):
    client = make_sync_client(fake_sxm)

    assert client.authenticate() is True
    fake_sxm.error_paths.add(CONFIG_PATH)

    errored = False
    try:
        _ = client.configuration
    except ConfigurationError:
        errored = True

    assert errored is True


def test_pre_login_credentials_are_hidden(fake_sxm):
    # before any login the SXM session cookies do not exist yet, so the
    # credential-derived properties report nothing usable
    async def scenario():
        client = make_async_client(fake_sxm)
        return client.sxmak_token, client.gup_id

    assert run(scenario()) == (None, None)


def test_malformed_login_response(fake_sxm):
    # SXM occasionally changes its response shape; a login that cannot be
    # understood must report failure instead of crashing
    fake_sxm.login_body = {"unexpected": "payload"}

    async def scenario():
        client = make_async_client(fake_sxm)
        return await client.login()

    assert run(scenario()) is False


def test_malformed_resume_response(fake_sxm):
    # a resume response the client cannot parse must report failure
    fake_sxm.resume_body = {"unexpected": "payload"}

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.login()
        return await client.authenticate()

    assert run(scenario()) is False


def test_empty_resume_response(fake_sxm):
    fake_sxm.resume_body = {}

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.login()
        return await client.authenticate()

    assert run(scenario()) is False


def test_requests_report_no_session(fake_sxm):
    # when authentication quietly fails, requests depending on it return
    # nothing instead of raising
    fake_sxm.resume_body = {}

    async def scenario():
        client = make_async_client(fake_sxm)
        return await client.get_configuration()

    assert run(scenario()) is None


def test_non_json_api_response(fake_sxm):
    # an HTML/gateway-error body served with a 200 must degrade to a
    # missing response rather than a JSON decode crash
    fake_sxm.config_raw = b"<html>502 Bad Gateway</html>"

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        return await client.get_configuration()

    assert run(scenario()) is None


def test_playlist_renews_on_forbidden_variant(fake_sxm):
    # SXM expires tokens mid-session; a forbidden variant playlist must
    # transparently retry instead of surfacing an error
    fake_sxm.playlist_statuses = [200, 403]

    async def scenario():
        client = make_async_client(fake_sxm)
        playlist = await client.get_playlist("octane")
        return playlist, fake_sxm.count(NOW_PLAYING_PATH)

    playlist, now_playing_count = run(scenario())

    assert "chunk_1.aac" in playlist
    assert now_playing_count == 2


def test_playlist_variant_server_error(fake_sxm):
    fake_sxm.playlist_statuses = [200, 500]

    async def scenario():
        client = make_async_client(fake_sxm)
        return await client.get_playlist("octane")

    assert run(scenario()) is None


def test_playlist_transport_error(fake_sxm):
    # an unreachable streaming CDN must degrade to a missing playlist,
    # not an exception
    fake_sxm.raise_on_variant_playlist = True

    async def scenario():
        client = make_async_client(fake_sxm)
        return await client.get_playlist("octane")

    assert run(scenario()) is None


def test_playlist_master_unavailable(fake_sxm):
    fake_sxm.playlist_statuses = [500]

    async def scenario():
        client = make_async_client(fake_sxm)
        return await client.get_playlist("octane")

    assert run(scenario()) is None


def test_playlist_master_without_variants(fake_sxm):
    # a master playlist that advertises no variant leaves no playlist to
    # fetch
    fake_sxm.master_playlist = b"#EXTM3U\n"

    async def scenario():
        client = make_async_client(fake_sxm)
        return await client.get_playlist("octane")

    assert run(scenario()) is None


def test_segment_unavailable(fake_sxm):
    # a CDN hiccup on a segment returns nothing rather than raising, so
    # callers can skip the bad segment
    fake_sxm.segment_status = 500

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        return await client.get_segment("AAC_Data/octane/0001.aac")

    assert run(scenario()) is None


def test_playlist_recovers_from_expired_session(fake_sxm):
    # a session-expired message triggers a re-authentication and the
    # next playlist attempt succeeds
    fake_sxm.now_playing_queue = [_status_message(SESSION_EXPIRED_CODE)]

    async def scenario():
        client = make_async_client(fake_sxm)
        return await client.get_playlist("octane")

    assert "chunk_1.aac" in run(scenario())


def test_playlist_gives_up_after_repeat_expiry(fake_sxm):
    # if the session keeps expiring, the client stops retrying instead
    # of looping forever
    fake_sxm.now_playing_queue = [
        _status_message(SESSION_EXPIRED_CODE) for _ in range(6)
    ]

    async def scenario():
        client = make_async_client(fake_sxm)
        return await client.get_playlist("octane")

    assert run(scenario()) is None


def test_playlist_reports_failed_reauthentication(fake_sxm):
    # session expired and the re-login fails: no playlist, no crash
    fake_sxm.now_playing_queue = [_status_message(SESSION_EXPIRED_CODE)]
    fake_sxm.resume_body_queue = [None, {}]

    async def scenario():
        client = make_async_client(fake_sxm)
        return await client.get_playlist("octane")

    assert run(scenario()) is None


def test_playlist_reports_malformed_now_playing(fake_sxm):
    # a now-playing payload without the expected status message leaves no
    # playlist to build
    fake_sxm.now_playing_queue = [{"unexpected": "payload"}]

    async def scenario():
        client = make_async_client(fake_sxm)
        return await client.get_playlist("octane")

    assert run(scenario()) is None


def test_playlist_reports_failed_multi_login_reset(fake_sxm, monkeypatch):
    # SXM forces a session reset for a multi-login but the re-login fails:
    # no playlist, no crash
    fake_sxm.now_playing_queue = [_status_message(MULTI_LOGIN_CODE)]
    fake_sxm.resume_body_queue = [None, {}]

    # a real reset builds a live session; rebuild it against the fake
    # server instead so the offline scenario replays end to end
    real_reset = SXMClientAsync.reset_session

    def reset_with_fake(self):
        real_reset(self)
        attach_fake(self, fake_sxm)

    monkeypatch.setattr(SXMClientAsync, "reset_session", reset_with_fake)

    async def scenario():
        client = make_async_client(fake_sxm)
        return await client.get_playlist("octane")

    assert run(scenario()) is None


def test_playlist_survives_multi_login_reset(fake_sxm, monkeypatch):
    # SXM forces a session reset when the account logs in elsewhere; the
    # client must rebuild the session and keep streaming
    fake_sxm.now_playing_queue = [_status_message(MULTI_LOGIN_CODE)]

    # a real reset builds a live session; rebuild it against the fake
    # server instead so the offline scenario replays end to end
    real_reset = SXMClientAsync.reset_session

    def reset_with_fake(self):
        real_reset(self)
        attach_fake(self, fake_sxm)

    monkeypatch.setattr(SXMClientAsync, "reset_session", reset_with_fake)

    async def scenario():
        client = make_async_client(fake_sxm)
        return await client.get_playlist("octane")

    assert "chunk_1.aac" in run(scenario())


def test_playlist_cache_expires_after_update_interval(fake_sxm):
    async def scenario():
        client = make_async_client(fake_sxm)
        first = await client.get_playlist("octane")

        # rewind the renewal clock past the server-advertised interval so
        # the cached playlist is considered stale
        client.last_renew -= client.update_interval + 1
        second = await client.get_playlist("octane")
        return first, second

    first, second = run(scenario())

    assert first == second
    assert fake_sxm.count(NOW_PLAYING_PATH) == 2


def test_set_primary_switches_hls_root(fake_sxm):
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.get_playlist("octane")

        client.set_primary(False)
        playlist = await client.get_playlist("octane")
        return client, playlist

    client, playlist = run(scenario())

    assert client.primary is False
    assert "chunk_1.aac" in playlist
    assert any(SECONDARY_HLS_URL in url for url in fake_sxm.urls)


def test_legacy_channel_listing(fake_sxm, monkeypatch):
    # the v4 channel endpoint can be turned off for older SXM behavior
    monkeypatch.setattr("sxm.client.ENABLE_NEW_CHANNELS", False)

    async def scenario():
        client = make_async_client(fake_sxm)
        return await client.get_channels()

    assert len(run(scenario())) == 363


def test_sync_client_mirrors_async_state():
    update_handler = MagicMock()
    client = SXMClient(
        "user",
        "password",
        region=RegionChoice.CA,
        quality=QualitySize.SMALL_64k,
        update_handler=update_handler,
    )

    # everything configured at construction is visible on the client
    assert client.username == "user"
    assert client.password == "password"
    assert client.region == RegionChoice.CA
    assert client.stream_quality == QualitySize.SMALL_64k
    assert client.update_handler is update_handler
    assert client.update_interval == 30
    assert client.last_renew is None
    assert client.primary is True

    client.set_primary(False)
    assert client.primary is False
    client.set_primary(True)
    assert client.primary is True


def test_sync_client_hls_roots(fake_sxm):
    client = make_sync_client(fake_sxm)

    # the roots come from the SXM configuration
    assert client.urls["Live_Primary_HLS"] == PRIMARY_HLS_URL
    assert client.get_primary_hls_root() == PRIMARY_HLS_URL
    assert client.get_secondary_hls_root() == SECONDARY_HLS_URL
    assert client.get_hls_root() == PRIMARY_HLS_URL
