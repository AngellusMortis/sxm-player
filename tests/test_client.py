"""End-to-end tests for the public SXM clients against a fake SXM server.

The fake server serves the same response shapes as the SXM REST API and
the newer edge-gateway API (unified channel catalog, XTRA playback) from
the sample fixtures in `tests/sample_data`, so every flow below runs the
real client code fully offline and only through the public API.
"""

import asyncio
import base64
import contextlib
import email.utils
import json
import threading
import time as _time
import urllib.parse
from asyncio.exceptions import CancelledError
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from tenacity import RetryError

from sxm import (
    ChannelSort,
    ChannelType,
    ConfigurationError,
    MusicChannelType,
    QualitySize,
    RegionChoice,
    SXMClient,
    SXMClientAsync,
)
from sxm.client import (
    BROWSE_ALL_CHANNELS_CONTAINER_ID,
    BROWSE_ALL_CHANNELS_PAGE_ID,
    BROWSE_ALL_CHANNELS_SET_ID,
    FALLBACK_UA,
)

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
CONFIG_PATH = "/rest/v2/experience/modules/get/configuration"
NOW_PLAYING_PATH = "/rest/v2/experience/modules/tune/now-playing-live"

# the edge-gateway calls the clients make (unified catalog + XTRA playback)
BROWSE_PATH = (
    f"/browse/v1/pages/curated-grouping/{BROWSE_ALL_CHANNELS_PAGE_ID}"
    f"/containers/{BROWSE_ALL_CHANNELS_CONTAINER_ID}"
)
EDGE_DEVICE_PATH = "/device/v2/devices"
EDGE_ANON_SESSION_PATH = "/session/v1/sessions/anonymous"
EDGE_IDENTITY_PATH = "/identity/v1/identities/authenticate/password"
EDGE_AUTH_SESSION_PATH = "/session/v1/sessions/authenticated"
EDGE_TUNE_PATH = "/playback/play/v1/tuneSource"
EDGE_PEEK_PATH = "/playback/play/v1/peek"
EDGE_METRONOME_PATH = "/time/v1/metronome"
EDGE_KEY_PREFIX = "/playback/key/v1/"
XTRA_KEY_ID = "deadbeef-0000-0000-0000-000000000000"
EDGE_KEY_PATH = EDGE_KEY_PREFIX + XTRA_KEY_ID
CLIPS_HOST = "https://clips.test"
EDGE_TOKEN_EXPIRY = "2099-01-01T00:00:00Z"

SESSION_EXPIRED_CODE = 201
MULTI_LOGIN_CODE = 204


def _status_message(code):
    return {"messages": [{"code": code, "message": "SXM status message"}]}


MASTER_PLAYLIST = b"#EXTM3U\nlqe_v3.m3u8\n"
VARIANT_PLAYLIST = b"#EXTM3U\n/media/128k/chunk_1.aac\n/media/128k/chunk_2.aac"
SEGMENT_BODY = b"segment-bytes"


class FakeSXM:
    """Fake `player.siriusxm.com` + edge-gateway API backed by sample fixtures.

    Supports the minimum surface the clients exercise: logging in,
    resuming a session, the unified edge-gateway channel catalog,
    configuration, now-playing data, the HLS playlists and segments,
    and the XTRA tune/peek/key playback endpoints.

    State knobs for failure scenarios:
      * `login_status` -- status value returned by the login endpoint
      * `login_body` -- replacement login endpoint payload
      * `resume_body` -- replacement resume endpoint payload
      * `resume_body_queue` -- resume payloads served in order; a `None`
        entry means the default successful response
      * `error_paths` -- paths that respond with a server error
      * `error_hosts` -- hosts that respond with a given HTTP status for
        every request, simulating a dead CDN edge
      * `browse_body` -- replacement catalog page body
      * `browse_statuses` -- HTTP statuses served in order for catalog
        page requests (falls back to 200)
      * `xtra_channels` -- extra shuffle channels served by the catalog
      * `filters_seen` / `sorts_seen` -- filter and sort ids the client
        sent with each catalog page request
      * `now_playing_queue` -- payloads served in order by the
        now-playing endpoint (falls back to the live fixture)
      * `playlist_statuses` -- HTTP statuses served in order for HLS
        playlist requests (falls back to 200)
      * `master_playlist` -- replacement master playlist body
      * `segment_playlist` -- replacement variant playlist body that
        lists the AAC segments
      * `raise_on_variant_playlist` -- raise a connection error when the
        variant playlist (not the master) is requested
      * `config_raw` -- replacement raw (non-JSON) configuration body
      * `segment_status` -- HTTP status for segment requests
    """

    def __init__(self, channels, live_channel, config, xtra_channels=()):
        self.channels = channels
        self.xtra_channels = list(xtra_channels)
        self.live_channel = live_channel
        self.config = config

        self.login_status = 1
        self.login_body = None
        self.resume_body = None
        self.resume_body_queue = []
        self.error_paths = set()
        self.error_hosts = {}
        self.browse_body = None
        self.browse_statuses = []
        self.filters_seen = []
        self.sorts_seen = []
        self.clip_counter = 0
        self.now_playing_queue = []
        self.playlist_statuses = []
        self.master_playlist = MASTER_PLAYLIST
        self.segment_playlist = VARIANT_PLAYLIST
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

        if request.url.host in self.error_hosts:
            return httpx.Response(self.error_hosts[request.url.host])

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

        # ----- edge-gateway API -----

        if path == EDGE_DEVICE_PATH:
            return self._raw_json({"grant": "device-grant"})

        if path == EDGE_ANON_SESSION_PATH:
            return self._raw_json(
                {"accessToken": "anon-token", "accessTokenExpiresAt": EDGE_TOKEN_EXPIRY}
            )

        if path == EDGE_IDENTITY_PATH:
            return self._raw_json({"grant": "identity-grant"})

        if path == EDGE_AUTH_SESSION_PATH:
            return self._raw_json(
                {"accessToken": "auth-token", "accessTokenExpiresAt": EDGE_TOKEN_EXPIRY}
            )

        if path == EDGE_METRONOME_PATH:
            # the body's epoch-ms timestamp and the Date header are built
            # from the same instant, so the measured drift is sub-second
            now = _time.time()
            return httpx.Response(
                200,
                content=json.dumps({"time": int(now * 1000)}).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Date": email.utils.formatdate(now, usegmt=True),
                },
            )

        if path == BROWSE_PATH:
            if self.browse_statuses:
                status = self.browse_statuses.pop(0)
                if status != 200:
                    return self._raw_json({}, status=status)
            if self.browse_body is not None:
                return self._raw_json(self.browse_body)
            return self._browse_page_response(request)

        if path == EDGE_TUNE_PATH:
            # tuning seeds the queue with a few clips at once
            return self._raw_json(self._xtra_response(3))

        if path == EDGE_PEEK_PATH:
            # each peek hands back the next clip in the queue
            return self._raw_json(self._xtra_response(1))

        if path.startswith("/clips/"):
            # clip manifests and segments; must run before the generic
            # `.m3u8` / `.aac` branches below
            return self._clip_response(request)

        if path.startswith(EDGE_KEY_PREFIX):
            return self._raw_json(
                {
                    "keyId": path[len(EDGE_KEY_PREFIX) :],
                    "key": base64.b64encode(bytes(range(16))).decode(),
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
            return httpx.Response(200, content=self.segment_playlist)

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

    @staticmethod
    def _raw_json(payload, status=200):
        # edge-gateway endpoints reply with bare JSON bodies
        body = json.dumps(payload).encode()
        return httpx.Response(
            status, content=body, headers={"Content-Type": "application/json"}
        )

    @staticmethod
    def _to_browse_item(channel):
        """Maps a legacy channel dict into a browse catalog item"""

        categories = channel.get("categories", {}).get("categories", [])
        genre = categories[0]["name"] if categories else ""
        number = int(channel.get("siriusChannelNumber") or 0)
        return {
            "entity": {
                "id": channel["channelGuid"],
                "type": "channel-xtra" if channel.get("isXtra") else "channel-linear",
                "texts": {
                    "title": {"default": channel["name"]},
                    "slug": {"default": channel["channelId"]},
                    "description": {"default": channel.get("shortDescription", "")},
                },
                "images": {},
            },
            "decorations": {
                "channelNumber": number,
                "mature": channel.get("isMature", False),
                "unentitled": not channel.get("isAvailable", True),
                "genre": genre,
            },
        }

    @staticmethod
    def _decode_browse_query(q):
        # inverse of the client's `_encode_browse_query`: strip the "1."
        # version prefix, restore base64 padding, and decode the ViewInput
        raw = q.removeprefix("1.")
        padded = raw + "=" * (-len(raw) % 4)
        return json.loads(base64.urlsafe_b64decode(padded))

    def _browse_page_response(self, request):
        """Serves one page of the unified channel catalog"""

        view = self._decode_browse_query(request.url.params["q"])

        self.filters_seen.append(view.get("filter", {}).get("one", {}).get("filterId"))
        set_input = view.get("sets", {}).get(BROWSE_ALL_CHANNELS_SET_ID, {})
        self.sorts_seen.append(set_input.get("sort", {}).get("sortId"))
        pagination = set_input.get("pagination", {}).get("offset", {})
        offset = pagination.get("setItemsOffset", 0)
        limit = pagination.get("setItemsLimit", 100)

        items = [
            self._to_browse_item(channel)
            for channel in self.channels + self.xtra_channels
        ]
        return self._raw_json(
            {
                "container": {
                    "sets": [
                        {
                            "id": BROWSE_ALL_CHANNELS_SET_ID,
                            "items": items[offset : offset + limit],
                            "pagination": {
                                "offset": {
                                    "offset": offset,
                                    "limit": limit,
                                    "size": len(items),
                                }
                            },
                        }
                    ]
                }
            }
        )

    def _xtra_response(self, count):
        """Builds a tune/peek response queueing `count` new clips"""

        streams = []
        for _ in range(count):
            sid = f"clip-{self.clip_counter:04d}"
            self.clip_counter += 1
            streams.append(
                {
                    "id": sid,
                    "urls": [
                        {
                            "name": "primary",
                            "url": f"{CLIPS_HOST}/clips/{sid}/master.m3u8",
                            "isPrimary": True,
                        }
                    ],
                    "metadata": {
                        "xtra": {
                            "channelName": "Nitro",
                            "channelNumber": 1000,
                            "sourceContextId": "sample-context-id",
                            "startOffset": 0,
                            "items": [],
                        }
                    },
                }
            )
        return {
            "sequenceToken": f"sample-sequence-token-{self.clip_counter:04d}",
            "streams": streams,
        }

    def _clip_response(self, request):
        """Serves XTRA clip manifests and segments"""

        path = request.url.path
        parts = path.strip("/").split("/")
        sid = parts[1]

        if parts[-1] == "master.m3u8":
            lines = ["#EXTM3U"]
            for bandwidth, quality in (
                (256000, "256k"),
                (96000, "96k"),
                (64000, "64k"),
                (32000, "32k"),
            ):
                lines.append(f"#EXT-X-STREAM-INF:BANDWIDTH={bandwidth}")
                lines.append(f"{sid}_{quality}_v3/{sid}_{quality}_full_v3.m3u8")
            return httpx.Response(200, content="\n".join(lines).encode())

        if parts[-1].endswith(".m3u8"):
            # one clip = four 10s segments sharing one key; the playlist
            # omits the IV attribute, so the segment index is the IV
            lines = [
                "#EXTM3U",
                "#EXT-X-VERSION:1",
                "#EXT-X-TARGETDURATION:10",
                "#EXT-X-MEDIA-SEQUENCE:0",
                "#EXT-X-PLAYLIST-TYPE:VOD",
                f'#EXT-X-KEY:METHOD=AES-128,URI="https://api.edge-gateway.siriusxm.com{EDGE_KEY_PATH}"',
            ]
            for i in range(4):
                lines.append("#EXTINF:10.0,")
                lines.append(f"{sid}_256k_4_081400000000_000000{i:02d}_v3.aac")
            lines.append("#EXT-X-ENDLIST")
            return httpx.Response(200, content="\n".join(lines).encode())

        return httpx.Response(200, content=b"clip-segment-" + parts[-1].encode())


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


def test_sync_client_context_manager_closes_session(fake_sxm):
    # exiting a `with` block closes the underlying HTTP session
    with make_sync_client(fake_sxm) as client:
        assert client.authenticate() is True
        assert client.is_session_authenticated is True

    assert client.is_logged_in is False
    assert client.is_session_authenticated is False


def test_async_client_context_manager_closes_session(fake_sxm):
    # exiting an `async with` block closes the underlying HTTP session
    async def scenario():
        async with make_async_client(fake_sxm) as client:
            assert await client.authenticate() is True
            assert client.is_session_authenticated is True
        return client

    client = run(scenario())

    assert client.is_logged_in is False
    assert client.is_session_authenticated is False


def test_cookie_properties_degrade_after_close(fake_sxm):
    # a closed session reports logged-out and empty credentials instead
    # of raising on the missing session
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.login()
        await client.close_session()
        return client

    client = run(scenario())

    assert client.is_logged_in is False
    assert client.is_session_authenticated is False
    assert client.sxmak_token is None
    assert client.gup_id is None


def test_get_session_recreates_after_close(fake_sxm):
    # a request against a closed client lazily recreates the session
    # instead of failing on the closed one
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.close_session()
        session = client._get_session()
        return client, session

    client, session = run(scenario())

    assert session is not None
    assert session is client._session


def test_sync_client_works_from_worker_thread(fake_sxm):
    # a fresh worker thread has no ambient event loop; the sync client
    # must still construct, authenticate and fetch a playlist there
    results = {}

    def work():
        with make_sync_client(fake_sxm) as client:
            results["authenticated"] = client.authenticate()
            results["playlist"] = client.get_playlist("octane")
        results["closed"] = not client.is_session_authenticated

    thread = threading.Thread(target=work)
    thread.start()
    thread.join()

    assert results["authenticated"] is True
    assert "chunk_1.aac" in results["playlist"]
    assert results["closed"] is True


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
    # when the browser user-agent generator blows up for any reason the
    # client still works with the hard-coded fallback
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


def test_generated_user_agent(fake_sxm):
    # with user_agent=None the client takes a real Chrome UA string from
    # fake-useragent's bundled database (offline since 1.x) and sends it
    # to SXM instead of the fallback
    async def scenario():
        client = attach_fake(SXMClientAsync("user", "password"), fake_sxm)
        return await client.login(), client

    logged_in, client = run(scenario())

    assert logged_in is True
    assert fake_sxm.user_agents[0] != FALLBACK_UA
    assert client._ua["user_agent"]["family"].startswith("Chrome")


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
    numbers = [channel.channel_number for channel in channels.values()]
    assert numbers == sorted(numbers)
    # the lineup is keyed by channel guid, not channel id
    assert set(channels) == {channel.guid for channel in channels.values()}
    assert by_id is not None
    assert by_id.id == "octane"
    assert by_id.pretty_name == "#37 Octane"
    assert by_name is not None
    assert by_name.id == "octane"
    # no channel in the sample data is a favorite
    assert favorites == {}
    assert miss is None


def test_channels_are_cached(fake_sxm):
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        first = await client.channels
        second = await client.channels
        return len(first), len(second)

    assert run(scenario()) == (363, 363)
    # the second access is served from the client's cache; the first
    # walked the catalog page by page (100 channels per page)
    assert fake_sxm.count(BROWSE_PATH) == 4


def test_channels_survive_bad_responses(xm_live_channel_response, xm_config_response):
    async def scenario(browse_body):
        fake = FakeSXM([], xm_live_channel_response, xm_config_response)
        fake.browse_body = browse_body

        client = attach_fake(
            SXMClientAsync("user", "password", user_agent=TEST_UA), fake
        )
        await client.authenticate()

        raw = await client.get_channels()
        parsed = await client.channels
        await client.close_session()
        return raw, parsed

    # a response missing the expected nesting keys yields no channels
    raw, parsed = run(scenario({"unexpected": "payload"}))
    assert raw == []
    assert parsed == {}

    # so does a server outage
    fake = FakeSXM([], xm_live_channel_response, xm_config_response)
    fake.error_paths.add(BROWSE_PATH)

    async def outage_scenario():
        client = attach_fake(
            SXMClientAsync("user", "password", user_agent=TEST_UA), fake
        )
        await client.authenticate()
        raw = await client.get_channels()
        await client.close_session()
        return raw

    assert run(outage_scenario()) == []


def test_channels_recover_expired_session(fake_sxm):
    # an expired edge-gateway token triggers a re-authentication and the
    # next catalog request succeeds
    fake_sxm.browse_statuses = [401]

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        channels = await client.channels
        await client.close_session()
        return channels

    assert len(run(scenario())) == 363
    # the 401 burned one extra page request and one device re-registration
    assert fake_sxm.count(BROWSE_PATH) == 5
    assert fake_sxm.count(EDGE_DEVICE_PATH) == 2


def test_channels_give_up_after_repeat_expiry(fake_sxm):
    # if the edge-gateway auth chain keeps failing, the client stops
    # retrying instead of looping forever
    fake_sxm.error_paths.add(EDGE_DEVICE_PATH)

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        channels = await client.channels
        await client.close_session()
        return channels

    assert run(scenario()) == {}


def test_iter_channels_yields_full_lineup(fake_sxm):
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        ids = [c["channelId"] async for c in client.iter_channels()]
        await client.close_session()
        return ids

    ids = run(scenario())
    assert len(ids) == 363
    assert ids.count("octane") == 1
    # the lineup is walked lazily, 100 channels per page
    assert fake_sxm.count(BROWSE_PATH) == 4


def test_iter_channels_recovers_mid_iteration(fake_sxm):
    # the first page 500s; iteration retries and still yields the lineup lazily
    fake_sxm.browse_statuses = [500]

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        first = await client.iter_channels().asend(None)
        await client.close_session()
        return first

    # the raw lineup order is whatever SXM sends; only check a channel came
    # back after the mid-iteration recovery
    assert "channelId" in run(scenario())


def test_sync_iter_channels(fake_sxm):
    client = make_sync_client(fake_sxm)
    client.authenticate()

    ids = [c["channelId"] for c in client.iter_channels()]
    assert len(ids) == 363
    assert fake_sxm.count(BROWSE_PATH) == 4


def test_xtra_channels_appended_to_lineup(fake_sxm, xtra_channels_response):
    fake_sxm.xtra_channels = xtra_channels_response

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        linear = await client.get_channels()
        both = await client.get_channels(xtra_channels=True)
        xtra = await client.get_xtra_channels()
        unknown_filter = await client.get_channels(channel_type="bogus--filter")
        await client.close_session()
        return linear, both, xtra, unknown_filter

    linear, both, xtra, unknown_filter = run(scenario())

    assert len(linear) == 363
    assert not any(channel["isXtra"] for channel in linear)
    assert len(both) == 365
    assert [c["channelId"] for c in both[-2:]] == ["nitro", "octane-top-hits"]
    assert [c["channelId"] for c in xtra] == ["nitro", "octane-top-hits"]
    assert all(channel["isXtra"] for channel in xtra)
    # unknown filter ids silently return the unfiltered lineup, like SXM
    assert len(unknown_filter) == 363


def test_xtra_channel_resolution(fake_sxm, xtra_channels_response):
    fake_sxm.xtra_channels = xtra_channels_response

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        channels = await client.channels
        nitro = await client.get_channel("nitro")
        await client.close_session()
        return channels, nitro

    channels, nitro = run(scenario())

    assert len(channels) == 365
    assert nitro is not None
    assert nitro.id == "nitro"
    assert nitro.pretty_name == "#1000 Nitro"
    assert nitro.is_xtra
    assert nitro.ip_only


def test_channel_filters_are_forwarded(fake_sxm):
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        await client.get_channels(channel_type=ChannelType.MUSIC)
        await client.get_xtra_channels(channel_type=MusicChannelType.ROCK)
        await client.close_session()

    run(scenario())

    assert fake_sxm.filters_seen == ["music"] * 4 + ["music--rock"] * 4


def test_channel_sort_is_forwarded(fake_sxm):
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        await client.get_channels(sort=ChannelSort.ALPHABETICAL)
        await client.close_session()

    run(scenario())

    assert fake_sxm.sorts_seen == ["ALPHABETICAL_ASC"] * 4


def test_edge_identity_failure_falls_back_to_anonymous(fake_sxm):
    # the catalog still loads with the anonymous session when identity
    # auth (which upgrades the session for playback) fails
    fake_sxm.error_paths.add(EDGE_IDENTITY_PATH)

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        channels = await client.get_channels()
        await client.close_session()
        return channels

    assert len(run(scenario())) == 363


def test_xtra_playlist_shape(fake_sxm, xtra_channels_response):
    fake_sxm.xtra_channels = xtra_channels_response

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        playlist = await client.get_playlist("nitro")
        await client.close_session()
        return playlist

    playlist = run(scenario())

    assert playlist is not None
    lines = playlist.split("\n")
    assert lines[3] == "#EXT-X-MEDIA-SEQUENCE:0"
    # a stitched live-style window never announces an end
    assert "#EXT-X-ENDLIST" not in playlist
    # the 3-segment window behind the play position carries one explicit
    # key line per segment, with the original clip index as the IV
    key_lines = [line for line in lines if line.startswith("#EXT-X-KEY")]
    assert key_lines == [
        f'#EXT-X-KEY:METHOD=AES-128,URI="/key/{XTRA_KEY_ID}",IV=0x{iv:032x}'
        for iv in range(3)
    ]
    assert "xtra/clip-0000/clip-0000_256k_4_081400000000_00000000_v3.aac" in playlist
    assert fake_sxm.count(EDGE_TUNE_PATH) == 1


def test_xtra_playlist_slides_and_peeks(fake_sxm, xtra_channels_response, monkeypatch):
    fake_sxm.xtra_channels = xtra_channels_response

    # drive the stitched-timeline clock by hand; the client only uses
    # time.monotonic()/time.time(), so a namespace stub is enough
    clock = {"now": 1000.0}
    monkeypatch.setattr(
        "sxm.client.time",
        SimpleNamespace(monotonic=lambda: clock["now"], time=_time.time),
    )

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        await client.get_playlist("nitro")
        clock["now"] += 45
        second = await client.get_playlist("nitro")
        # snapshot mid-flight; the third call below peeks even further
        peeks_after_second = fake_sxm.count(EDGE_PEEK_PATH)
        clock["now"] += 85
        third = await client.get_playlist("nitro")
        await client.close_session()
        return second, third, peeks_after_second

    second, third, peeks_after_second = run(scenario())

    # tune queued 3 clips (120s); +45s slides the window one segment and
    # peeks one more clip to refill the buffer
    assert "#EXT-X-MEDIA-SEQUENCE:1" in second
    assert peeks_after_second == 1

    # +130s total: the window has slid onto clip 3 and two more peeks
    # refilled the buffer
    assert "xtra/clip-0003/" in third
    assert "#EXT-X-MEDIA-SEQUENCE:10" in third
    assert fake_sxm.count(EDGE_PEEK_PATH) == 3


def test_xtra_segment_retrieval(fake_sxm, xtra_channels_response):
    fake_sxm.xtra_channels = xtra_channels_response

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        playlist = await client.get_playlist("nitro")
        name = next(line for line in playlist.split("\n") if line.endswith(".aac"))
        segment = await client.get_segment(name)
        await client.close_session()
        return name, segment

    name, segment = run(scenario())

    assert segment == b"clip-segment-" + name.rsplit("/", 1)[1].encode()


def test_xtra_playback_key_is_cached(fake_sxm):
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        first = await client.get_playback_key(XTRA_KEY_ID)
        second = await client.get_playback_key(XTRA_KEY_ID)
        await client.close_session()
        return first, second

    assert run(scenario()) == (bytes(range(16)), bytes(range(16)))
    assert fake_sxm.count(EDGE_KEY_PATH) == 1


def test_xtra_playlist_reports_tune_failure(fake_sxm, xtra_channels_response):
    fake_sxm.xtra_channels = xtra_channels_response
    fake_sxm.error_paths.add(EDGE_TUNE_PATH)

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        playlist = await client.get_playlist("nitro")
        await client.close_session()
        return playlist

    assert run(scenario()) is None


def test_sync_xtra_channels(fake_sxm, xtra_channels_response):
    fake_sxm.xtra_channels = xtra_channels_response
    client = make_sync_client(fake_sxm)
    client.authenticate()

    ids = [c["channelId"] for c in client.get_xtra_channels()]
    nitro = client.get_channel("nitro")
    playlist = client.get_playlist("nitro")
    client.close_session()

    assert ids == ["nitro", "octane-top-hits"]
    assert nitro is not None
    assert nitro.is_xtra
    assert nitro.ip_only
    assert nitro.channel_number == 1000
    assert playlist is not None
    assert playlist.split("\n")[3] == "#EXT-X-MEDIA-SEQUENCE:0"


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


def test_playlist_picks_first_variant(fake_sxm):
    # a master playlist advertising several variants resolves the first one
    # against the master playlist's own directory, and the segment rewrite
    # joins paths without a double slash
    fake_sxm.master_playlist = (
        b"#EXTM3U\n"
        b"#EXT-X-STREAM-INF:BANDWIDTH=256000\n"
        b"HLS_octane_256k_v3.m3u8\n"
        b"#EXT-X-STREAM-INF:BANDWIDTH=64000\n"
        b"HLS_octane_64k_v3.m3u8\n"
    )

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        playlist = await client.get_playlist("octane")
        await client.close_session()
        return playlist

    playlist = run(scenario())

    assert playlist is not None
    assert playlist.split("\n") == [
        "#EXTM3U",
        "AAC_Data/octane/media/128k/chunk_1.aac",
        "AAC_Data/octane/media/128k/chunk_2.aac",
    ]
    # the first (256k) variant is the one that got fetched
    paths = {urllib.parse.urlparse(url).path for url in fake_sxm.urls}
    assert "/AAC_Data/octane/HLS_octane_256k_v3.m3u8" in paths
    assert "/AAC_Data/octane/HLS_octane_64k_v3.m3u8" not in paths


def test_playlist_absolute_variant_url(fake_sxm):
    # an absolute variant entry is fetched as-is, and its query string does
    # not leak into the rewritten segment paths
    fake_sxm.master_playlist = (
        b"#EXTM3U\nhttps://other-cdn.test/hls/AAC_Data/octane/hq_v3.m3u8?token=abc\n"
    )
    fake_sxm.segment_playlist = b"#EXTM3U\n128k/chunk_1.aac\n"

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        playlist = await client.get_playlist("octane")
        await client.close_session()
        return playlist

    playlist = run(scenario())

    assert playlist is not None
    assert playlist.split("\n") == [
        "#EXTM3U",
        "AAC_Data/octane/128k/chunk_1.aac",
    ]


def test_playlist_segments_without_aac_data(fake_sxm, xm_live_channel_response):
    # a playlist url without AAC_Data (seen on newer CDN layouts) anchors
    # relative segment lines on the playlist's own directory instead of
    # crashing, and the rewritten paths resolve back through get_segment
    live_channel_data = xm_live_channel_response["moduleList"]["modules"][0][
        "moduleResponse"
    ]["liveChannelData"]
    for info in live_channel_data["hlsAudioInfos"]:
        info["url"] = info["url"].replace("/AAC_Data", "")
    fake_sxm.now_playing_queue.append(xm_live_channel_response)
    fake_sxm.segment_playlist = b"#EXTM3U\nmedia/128k/chunk_1.aac\n"

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        playlist = await client.get_playlist("octane")
        segment = await client.get_segment("octane/media/128k/chunk_1.aac")
        await client.close_session()
        return playlist, segment

    playlist, segment = run(scenario())

    assert playlist is not None
    assert playlist.split("\n") == ["#EXTM3U", "octane/media/128k/chunk_1.aac"]
    assert segment == SEGMENT_BODY


def test_playlist_absolute_segment_lines(fake_sxm):
    # segment lines that are already absolute urls are reduced to their
    # path so segment fetching stays rooted on the client's HLS root
    fake_sxm.segment_playlist = (
        b"#EXTM3U\nhttps://other-cdn.test/AAC_Data/octane/hq_1.aac?expires=99\n"
    )

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        playlist = await client.get_playlist("octane")
        await client.close_session()
        return playlist

    playlist = run(scenario())

    assert playlist is not None
    assert playlist.split("\n") == ["#EXTM3U", "AAC_Data/octane/hq_1.aac"]


def test_get_segment_preserves_hls_root_path(fake_sxm):
    # segment paths are root-relative: a root carrying its own path keeps
    # that path instead of losing it to a leading-slash segment path

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        # inject a root with a path component through the client's url cache
        client._urls = {
            "Live_Primary_HLS": "https://cdn.test/hls/",
            "Live_Secondary_HLS": "https://cdn.test/hls2/",
        }
        await client.get_segment("/AAC_Data/octane/0001.aac")
        await client.close_session()

        return fake_sxm.urls

    urls = run(scenario())

    paths = {urllib.parse.urlparse(url).path for url in urls}
    assert "/hls/AAC_Data/octane/0001.aac" in paths
    # the collapsed, rootless shape the old join produced must be gone
    assert "/AAC_Data/octane/0001.aac" not in paths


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
    assert client.favorite_channels == {}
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
        # let the scheduled teardown task run; it now cancels and joins the
        # metronome task before closing the session, so it takes a few hops
        for _ in range(10):
            if client._session is None:
                break
            await asyncio.sleep(0)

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
    # both HLS roots' masters failing leaves no playlist to fetch
    fake_sxm.playlist_statuses = [500, 500]

    async def scenario():
        client = make_async_client(fake_sxm)
        return await client.get_playlist("octane")

    assert run(scenario()) is None


def test_playlist_fails_over_between_hls_roots(fake_sxm):
    # the primary HLS root failing during variant resolution cuts over to
    # the secondary root without killing the stream
    fake_sxm.error_hosts = {urllib.parse.urlparse(PRIMARY_HLS_URL).hostname: 500}

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        playlist = await client.get_playlist("octane")
        await client.close_session()
        return client, playlist

    client, playlist = run(scenario())

    assert playlist is not None
    assert "chunk_1.aac" in playlist
    # the working root took over seamlessly
    assert client.primary is False
    hosts = {urllib.parse.urlparse(url).hostname for url in fake_sxm.urls}
    assert urllib.parse.urlparse(PRIMARY_HLS_URL).hostname in hosts
    assert urllib.parse.urlparse(SECONDARY_HLS_URL).hostname in hosts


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


def test_segment_fails_over_between_hls_roots(fake_sxm):
    # a dead primary CDN edge on a segment cuts over to the secondary root
    # mid-stream without dropping buffered playlists
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        playlist = await client.get_playlist("octane")

        fake_sxm.error_hosts = {urllib.parse.urlparse(PRIMARY_HLS_URL).hostname: 500}
        segment = await client.get_segment("AAC_Data/octane/0001.aac")
        await client.close_session()
        return client, playlist, segment

    client, playlist, segment = run(scenario())

    assert "chunk_1.aac" in playlist
    assert segment == SEGMENT_BODY
    # the working root took over seamlessly
    assert client.primary is False


def test_segment_forbidden_raises_before_failover(fake_sxm):
    # 403 is an auth problem on both roots: it must raise so the caller
    # renews the session, not silently fail over
    fake_sxm.segment_status = 403

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        try:
            await client.get_segment("AAC_Data/octane/0001.aac")
        finally:
            await client.close_session()

    with pytest.raises(RetryError):
        run(scenario())

    # every retry stayed on the primary root
    hosts = {urllib.parse.urlparse(url).hostname for url in fake_sxm.urls}
    assert urllib.parse.urlparse(SECONDARY_HLS_URL).hostname not in hosts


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


def test_stale_playlist_served_when_refresh_fails(fake_sxm):
    # an outage mid-stream degrades to the buffered playlist instead of
    # erroring, both when the now-playing lookup fails outright and when
    # SXM declines it with an error message
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        fresh = await client.get_playlist("octane")

        fake_sxm.error_paths.add(NOW_PLAYING_PATH)
        outage = await client.get_playlist("octane", use_cache=False)

        fake_sxm.error_paths.clear()
        fake_sxm.now_playing_queue.append(_status_message(300))
        declined = await client.get_playlist("octane", use_cache=False)
        await client.close_session()
        return fresh, outage, declined

    fresh, outage, declined = run(scenario())

    assert "chunk_1.aac" in fresh
    assert outage == fresh
    assert declined == fresh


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


# ------------------------------------------------------------
# metronome clock-offset tracking
# ------------------------------------------------------------


def test_get_offset_measures_drift(fake_sxm):
    async def scenario():
        # metronome off so the explicit call is the only measurement
        client = attach_fake(
            SXMClientAsync("user", "password", user_agent=TEST_UA, _metronome=False),
            fake_sxm,
        )
        await client.authenticate()

        offset = await client.get_offset()
        await client.close_session()
        return offset

    offset = run(scenario())

    # the fake builds the body timestamp and Date header from the same
    # instant, so the true drift is 0 modulo the header's 1s resolution
    assert offset is not None
    assert timedelta(0) <= offset < timedelta(seconds=1)
    assert fake_sxm.count(EDGE_METRONOME_PATH) == 1


def test_metronome_background_task_runs(fake_sxm):
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        # the first API call spawned the metronome task; pump the loop
        # until the first measurement lands
        for _ in range(100):
            if client.offset is not None:
                break
            await asyncio.sleep(0)

        task = client._metronome_task
        task_running = task is not None and not task.done()
        offset = client.offset
        await client.close_session()
        return task, task_running, offset

    task, task_running, offset = run(scenario())

    assert task is not None
    assert task_running
    assert offset is not None
    assert timedelta(0) <= offset < timedelta(seconds=1)
    assert fake_sxm.count(EDGE_METRONOME_PATH) >= 1


def test_metronome_task_restarts(fake_sxm):
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        for _ in range(100):
            if client._metronome_task is not None:
                break
            await asyncio.sleep(0)

        old_task = client._metronome_task
        old_task.cancel()
        with contextlib.suppress(CancelledError):
            await old_task

        # any later API call notices the dead task and restarts it
        await client.get_configuration()
        new_task = client._metronome_task
        new_task_running = new_task is not None and not new_task.done()
        await client.close_session()
        return old_task, new_task, new_task_running

    old_task, new_task, new_task_running = run(scenario())

    assert old_task.done()
    assert new_task is not old_task
    assert new_task_running


def test_metronome_disabled_for_sync_client(fake_sxm):
    client = make_sync_client(fake_sxm)
    assert client.authenticate() is True

    # the sync client cannot keep a loop alive between calls, so the
    # background task must never start for the async client it owns
    assert client.async_client._metronome_enabled is False
    assert client.async_client._metronome_task is None
    assert client.offset is None

    # the offset can still be measured on demand
    offset = client.get_offset()
    assert offset is not None
    assert timedelta(0) <= offset < timedelta(seconds=1)
    assert client.async_client._metronome_task is None
