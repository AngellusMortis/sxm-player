"""End-to-end tests for the public SXM clients against a fake SXM server.

The fake server serves the same response shapes as the SXM edge-gateway
API (sessions, the unified channel catalog, linear and XTRA playback,
live metadata) and its stream CDN from the sample fixtures in
`tests/sample_data`, so every flow below runs the real client code fully
offline and only through the public API.
"""

import asyncio
import base64
import contextlib
import email.utils
import json
import threading
import time as _time
from asyncio.exceptions import CancelledError
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import httpx
import pytest
from tenacity import RetryError

from sxm import (
    ChannelSort,
    ChannelType,
    MusicChannelType,
    QualitySize,
    RegionChoice,
    SXMClient,
    SXMClientAsync,
    XMImage,
    XMLiveChannel,
    XMSong,
)
from sxm.client import (
    BROWSE_ALL_CHANNELS_CONTAINER_ID,
    BROWSE_ALL_CHANNELS_PAGE_ID,
    BROWSE_ALL_CHANNELS_SET_ID,
    EDGE_IMAGE_BASE,
    FALLBACK_UA,
)

TEST_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/92.0.4515.107 Safari/537.36"
)

# the edge-gateway calls the clients make
EDGE_HOST = "api.edge-gateway.siriusxm.com"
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
EDGE_LIVE_UPDATE_PATH = "/playback/play/v1/liveUpdate"
EDGE_METRONOME_PATH = "/time/v1/metronome"
EDGE_KEY_PREFIX = "/playback/key/v1/"
EDGE_KEY_URL = f"https://{EDGE_HOST}{EDGE_KEY_PREFIX}"
XTRA_KEY_ID = "deadbeef-0000-0000-0000-000000000000"
EDGE_KEY_PATH = EDGE_KEY_PREFIX + XTRA_KEY_ID
LOOKAROUND_HOST = "lookaround-cache-prod.streaming.siriusxm.com"
LOOKAROUND_PATH = "/playbackservices/v1/live/lookAround"
CLIPS_HOST = "https://clips.test"
EDGE_TOKEN_EXPIRY = "2099-01-01T00:00:00Z"

OCTANE_GUID = "0fed9647-cc82-24d7-526d-98762e8a52cd"

# linear streams: the CDN host, the key each stream's playlist names, and
# the window of segments SXM's playlists hold
LIVE_HOST = "live.test"
LIVE_URL = f"https://{LIVE_HOST}"
PRIMARY_KEY_ID = "feedface-0000-0000-0000-000000000000"
PRIMARY_IV = "0x000102030405060708090a0b0c0d0e0f"
SECONDARY_KEY_ID = "00000000-0000-0000-0000-000000000000"
LIVE_SEQUENCE = 80000
LIVE_SEGMENTS = 40
LIVE_SEGMENT_SECONDS = 9.75
# wall-clock time segment `LIVE_SEQUENCE` starts at
LIVE_START = datetime(2021, 7, 15, 1, tzinfo=timezone.utc).timestamp()
SEGMENT_BODY = b"segment-bytes"


def edge_time(timestamp, zulu=True):
    # the millisecond ISO time SXM stamps its payloads and playlists with
    stamp = datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat(
        timespec="milliseconds"
    )
    return stamp.replace("+00:00", "Z") if zulu else stamp


def segment_paths(playlist):
    return [line for line in playlist.split("\n") if line.endswith(".aac")]


class FakeClock:
    """Hand-driven stand-in for the `time` module the client reads"""

    def __init__(self):
        self.elapsed = 0.0
        self._start = _time.time()

    def monotonic(self):
        return 1000.0 + self.elapsed

    def time(self):
        return self._start + self.elapsed


class FakeSXM:
    """Fake SXM edge-gateway API and stream CDN backed by sample fixtures.

    Supports the minimum surface the clients exercise: the device,
    identity and session chain behind a login, the unified channel
    catalog, linear playback (tuning, the stream playlists and segments,
    live metadata), XTRA playback (tune, peek and clips), playback keys
    and the metronome.

    Logging in takes the username `user` and the password `password`.
    Playback endpoints answer 401 without a session token and 403 for the
    anonymous one, like SXM does, and no other host accepts the token.

    State knobs for failure scenarios:
      * `error_paths` -- paths that respond with a server error
      * `unreachable` -- hosts and paths whose requests fail with a
        connection error
      * `raw_bodies` -- raw replacement bodies by path, served with a 200
      * `token_expiry` -- expiry stamped on the session tokens handed out
      * `identity_statuses` / `tune_statuses` / `live_update_statuses` /
        `browse_statuses` -- HTTP statuses served in order by that
        endpoint (falls back to 200)
      * `browse_body` -- replacement catalog page body
      * `xtra_channels` -- extra shuffle channels served by the catalog
      * `filters_seen` / `sorts_seen` -- filter and sort ids the client
        sent with each catalog page request
      * `tune_requests` / `live_update_requests` -- bodies the client
        sent to those endpoints
      * `live_update` -- live metadata served by the liveUpdate endpoint
        and along with every linear tune
      * `lookaround_channels` -- channels in the lookAround feed
      * `time` -- clock the stream url expiries are stamped from
      * `stream_lifetime` -- seconds a linear tune's stream urls stay
        valid for
      * `lapsed_signatures` -- signed url parts SXM stopped honoring;
        every linear tune signs its stream urls with a new one
      * `stream_statuses` -- HTTP status served for everything under a
        linear stream, keyed by its name (`primary` or `secondary`)
      * `playlist_statuses` -- HTTP statuses served in order for linear
        playlist requests, masters included (falls back to 200)
      * `master_playlist` -- replacement master playlist body
      * `segment_playlist` -- replacement body for the playlist that
        lists the AAC segments
      * `live_sequence` -- media sequence number the generated segment
        playlists start at
      * `segment_status` -- HTTP status for segment requests
      * `clip_failures` -- XTRA clip requests left to fail with a
        connection error before clips are served again
    """

    def __init__(self, channels, live_update, xtra_channels=()):
        self.channels = channels
        self.xtra_channels = list(xtra_channels)
        self.live_update = live_update

        self.error_paths = set()
        self.unreachable = set()
        self.raw_bodies = {}
        self.token_expiry = EDGE_TOKEN_EXPIRY
        self.identity_statuses = []
        self.tune_statuses = []
        self.live_update_statuses = []
        self.browse_body = None
        self.browse_statuses = []
        self.filters_seen = []
        self.sorts_seen = []
        self.tune_requests = []
        self.live_update_requests = []
        self.lookaround_channels = {}
        self.time = _time.time
        self.stream_lifetime = 24 * 60 * 60
        self.signature_counter = 0
        self.lapsed_signatures = set()
        self.stream_statuses = {}
        self.playlist_statuses = []
        self.master_playlist = None
        self.segment_playlist = None
        self.live_sequence = LIVE_SEQUENCE
        self.segment_status = 200
        self.clip_counter = 0
        self.clip_failures = 0
        self.requests = []
        self.urls = []
        self.user_agents = []

    def count(self, path):
        return self.requests.count(path)

    def handler(self, request):
        self.requests.append(request.url.path)
        self.urls.append(str(request.url))
        self.user_agents.append(request.headers.get("user-agent"))
        path = request.url.path

        if request.url.host in self.unreachable or path in self.unreachable:
            raise httpx.ConnectError("host unreachable", request=request)

        if path in self.error_paths:
            return httpx.Response(500)

        if path in self.raw_bodies:
            return httpx.Response(200, content=self.raw_bodies[path])

        if request.url.host != EDGE_HOST:
            if "authorization" in request.headers:
                # stream urls are presigned and the lookAround feed is
                # public; the session token has no business on those hosts
                return httpx.Response(400)
            return self._cdn_response(request)

        if path == EDGE_DEVICE_PATH:
            return self._raw_json({"grant": "device-grant"})

        if path == EDGE_ANON_SESSION_PATH:
            if self._bearer(request) != "device-grant":
                return httpx.Response(401)
            return self._raw_json(
                {"accessToken": "anon-token", "accessTokenExpiresAt": self.token_expiry}
            )

        if path == EDGE_IDENTITY_PATH:
            status = self._next_status(self.identity_statuses)
            if self._bearer(request) != "anon-token" or json.loads(request.content) != {
                "handle": "user",
                "password": "password",
            }:
                status = 401
            if status != 200:
                return httpx.Response(status)
            return self._raw_json({"grant": "identity-grant"})

        if path == EDGE_AUTH_SESSION_PATH:
            if self._bearer(request) != "identity-grant":
                return httpx.Response(401)
            return self._raw_json(
                {"accessToken": "auth-token", "accessTokenExpiresAt": self.token_expiry}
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

        if path.startswith("/playback/"):
            return self._playback_response(request)

        return httpx.Response(404)

    def _playback_response(self, request):
        """Serves the playback endpoints, which want the authenticated session"""

        path = request.url.path
        token = self._bearer(request)
        if token == "anon-token":
            return httpx.Response(403)
        if token != "auth-token":
            return httpx.Response(401)

        if path == EDGE_TUNE_PATH:
            status = self._next_status(self.tune_statuses)
            if status != 200:
                return httpx.Response(status)

            body = json.loads(request.content)
            self.tune_requests.append(body)
            if body["type"] == "channel-xtra":
                # tuning seeds the queue with a few clips at once
                return self._raw_json(self._xtra_response(3))
            return self._raw_json(self._linear_response(body["id"]))

        if path == EDGE_PEEK_PATH:
            # each peek hands back the next clip in the queue
            return self._raw_json(self._xtra_response(1))

        if path == EDGE_LIVE_UPDATE_PATH:
            status = self._next_status(self.live_update_statuses)
            if status != 200:
                return httpx.Response(status)

            self.live_update_requests.append(json.loads(request.content))
            return self._raw_json(self.live_update)

        if path.startswith(EDGE_KEY_PREFIX):
            return self._raw_json(
                {
                    "keyId": path[len(EDGE_KEY_PREFIX) :],
                    "key": base64.b64encode(bytes(range(16))).decode(),
                }
            )

        return httpx.Response(404)

    def _cdn_response(self, request):
        """Serves everything that lives outside the edge-gateway api"""

        path = request.url.path

        if path == LOOKAROUND_PATH:
            return self._raw_json(
                {
                    "delta": edge_time(self.time()),
                    "channels": self.lookaround_channels,
                    "events": {},
                }
            )

        if path.startswith("/clips/"):
            if self.clip_failures > 0:
                self.clip_failures -= 1
                raise httpx.ConnectError("clip host unreachable", request=request)
            return self._clip_response(request)

        if path.startswith("/v1/"):
            return self._stream_response(request)

        if path.endswith((".m3u8", ".aac")):
            # a playlist can point anywhere, not just at SXM's own layout
            return self._media_response(request, legacy=False)

        return httpx.Response(404)

    @staticmethod
    def _bearer(request):
        return request.headers.get("authorization", "").replace("Bearer ", "")

    @staticmethod
    def _next_status(statuses):
        return statuses.pop(0) if statuses else 200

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

    def _linear_response(self, guid):
        """Builds a linear tune response with freshly signed stream urls"""

        self.signature_counter += 1
        signature = f"sig-{self.signature_counter:04d}"
        base = f"{LIVE_URL}/v1/{signature}"
        slug = next(
            channel["channelId"]
            for channel in self.channels
            if channel["channelGuid"] == guid
        )
        valid_until = edge_time(self.time() + self.stream_lifetime)

        return {
            "id": guid,
            "type": "channel-linear",
            "streams": [
                {
                    "id": f"stream-{signature}",
                    "urls": [
                        {
                            "name": "primary",
                            "url": f"{base}/{slug}/enc/mv_long.m3u8",
                            "validUntil": valid_until,
                            "isPrimary": True,
                        },
                        {
                            "name": "secondary",
                            "url": (
                                f"{base}/sec-1/AAC_Data/{slug}"
                                f"/{slug}_variant_web_v3.m3u8"
                            ),
                            "validUntil": valid_until,
                            "isPrimary": False,
                        },
                    ],
                    # the timeline liveUpdate serves rides along with a tune
                    "metadata": {
                        "live": {
                            key: value
                            for key, value in self.live_update.items()
                            if key not in {"id", "type"}
                        }
                    },
                }
            ],
        }

    def _stream_response(self, request):
        """Serves a linear stream's playlists and segments"""

        # /v1/<signature>/<channel>/enc/... is the primary stream and
        # /v1/<signature>/sec-1/AAC_Data/<channel>/... the secondary one
        parts = request.url.path.strip("/").split("/")
        name = "secondary" if parts[2] == "sec-1" else "primary"

        if parts[1] in self.lapsed_signatures:
            return httpx.Response(403)
        if name in self.stream_statuses:
            return httpx.Response(self.stream_statuses[name])

        return self._media_response(request, legacy=name == "secondary")

    def _media_response(self, request, legacy):
        """Serves a master playlist, a segment playlist or a segment"""

        path = request.url.path
        name = path.rsplit("/", 1)[1]

        if name.endswith(".aac"):
            if self.segment_status != 200:
                return httpx.Response(self.segment_status)
            return httpx.Response(200, content=SEGMENT_BODY)

        status = self._next_status(self.playlist_statuses)
        if status != 200:
            return httpx.Response(status)

        if name == "mv_long.m3u8" or name.endswith("_variant_web_v3.m3u8"):
            body = self.master_playlist or self._master_playlist(path, legacy)
        else:
            body = self.segment_playlist or self._segment_playlist(legacy)
        return httpx.Response(200, content=body)

    @staticmethod
    def _master_playlist(path, legacy):
        """Builds the master playlist SXM serves for a linear stream"""

        if legacy:
            slug = path.strip("/").split("/")[4]
            lines = ["#EXTM3U", "#EXT-X-ALLOW-CACHE:NO", "#EXT-X-VERSION:3"]
            for bandwidth, quality in (
                (281600, "256k"),
                (140800, "128k"),
                (70400, "64k"),
                (35200, "32k"),
            ):
                lines.append(f"#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH={bandwidth}")
                lines.append(f"HLS_{slug}_{quality}_v3/{slug}_{quality}_web_v3.m3u8")
        else:
            lines = ["#EXTM3U", "#EXT-X-INDEPENDENT-SEGMENTS"]
            for bandwidth, quality in (
                (128000, "128k"),
                (32000, "32k"),
                (64000, "64k"),
                (256000, "256k"),
            ):
                lines.append(
                    f"#EXT-X-STREAM-INF:BANDWIDTH={bandwidth},CLOSED-CAPTIONS=NONE"
                )
                lines.append(f"{quality}/{quality}_slide_long.m3u8")

        return ("\n".join(lines) + "\n").encode()

    def _segment_playlist(self, legacy):
        """Builds the live playlist SXM serves for a linear stream"""

        def starts_at(sequence):
            return LIVE_START + LIVE_SEGMENT_SECONDS * (sequence - LIVE_SEQUENCE)

        sequences = range(self.live_sequence, self.live_sequence + LIVE_SEGMENTS)
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:3",
            "#EXT-X-TARGETDURATION:10",
            f"#EXT-X-MEDIA-SEQUENCE:{self.live_sequence}",
        ]
        if legacy:
            # the secondary stream dates every segment and leaves the IV
            # out of its key line, which makes it the media sequence number
            lines.append("#EXT-X-ALLOW-CACHE:NO")
            lines.append(
                f'#EXT-X-KEY:METHOD=AES-128,URI="{EDGE_KEY_URL}{SECONDARY_KEY_ID}"'
            )
            for sequence in sequences:
                stamp = edge_time(starts_at(sequence), zulu=False)
                lines.append(f"#EXT-X-PROGRAM-DATE-TIME:{stamp}")
                lines.append(f"#EXTINF:{LIVE_SEGMENT_SECONDS},")
                lines.append(f"octane_256k_1_{sequence:08d}_v3.aac")
        else:
            # the primary stream dates its first segment only and spells
            # the IV out
            stamp = edge_time(starts_at(self.live_sequence))
            lines.append(f"#EXT-X-PROGRAM-DATE-TIME:{stamp}")
            lines.append(
                f'#EXT-X-KEY:METHOD=AES-128,URI="{EDGE_KEY_URL}{PRIMARY_KEY_ID}",'
                f"IV={PRIMARY_IV}"
            )
            for sequence in sequences:
                lines.append(f"#EXTINF:{LIVE_SEGMENT_SECONDS},")
                lines.append(f"2021196/01/{sequence:08d}.aac")

        return ("\n".join(lines) + "\n").encode()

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
                f'#EXT-X-KEY:METHOD=AES-128,URI="{EDGE_KEY_URL}{XTRA_KEY_ID}"',
            ]
            for i in range(4):
                lines.append("#EXTINF:10.0,")
                lines.append(f"{sid}_256k_4_081400000000_000000{i:02d}_v3.aac")
            lines.append("#EXT-X-ENDLIST")
            return httpx.Response(200, content="\n".join(lines).encode())

        return httpx.Response(200, content=b"clip-segment-" + parts[-1].encode())


def run(coro):
    return asyncio.run(coro)


class LoopBoundTransport(httpx.MockTransport):
    """Fake transport that, like real connections, only works on one event loop"""

    def __init__(self, handler):
        super().__init__(handler)
        self.loop = None

    def claim_loop(self):
        loop = asyncio.get_running_loop()
        if self.loop is None:
            self.loop = loop
        if self.loop is not loop:
            raise RuntimeError("HTTP session used on a second event loop")

    async def handle_async_request(self, request):
        self.claim_loop()
        return await super().handle_async_request(request)

    async def aclose(self):
        self.claim_loop()


def attach_fake(client, fake):
    # every HTTP session the client opens is served by the fake server
    client._session_factory = lambda: httpx.AsyncClient(
        transport=LoopBoundTransport(fake.handler)
    )
    client._open_session()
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
def fake_sxm(xm_channels_response, edge_live_update_response):
    return FakeSXM(xm_channels_response, edge_live_update_response)


@pytest.fixture
def clock(monkeypatch, fake_sxm):
    # the client only reads time.monotonic()/time.time(), so swapping the
    # module it sees lets a test move its clock by hand; the fake server
    # stamps stream url expiries from the same clock
    fake_clock = FakeClock()
    monkeypatch.setattr("sxm.client.time", fake_clock)
    fake_sxm.time = fake_clock.time
    return fake_clock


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
    assert update_interval == 5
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

    # authenticating reuses the session the login opened
    assert fake_sxm.count(EDGE_DEVICE_PATH) == 1
    assert fake_sxm.count(EDGE_IDENTITY_PATH) == 1

    # the configured user agent is what SXM sees
    assert fake_sxm.user_agents[0] == TEST_UA


def test_login_replaces_session(fake_sxm):
    # an explicit login always opens a new session, even when the client
    # already holds a working one
    async def scenario():
        client = make_async_client(fake_sxm)
        return await client.login(), await client.login()

    assert run(scenario()) == (True, True)
    assert fake_sxm.count(EDGE_DEVICE_PATH) == 2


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


def test_closed_client_logs_in_again(fake_sxm):
    # closing drops the session token along with the HTTP session, so the
    # next request starts over with a new login
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        await client.close_session()

        channels = await client.get_channels()
        await client.close_session()
        return channels

    assert len(run(scenario())) == 363
    assert fake_sxm.count(EDGE_DEVICE_PATH) == 2


def test_session_is_kept_within_an_event_loop(fake_sxm):
    # connections are only reused while requests share one HTTP session
    async def scenario():
        client = make_async_client(fake_sxm)
        session = client._get_session()
        await client.get_channels()
        kept = client._get_session() is session
        await client.close_session()
        return kept

    assert run(scenario()) is True


def test_sync_calls_share_one_login(fake_sxm):
    # every sync call runs on an event loop of its own, which the HTTP
    # session of the call before cannot follow, so the SXM login has to
    client = make_sync_client(fake_sxm)

    assert client.authenticate() is True
    octane = client.get_channel("octane")
    assert client.get_now_playing(octane)["messages"][0]["code"] == 100
    client.close_session()

    assert fake_sxm.count(EDGE_DEVICE_PATH) == 1


def test_async_client_follows_a_new_event_loop(fake_sxm):
    # the web server logs in through the sync client, then serves requests
    # from its async client on the loop aiohttp starts
    client = make_sync_client(fake_sxm)
    assert client.authenticate() is True

    playlist = run(client.async_client.get_playlist("octane"))
    client.close_session()

    assert len(segment_paths(playlist)) == 30
    assert fake_sxm.count(EDGE_DEVICE_PATH) == 1


def test_close_session_from_another_event_loop(fake_sxm):
    # connections can only be closed on the event loop that opened them,
    # which is often gone by the time a client is closed
    client = make_async_client(fake_sxm)
    assert run(client.authenticate()) is True

    run(client.close_session())

    assert client._session is None
    assert client.is_logged_in is False


def test_sync_client_closes_after_iterating(fake_sxm):
    # the sync iterators run on an event loop they close when exhausted
    with make_sync_client(fake_sxm) as client:
        channels = list(client.iter_channels())

    assert len(channels) == 363
    assert client.is_logged_in is False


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
    assert len(segment_paths(results["playlist"])) == 30
    assert results["closed"] is True


def test_login_rejected(fake_sxm):
    # SXM turns a wrong password down; the client is left with an
    # anonymous session that can still browse the catalog
    async def scenario():
        client = attach_fake(
            SXMClientAsync("user", "wrong-password", user_agent=TEST_UA), fake_sxm
        )
        logged_in = await client.login()
        authenticated = await client.authenticate()
        channels = await client.get_channels()
        is_logged_in = client.is_logged_in
        await client.close_session()
        return logged_in, authenticated, is_logged_in, len(channels)

    assert run(scenario()) == (False, False, False, 363)


def test_login_server_error(fake_sxm):
    # an outage at any step of the login leaves the client logged out
    async def scenario(path):
        fake_sxm.error_paths = {path}
        client = make_async_client(fake_sxm)
        logged_in = await client.login()
        is_logged_in = client.is_logged_in
        await client.close_session()
        return logged_in, is_logged_in

    for path in (
        EDGE_DEVICE_PATH,
        EDGE_ANON_SESSION_PATH,
        EDGE_IDENTITY_PATH,
        EDGE_AUTH_SESSION_PATH,
    ):
        assert run(scenario(path)) == (False, False)


def test_login_survives_malformed_responses(fake_sxm):
    # SXM occasionally changes its response shapes, and a gateway in front
    # of it can answer with an error page; a login that cannot be
    # understood must report failure instead of crashing
    async def scenario(path, body):
        fake_sxm.raw_bodies = {path: body}
        client = make_async_client(fake_sxm)
        logged_in = await client.login()
        await client.close_session()
        return logged_in

    for path in (
        EDGE_DEVICE_PATH,
        EDGE_ANON_SESSION_PATH,
        EDGE_IDENTITY_PATH,
        EDGE_AUTH_SESSION_PATH,
    ):
        assert run(scenario(path, b'{"unexpected": "payload"}')) is False
        assert run(scenario(path, b"<html>502 Bad Gateway</html>")) is False


def test_login_survives_unreachable_endpoints(fake_sxm):
    # a connection that drops partway through the login reports failure
    # too, whichever step it dies on
    async def scenario(path):
        fake_sxm.unreachable = {path}
        client = make_async_client(fake_sxm)
        logged_in = await client.login()
        await client.close_session()
        return logged_in

    for path in (
        EDGE_DEVICE_PATH,
        EDGE_ANON_SESSION_PATH,
        EDGE_IDENTITY_PATH,
        EDGE_AUTH_SESSION_PATH,
    ):
        assert run(scenario(path)) is False


def test_session_without_expiry_is_short_lived(fake_sxm, clock):
    # a session SXM hands out without an expiry is only trusted for a
    # couple of hours
    fake_sxm.raw_bodies = {EDGE_AUTH_SESSION_PATH: b'{"accessToken": "auth-token"}'}

    async def scenario():
        client = make_async_client(fake_sxm)
        logged_in = await client.login()
        clock.elapsed += 2 * 60 * 60
        return logged_in, client.is_logged_in

    assert run(scenario()) == (True, False)


def test_requests_report_no_session(fake_sxm):
    # when SXM cannot be logged into, requests depending on a session
    # return nothing instead of raising
    fake_sxm.error_paths.add(EDGE_DEVICE_PATH)

    async def scenario():
        client = make_async_client(fake_sxm)
        return (
            await client.authenticate(),
            await client.get_channels(),
            await client.get_playlist("octane"),
            await client.get_playback_key(PRIMARY_KEY_ID),
            await client.get_offset(),
        )

    assert run(scenario()) == (False, [], None, None, None)


def test_requests_survive_unreachable_api(fake_sxm):
    # SXM's api dropping off the network mid-session degrades every
    # request to an empty answer, while a channel that is already tuned
    # keeps playing off the stream urls in hand
    async def scenario():
        client = make_async_client(fake_sxm)
        octane = await client.get_channel("octane")
        await client.get_playlist("octane")

        fake_sxm.unreachable = {EDGE_HOST}
        return (
            await client.get_channels(),
            await client.get_now_playing(octane),
            await client.get_playback_key(PRIMARY_KEY_ID),
            await client.get_offset(),
            len(segment_paths(await client.get_playlist("octane"))),
        )

    assert run(scenario()) == ([], None, None, None, 30)


def test_session_token_renews_before_expiry(fake_sxm, clock):
    # session tokens only last a few hours; a lapsed one is swapped for a
    # new one by the next request without the caller logging in again
    fake_sxm.token_expiry = edge_time(clock.time() + 3600)

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        await client.get_channels()
        logins = fake_sxm.count(EDGE_DEVICE_PATH)

        clock.elapsed += 3600
        lapsed = not client.is_logged_in
        fake_sxm.token_expiry = edge_time(clock.time() + 3600)
        channels = await client.get_channels()
        renewed = client.is_logged_in
        await client.close_session()
        return logins, lapsed, len(channels), renewed

    assert run(scenario()) == (1, True, 363, True)
    assert fake_sxm.count(EDGE_DEVICE_PATH) == 2


def test_fallback_user_agent(monkeypatch):
    # when the browser user-agent generator blows up for any reason the
    # client still works with the hard-coded fallback
    monkeypatch.setattr(
        "sxm.client.UserAgent", MagicMock(side_effect=RuntimeError("offline"))
    )

    # reuse the fake server without the explicit user agent
    fake = FakeSXM([], {})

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


def test_channels_survive_bad_responses():
    async def scenario(browse_body):
        fake = FakeSXM([], {})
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
    fake = FakeSXM([], {})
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
        authenticated = await client.authenticate()
        channels = await client.get_channels()
        await client.close_session()
        return authenticated, channels

    authenticated, channels = run(scenario())

    assert authenticated is False
    assert len(channels) == 363


def test_playback_logs_in_again_after_anonymous_fallback(fake_sxm, clock):
    # an anonymous session cannot play anything; playback turning it down
    # triggers another login, but no more than one a minute so a rejected
    # password is not hammered
    fake_sxm.identity_statuses = [500, 500]

    async def scenario():
        client = make_async_client(fake_sxm)
        authenticated = await client.authenticate()
        refused = await client.get_playlist("octane")
        logins_after_refusal = fake_sxm.count(EDGE_IDENTITY_PATH)

        clock.elapsed += 60
        still_refused = await client.get_playlist("octane")

        clock.elapsed += 60
        playlist = await client.get_playlist("octane")
        logged_in = client.is_logged_in
        await client.close_session()
        return (
            authenticated,
            refused,
            logins_after_refusal,
            still_refused,
            playlist,
            logged_in,
        )

    (
        authenticated,
        refused,
        logins_after_refusal,
        still_refused,
        playlist,
        logged_in,
    ) = run(scenario())

    assert authenticated is False
    assert refused is None
    assert logins_after_refusal == 1
    assert still_refused is None
    assert playlist is not None
    assert logged_in is True
    assert fake_sxm.count(EDGE_IDENTITY_PATH) == 3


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
    # XTRA channels tune with their own flavor of the request
    assert fake_sxm.tune_requests[0]["type"] == "channel-xtra"
    assert fake_sxm.tune_requests[0]["manifestVariant"] == "FULL"


def test_xtra_playlist_slides_and_peeks(fake_sxm, xtra_channels_response, clock):
    fake_sxm.xtra_channels = xtra_channels_response

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        await client.get_playlist("nitro")
        clock.elapsed += 45
        second = await client.get_playlist("nitro")
        # snapshot mid-flight; the third call below peeks even further
        peeks_after_second = fake_sxm.count(EDGE_PEEK_PATH)
        clock.elapsed += 85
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


def test_playback_key_is_cached(fake_sxm):
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        first = await client.get_playback_key(XTRA_KEY_ID)
        second = await client.get_playback_key(XTRA_KEY_ID)
        await client.close_session()
        return first, second

    assert run(scenario()) == (bytes(range(16)), bytes(range(16)))
    assert fake_sxm.count(EDGE_KEY_PATH) == 1


def test_playback_key_unavailable(fake_sxm):
    # a key SXM will not hand out, or one that is not an AES-128 key, is
    # reported as missing and asked for again next time
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        fake_sxm.error_paths.add(EDGE_KEY_PATH)
        outage = await client.get_playback_key(XTRA_KEY_ID)

        fake_sxm.error_paths.clear()
        keys = []
        for body in (
            b"<html>502 Bad Gateway</html>",
            b'{"unexpected": "payload"}',
            b'{"key": null}',
            b'{"key": "c2hvcnQ="}',
        ):
            fake_sxm.raw_bodies = {EDGE_KEY_PATH: body}
            keys.append(await client.get_playback_key(XTRA_KEY_ID))

        fake_sxm.raw_bodies = {}
        recovered = await client.get_playback_key(XTRA_KEY_ID)
        await client.close_session()
        return outage, keys, recovered

    outage, keys, recovered = run(scenario())

    assert outage is None
    assert keys == [None] * 4
    assert recovered == bytes(range(16))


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
    module = data["moduleList"]["modules"][0]
    assert module["updateFrequency"] == 5
    assert module["moduleResponse"]["liveChannelData"]["channelId"] == "octane"

    # SXM is asked about the channel by guid, for a window reaching past now
    request = fake_sxm.live_update_requests[0]
    assert request["channelId"] == OCTANE_GUID
    assert request["startTimestamp"] < request["endTimestamp"]


def test_now_playing_maps_onto_live_channel_models(fake_sxm):
    # the timeline keeps the shape the models were built for, so they read
    # the shows and cuts out of it like they always did
    async def scenario():
        client = make_async_client(fake_sxm)
        octane = await client.get_channel("octane")
        data = await client.get_now_playing(octane)
        await client.close_session()
        return data

    live = XMLiveChannel.from_dict(run(scenario())["moduleList"]["modules"][0])
    now = datetime(2026, 12, 17, 0, 45, tzinfo=timezone.utc)

    assert live.id == "octane"
    # the render time is the client's own clock
    assert live.tune_time is not None
    assert abs(live.tune_time - datetime.now(timezone.utc)) < timedelta(minutes=1)

    assert len(live.cut_markers) == 8
    assert len(live.song_cuts) == 6

    latest = live.get_latest_cut(now)
    assert latest is not None
    assert latest.guid == "9c3fbb83-c911-cd35-fa85-6e76218986f5"
    assert latest.time == datetime(2026, 12, 17, 0, 43, 58, 160000, tzinfo=timezone.utc)
    assert latest.duration == timedelta(seconds=268)
    song = latest.cut
    assert isinstance(song, XMSong)
    assert song.title == "Beautiful"
    assert [artist.name for artist in song.artists] == ["Chad Gray"]
    assert song.album is not None
    assert song.album.title == "Beautiful"
    # album art comes as an absolute image server url under the size name
    # the legacy api used
    assert len(song.album.arts) == 1
    art = song.album.arts[0]
    assert isinstance(art, XMImage)
    assert art.url.startswith(EDGE_IMAGE_BASE)
    assert (art.size, art.width, art.height) == ("MEDIUM", 450, 450)

    # a song SXM has no album name for still carries its art
    unnamed = live.song_cuts[0].cut
    assert isinstance(unnamed, XMSong)
    assert unnamed.title == "Coming Undone"
    assert unnamed.album is not None
    assert unnamed.album.title is None
    assert len(unnamed.album.arts) == 1

    # links, ads and station ids are cuts too, just not songs
    link = live.cut_markers[-2].cut
    assert not isinstance(link, XMSong)
    assert link.title == "in the APP"
    assert [artist.name for artist in link.artists] == ["Dad Rock"]

    assert len(live.episode_markers) == 2
    episode = live.get_latest_episode(now)
    assert episode is not None
    assert episode.guid == "15060103-2363-8c7c-6f05-892f5038939c"
    assert episode.time == datetime(2026, 12, 17, tzinfo=timezone.utc)
    assert episode.duration == timedelta(hours=5)
    assert episode.episode.long_title == "Octane with Jose Mangin"
    show = episode.episode.show
    assert show.guid == "6d94e735-19c7-4523-8103-45083eaca96d"
    assert show.long_title == "Octane with Jose Mangin"
    arts = [art for art in show.arts if isinstance(art, XMImage)]
    assert [(art.name, art.width, art.height) for art in arts] == [
        ("tile_aspect_16x9", 3840, 2160),
        ("tile_aspect_1x1", 1920, 1920),
    ]


def test_now_playing_skips_unusable_entries(fake_sxm):
    # entries without an id or a readable time cannot be placed on the
    # timeline, and art without a url or (for image server keys) a size
    # cannot be fetched; both are left out instead of breaking the rest
    fake_sxm.live_update = {
        "episodes": [
            {"name": "No id", "startTimestamp": "2026-12-17T00:00:00Z"},
            {"id": "episode-1", "name": "No start"},
            {
                "id": "episode-2",
                "name": "Kept",
                "startTimestamp": "2026-12-17T00:00:00Z",
                "duration": 3600000,
            },
        ],
        "items": [
            {"id": "cut-1", "name": "No time"},
            {"id": "cut-2", "name": "Bad time", "timestamp": "yesterday"},
            {"name": "No id", "timestamp": "2026-12-17T00:40:00Z"},
            {
                "id": "cut-3",
                "name": "Kept",
                # no offset reads as UTC
                "timestamp": "2026-12-17T00:41:00",
                "cutFlags": ["NAVIGABLE", "SONG"],
                "images": {
                    "tile": {
                        "aspect_1x1": {"preferredImage": {"url": "live/aa/key.jpeg"}},
                        "aspect_2x1": {"preferredImage": {"width": 10, "height": 5}},
                        "aspect_4x3": {
                            "preferredImage": None,
                            "defaultImage": {
                                "width": 400,
                                "height": 300,
                                "url": "https://images.test/full.jpeg",
                            },
                        },
                        "aspect_16x9": None,
                    }
                },
            },
        ],
    }

    async def scenario():
        client = make_async_client(fake_sxm)
        octane = await client.get_channel("octane")
        data = await client.get_now_playing(octane)
        await client.close_session()
        return data

    live = XMLiveChannel.from_dict(run(scenario())["moduleList"]["modules"][0])

    assert [marker.guid for marker in live.episode_markers] == ["episode-2"]
    # an episode without a show name goes by its own
    assert live.episode_markers[0].episode.show.long_title == "Kept"
    assert [marker.guid for marker in live.cut_markers] == ["cut-3"]
    cut = live.cut_markers[0]
    assert cut.time == datetime(2026, 12, 17, 0, 41, tzinfo=timezone.utc)
    assert cut.cut.artists == []
    assert isinstance(cut.cut, XMSong)
    assert cut.cut.album is not None
    assert [art.url for art in cut.cut.album.arts] == ["https://images.test/full.jpeg"]


def test_now_playing_falls_back_to_lookaround(fake_sxm):
    # play-by-play and some talk channels have an empty timeline; the cut
    # on air then comes from the public lookAround feed
    fake_sxm.live_update = {"episodes": [], "items": []}
    fake_sxm.lookaround_channels = {
        OCTANE_GUID: {
            "cuts": [
                {"name": "No time", "isAd": False},
                {
                    "name": "Seeing Double",
                    "artistName": "Heartline",
                    "validFrom": "2026-12-17T00:32:50.580Z",
                    "isAd": False,
                },
            ],
            "shows": [],
        }
    }

    async def scenario():
        client = make_async_client(fake_sxm)
        octane = await client.get_channel("octane")
        data = await client.get_now_playing(octane)
        await client.close_session()
        return data

    live = XMLiveChannel.from_dict(run(scenario())["moduleList"]["modules"][0])

    assert live.episode_markers == []
    assert len(live.cut_markers) == 1
    cut = live.cut_markers[0]
    assert cut.guid.startswith(OCTANE_GUID)
    assert cut.time == datetime(2026, 12, 17, 0, 32, 50, 580000, tzinfo=timezone.utc)
    # the feed does not say how long a cut runs
    assert cut.duration == timedelta(0)
    assert cut.cut.title == "Seeing Double"
    assert [artist.name for artist in cut.cut.artists] == ["Heartline"]
    assert any(url.endswith(f"{LOOKAROUND_PATH}?delta=") for url in fake_sxm.urls)


def test_now_playing_unavailable(fake_sxm):
    # no timeline and nothing in the lookAround feed leaves nothing to
    # report, whether SXM errors out, answers with something unexpected
    # or just has no data for the channel
    async def scenario():
        client = make_async_client(fake_sxm)
        octane = await client.get_channel("octane")

        fake_sxm.live_update_statuses = [500, 404]
        server_error = await client.get_now_playing(octane)
        not_found = await client.get_now_playing(octane)

        fake_sxm.live_update = ["unexpected", "payload"]
        malformed = await client.get_now_playing(octane)

        fake_sxm.live_update = {"episodes": [], "items": []}
        fake_sxm.error_paths.add(LOOKAROUND_PATH)
        feed_outage = await client.get_now_playing(octane)

        fake_sxm.error_paths.clear()
        fake_sxm.raw_bodies = {LOOKAROUND_PATH: b"<html>502 Bad Gateway</html>"}
        feed_malformed = await client.get_now_playing(octane)

        fake_sxm.unreachable = {LOOKAROUND_HOST}
        feed_unreachable = await client.get_now_playing(octane)
        await client.close_session()
        return (
            server_error,
            not_found,
            malformed,
            feed_outage,
            feed_malformed,
            feed_unreachable,
        )

    assert run(scenario()) == (None,) * 6


def test_now_playing_xtra_channel(fake_sxm, xtra_channels_response):
    # XTRA channels play clips off a queue and have no live timeline
    fake_sxm.xtra_channels = xtra_channels_response

    async def scenario():
        client = make_async_client(fake_sxm)
        nitro = await client.get_channel("nitro")
        data = await client.get_now_playing(nitro)
        await client.close_session()
        return data

    assert run(scenario()) is None
    assert fake_sxm.count(EDGE_LIVE_UPDATE_PATH) == 0


def test_playlist_stream(fake_sxm):
    update_handler = MagicMock()

    async def scenario():
        client = make_async_client(fake_sxm, update_handler=update_handler)
        await client.authenticate()

        playlist = await client.get_playlist("octane")
        again = await client.get_playlist("octane")
        await client.close_session()

        return playlist, again

    playlist, again = run(scenario())

    assert playlist is not None
    # SXM's playlist holds a long rewind window; only its newest 30
    # segments are served, under paths and a key uri the proxy routes, and
    # the first one is dated since the line SXM dated got trimmed
    assert playlist.split("\n")[:8] == [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        "#EXT-X-TARGETDURATION:10",
        "#EXT-X-MEDIA-SEQUENCE:80010",
        f'#EXT-X-KEY:METHOD=AES-128,URI="/key/{PRIMARY_KEY_ID}",IV={PRIMARY_IV}',
        "#EXT-X-PROGRAM-DATE-TIME:2021-07-15T01:01:37.500Z",
        "#EXTINF:9.75,",
        f"live/{OCTANE_GUID}/primary/2021196/01/00080010.aac",
    ]
    segments = segment_paths(playlist)
    assert len(segments) == 30
    assert segments[-1] == f"live/{OCTANE_GUID}/primary/2021196/01/00080039.aac"
    assert playlist.count("#EXT-X-KEY") == 1
    assert playlist.count("#EXT-X-PROGRAM-DATE-TIME") == 1
    assert again == playlist

    # the channel is tuned once, the way the web player tunes it, and the
    # master playlist is only read once too
    assert fake_sxm.tune_requests == [
        {
            "id": OCTANE_GUID,
            "type": "channel-linear",
            "manifestVariant": "WEB",
            "trackResumeSupported": False,
            "hlsVersion": "V3",
            "mtcVersion": "V2",
        }
    ]
    assert fake_sxm.count("/v1/sig-0001/octane/enc/mv_long.m3u8") == 1
    assert fake_sxm.count("/v1/sig-0001/octane/enc/256k/256k_slide_long.m3u8") == 2

    # the live channel data that rides along with the tune flows to the
    # registered update handler without another request
    update_handler.assert_called_once()
    assert (
        update_handler.call_args.args[0]["moduleResponse"]["liveChannelData"][
            "channelId"
        ]
        == "octane"
    )
    assert fake_sxm.count(EDGE_LIVE_UPDATE_PATH) == 0


def test_playlist_follows_live_edge(fake_sxm):
    # each call reads SXM's playlist again, so the served window moves
    # along with the broadcast
    async def scenario():
        client = make_async_client(fake_sxm)
        first = await client.get_playlist("octane")
        fake_sxm.live_sequence += 3
        second = await client.get_playlist("octane")
        await client.close_session()
        return first, second

    first, second = run(scenario())

    assert "#EXT-X-MEDIA-SEQUENCE:80010" in first
    assert "#EXT-X-MEDIA-SEQUENCE:80013" in second
    assert "#EXT-X-PROGRAM-DATE-TIME:2021-07-15T01:02:06.750Z" in second
    assert segment_paths(second)[:27] == segment_paths(first)[3:]
    assert fake_sxm.count(EDGE_TUNE_PATH) == 1


def test_playlist_follows_stream_quality(fake_sxm):
    async def scenario(quality):
        client = attach_fake(
            SXMClientAsync("user", "password", quality=quality, user_agent=TEST_UA),
            fake_sxm,
        )
        playlist = await client.get_playlist("octane")
        await client.close_session()
        return playlist

    for quality in (
        QualitySize.LARGE_256k,
        QualitySize.MEDIUM_128k,
        QualitySize.SMALL_64k,
    ):
        assert run(scenario(quality)) is not None

    # each client read the one rendition matching its quality
    playlists = [
        url.rsplit("/", 1)[1]
        for url in fake_sxm.urls
        if url.endswith("_slide_long.m3u8")
    ]
    assert playlists == [
        "256k_slide_long.m3u8",
        "128k_slide_long.m3u8",
        "64k_slide_long.m3u8",
    ]


def test_playlist_falls_back_to_first_variant(fake_sxm):
    # a master playlist without the configured quality still plays: the
    # first variant it lists is used, resolved against the master
    # playlist's own directory
    fake_sxm.master_playlist = (
        b"#EXTM3U\n"
        b"#EXT-X-STREAM-INF:BANDWIDTH=96000\n"
        b"96k/96k_slide_long.m3u8\n"
        b"#EXT-X-STREAM-INF:BANDWIDTH=48000\n"
        b"48k/48k_slide_long.m3u8\n"
    )

    async def scenario():
        client = make_async_client(fake_sxm)
        playlist = await client.get_playlist("octane")
        await client.close_session()
        return playlist

    assert run(scenario()) is not None
    assert fake_sxm.count("/v1/sig-0001/octane/enc/96k/96k_slide_long.m3u8") == 1
    assert not any("48k" in url for url in fake_sxm.urls)


def test_playlist_absolute_variant_url(fake_sxm):
    # an absolute variant entry is fetched as-is, query string included,
    # and its segments resolve next to it without the query getting in
    # the way
    fake_sxm.master_playlist = (
        b"#EXTM3U\nhttps://other-cdn.test/hls/octane/256k.m3u8?token=a/b\n"
    )

    async def scenario():
        client = make_async_client(fake_sxm)
        playlist = await client.get_playlist("octane")
        segment = await client.get_segment(segment_paths(playlist)[-1])
        await client.close_session()
        return playlist, segment

    playlist, segment = run(scenario())

    assert segment_paths(playlist)[-1] == (
        f"live/{OCTANE_GUID}/primary/2021196/01/00080039.aac"
    )
    assert segment == SEGMENT_BODY
    assert "https://other-cdn.test/hls/octane/256k.m3u8?token=a/b" in fake_sxm.urls
    assert "https://other-cdn.test/hls/octane/2021196/01/00080039.aac" in fake_sxm.urls


def test_playlist_shorter_than_window(fake_sxm):
    # a playlist with fewer segments than the served window passes through
    # whole, and nothing is made up for lines SXM left out
    fake_sxm.segment_playlist = (
        b"#EXTM3U\n"
        b"#EXT-X-TARGETDURATION:10\n"
        b"#EXT-X-MEDIA-SEQUENCE:7\n"
        b"#EXTINF:10,\n"
        b"a.aac\n"
        b"#EXTINF:10,\n"
        b"https://other-cdn.test/b.aac\n"
    )

    async def scenario():
        client = make_async_client(fake_sxm)
        playlist = await client.get_playlist("octane")
        await client.close_session()
        return playlist

    # a segment SXM points at by full url is left for the player to fetch
    assert run(scenario()).split("\n") == [
        "#EXTM3U",
        "#EXT-X-TARGETDURATION:10",
        "#EXT-X-MEDIA-SEQUENCE:7",
        "#EXTINF:10,",
        f"live/{OCTANE_GUID}/primary/a.aac",
        "#EXTINF:10,",
        "https://other-cdn.test/b.aac",
    ]


def test_playlist_window_keeps_keys_and_discontinuities(fake_sxm):
    # trimming must not lose what the dropped lines said about the kept
    # segments: the key in effect and the discontinuities gone by
    upstream = [
        "#EXTM3U",
        "#EXT-X-TARGETDURATION:10",
        "#EXT-X-MEDIA-SEQUENCE:100",
        "#EXT-X-DISCONTINUITY-SEQUENCE:5",
        f'#EXT-X-KEY:METHOD=AES-128,URI="{EDGE_KEY_URL}{PRIMARY_KEY_ID}"',
    ]
    for index in range(34):
        if index == 2:
            upstream.append("#EXT-X-DISCONTINUITY")
            upstream.append(
                f'#EXT-X-KEY:METHOD=AES-128,URI="{EDGE_KEY_URL}{XTRA_KEY_ID}"'
            )
        if index == 20:
            upstream.append("#EXT-X-DISCONTINUITY")
            upstream.append(
                f'#EXT-X-KEY:METHOD=AES-128,URI="{EDGE_KEY_URL}{PRIMARY_KEY_ID}"'
            )
        upstream.append("#EXTINF:10,")
        upstream.append(f"{index}.aac")
    upstream.append("#EXT-X-ENDLIST")
    fake_sxm.segment_playlist = "\n".join(upstream).encode()

    async def scenario():
        client = make_async_client(fake_sxm)
        playlist = await client.get_playlist("octane")
        await client.close_session()
        return playlist

    lines = run(scenario()).split("\n")
    prefix = f"live/{OCTANE_GUID}/primary"

    # the four oldest segments went, one discontinuity among them, and the
    # second key was already in effect for the first one kept
    assert lines[:7] == [
        "#EXTM3U",
        "#EXT-X-TARGETDURATION:10",
        "#EXT-X-MEDIA-SEQUENCE:104",
        "#EXT-X-DISCONTINUITY-SEQUENCE:6",
        f'#EXT-X-KEY:METHOD=AES-128,URI="/key/{XTRA_KEY_ID}"',
        "#EXTINF:10,",
        f"{prefix}/4.aac",
    ]
    # the later switch back stays where it happens
    switch = lines.index(f"{prefix}/19.aac")
    assert lines[switch + 1 : switch + 5] == [
        f'#EXT-X-KEY:METHOD=AES-128,URI="/key/{PRIMARY_KEY_ID}"',
        "#EXT-X-DISCONTINUITY",
        "#EXTINF:10,",
        f"{prefix}/20.aac",
    ]
    assert sum(line.startswith("#EXT-X-KEY") for line in lines) == 2
    assert lines[-2:] == [f"{prefix}/33.aac", "#EXT-X-ENDLIST"]


def test_playlist_unusable_bodies(fake_sxm):
    # a 200 that is not a playlist with segments leaves nothing to serve:
    # a gateway error page, an empty playlist, a garbled sequence number
    async def scenario(body):
        fake_sxm.segment_playlist = body
        client = make_async_client(fake_sxm)
        playlist = await client.get_playlist("octane")
        await client.close_session()
        return playlist

    for body in (
        b"<html>502 Bad Gateway</html>",
        b"#EXTM3U\n#EXT-X-TARGETDURATION:10\n",
        b"#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:x\n#EXTINF:10,\na.aac\n",
    ):
        assert run(scenario(body)) is None


def test_playlist_unknown_channel(fake_sxm):
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        return await client.get_playlist("bogus")

    assert run(scenario()) is None
    assert fake_sxm.count(EDGE_TUNE_PATH) == 0


def test_playlist_tune_server_error(fake_sxm):
    fake_sxm.error_paths.add(EDGE_TUNE_PATH)

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        return await client.get_playlist("octane")

    assert run(scenario()) is None


def test_playlist_unusable_tune_responses(fake_sxm):
    # a gateway error page served with a 200, or a tune response without
    # stream urls, degrades to a missing playlist instead of a crash
    async def scenario(body):
        fake_sxm.raw_bodies = {EDGE_TUNE_PATH: body}
        client = make_async_client(fake_sxm)
        playlist = await client.get_playlist("octane")
        await client.close_session()
        return playlist

    for body in (
        b"<html>502 Bad Gateway</html>",
        b'["unexpected", "payload"]',
        b'{"unexpected": "payload"}',
        b'{"streams": []}',
        b'{"streams": [{"urls": [{"name": "primary", "isPrimary": true}]}]}',
    ):
        assert run(scenario(body)) is None


def test_playlist_not_entitled(fake_sxm):
    # SXM answers 403 for a channel the account's plan does not include;
    # that is not a session problem, so nothing logs in again over it
    fake_sxm.tune_statuses = [403, 403]

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        first = await client.get_playlist("octane")
        second = await client.get_playlist("octane")
        await client.close_session()
        return first, second

    assert run(scenario()) == (None, None)
    assert fake_sxm.count(EDGE_TUNE_PATH) == 2
    assert fake_sxm.count(EDGE_DEVICE_PATH) == 1


def test_playlist_recovers_from_expired_session(fake_sxm):
    # SXM can drop a session token ahead of its expiry; the 401 triggers a
    # new login and the tune goes through on the next attempt
    fake_sxm.tune_statuses = [401]

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        playlist = await client.get_playlist("octane")
        await client.close_session()
        return playlist

    assert len(segment_paths(run(scenario()))) == 30
    assert fake_sxm.count(EDGE_TUNE_PATH) == 2
    assert fake_sxm.count(EDGE_DEVICE_PATH) == 2


def test_playlist_gives_up_after_repeat_expiry(fake_sxm):
    # if the session keeps getting refused, the client stops retrying
    # instead of looping forever
    fake_sxm.tune_statuses = [401] * 6

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        playlist = await client.get_playlist("octane")
        await client.close_session()
        return playlist

    assert run(scenario()) is None
    assert fake_sxm.count(EDGE_TUNE_PATH) == 3


def test_playlist_master_unavailable(fake_sxm):
    # both streams' master playlists failing leaves no playlist to fetch
    fake_sxm.stream_statuses = {"primary": 500, "secondary": 500}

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


def test_playlist_variant_server_error(fake_sxm):
    # the masters answer but neither stream's segment playlist does
    fake_sxm.playlist_statuses = [200, 500, 200, 500]

    async def scenario():
        client = make_async_client(fake_sxm)
        return await client.get_playlist("octane")

    assert run(scenario()) is None


def test_playlist_transport_error(fake_sxm):
    # an unreachable streaming CDN must degrade to a missing playlist,
    # not an exception
    fake_sxm.unreachable = {LIVE_HOST}

    async def scenario():
        client = make_async_client(fake_sxm)
        return await client.get_playlist("octane")

    assert run(scenario()) is None


def test_playlist_fails_over_to_secondary_stream(fake_sxm):
    # the primary stream failing cuts over to the secondary one without
    # killing playback
    fake_sxm.stream_statuses = {"primary": 500}

    async def scenario():
        client = make_async_client(fake_sxm)
        playlist = await client.get_playlist("octane")
        segment = await client.get_segment(segment_paths(playlist)[-1])
        await client.get_playlist("octane")
        await client.close_session()
        return client, playlist, segment

    client, playlist, segment = run(scenario())

    # the secondary stream's playlist comes in an older layout: every
    # segment dated, and no IV on the key line, which makes each
    # segment's media sequence number its IV
    assert playlist.split("\n")[:9] == [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        "#EXT-X-TARGETDURATION:10",
        "#EXT-X-ALLOW-CACHE:NO",
        "#EXT-X-MEDIA-SEQUENCE:80010",
        f'#EXT-X-KEY:METHOD=AES-128,URI="/key/{SECONDARY_KEY_ID}"',
        "#EXT-X-PROGRAM-DATE-TIME:2021-07-15T01:01:37.500+00:00",
        "#EXTINF:9.75,",
        f"live/{OCTANE_GUID}/secondary/octane_256k_1_00080010_v3.aac",
    ]
    assert len(segment_paths(playlist)) == 30
    assert playlist.count("#EXT-X-PROGRAM-DATE-TIME") == 30
    assert segment == SEGMENT_BODY
    assert (
        f"{LIVE_URL}/v1/sig-0001/sec-1/AAC_Data/octane/HLS_octane_256k_v3"
        "/octane_256k_1_00080039_v3.aac"
    ) in fake_sxm.urls

    # the working stream took over, so the dead one is not tried again
    assert client.primary is False
    assert fake_sxm.count("/v1/sig-0001/octane/enc/mv_long.m3u8") == 1


def test_set_primary_switches_streams(fake_sxm):
    async def scenario():
        client = make_async_client(fake_sxm)
        primary = await client.get_playlist("octane")

        client.set_primary(False)
        secondary = await client.get_playlist("octane")

        client.set_primary(True)
        back = await client.get_playlist("octane")
        await client.close_session()
        return client, primary, secondary, back

    client, primary, secondary, back = run(scenario())

    assert client.primary is True
    assert f"live/{OCTANE_GUID}/primary/" in primary
    assert f"live/{OCTANE_GUID}/secondary/" in secondary
    assert f'URI="/key/{SECONDARY_KEY_ID}"' in secondary
    assert back == primary
    # switching streams does not tune the channel again
    assert fake_sxm.count(EDGE_TUNE_PATH) == 1


def test_stale_playlist_served_when_refresh_fails(fake_sxm):
    # an outage mid-stream degrades to the last playlist served instead
    # of erroring, and playback picks up where the broadcast is afterwards
    async def scenario():
        client = make_async_client(fake_sxm)
        fresh = await client.get_playlist("octane")

        fake_sxm.stream_statuses = {"primary": 500, "secondary": 500}
        outage = await client.get_playlist("octane")

        fake_sxm.stream_statuses = {}
        fake_sxm.unreachable = {LIVE_HOST}
        unreachable = await client.get_playlist("octane")

        fake_sxm.unreachable = set()
        fake_sxm.live_sequence += 1
        recovered = await client.get_playlist("octane")
        await client.close_session()
        return client, fresh, outage, unreachable, recovered

    client, fresh, outage, unreachable, recovered = run(scenario())

    assert outage == fresh
    assert unreachable == fresh
    assert "#EXT-X-MEDIA-SEQUENCE:80011" in recovered
    assert client.primary is True


def test_set_primary_drops_buffered_playlists(fake_sxm):
    # switching streams by hand throws the buffered playlists away, so an
    # outage right after has nothing stale to fall back on
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.get_playlist("octane")

        fake_sxm.stream_statuses = {"primary": 500, "secondary": 500}
        client.set_primary(False)
        return await client.get_playlist("octane")

    assert run(scenario()) is None


def test_playlist_use_cache_false_tunes_again(fake_sxm):
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.get_playlist("octane")
        playlist = await client.get_playlist("octane", use_cache=False)
        await client.close_session()
        return playlist

    assert len(segment_paths(run(scenario()))) == 30
    assert fake_sxm.count(EDGE_TUNE_PATH) == 2
    assert fake_sxm.count("/v1/sig-0002/octane/enc/256k/256k_slide_long.m3u8") == 1


def test_playlist_survives_failed_retune(fake_sxm):
    # a tune that fails while the stream urls in hand still work does not
    # interrupt playback
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.get_playlist("octane")

        fake_sxm.error_paths.add(EDGE_TUNE_PATH)
        playlist = await client.get_playlist("octane", use_cache=False)
        await client.close_session()
        return playlist

    assert len(segment_paths(run(scenario()))) == 30
    assert fake_sxm.count("/v1/sig-0001/octane/enc/256k/256k_slide_long.m3u8") == 2


def test_playlist_retunes_before_stream_urls_lapse(fake_sxm, clock):
    fake_sxm.stream_lifetime = 3600

    async def scenario():
        client = make_async_client(fake_sxm)
        playlist = await client.get_playlist("octane")

        # well inside the urls' lifetime nothing is tuned again
        clock.elapsed += 3400
        await client.get_playlist("octane")
        tunes_midway = fake_sxm.count(EDGE_TUNE_PATH)

        # a couple of minutes ahead of the expiry the channel is
        clock.elapsed += 100
        await client.get_playlist("octane")
        segment = await client.get_segment(segment_paths(playlist)[-1])
        await client.close_session()
        return tunes_midway, segment

    tunes_midway, segment = run(scenario())

    assert tunes_midway == 1
    assert fake_sxm.count(EDGE_TUNE_PATH) == 2
    # segment paths outlive the urls they were first served with
    assert segment == SEGMENT_BODY
    assert [url for url in fake_sxm.urls if url.endswith(".aac")] == [
        f"{LIVE_URL}/v1/sig-0002/octane/enc/256k/2021196/01/00080039.aac"
    ]


def test_playlist_retunes_when_stream_urls_are_pulled(fake_sxm, clock):
    # SXM can stop honoring stream urls ahead of their expiry: the last
    # playlist covers for it at first, and the channel is tuned again
    # once the last tune is half a minute back
    async def scenario():
        client = make_async_client(fake_sxm)
        first = await client.get_playlist("octane")

        fake_sxm.lapsed_signatures.add("sig-0001")
        clock.elapsed += 29
        covered = await client.get_playlist("octane")
        tunes_while_covered = fake_sxm.count(EDGE_TUNE_PATH)

        clock.elapsed += 1
        fake_sxm.live_sequence += 4
        recovered = await client.get_playlist("octane")
        await client.close_session()
        return first, covered, tunes_while_covered, recovered

    first, covered, tunes_while_covered, recovered = run(scenario())

    assert covered == first
    assert tunes_while_covered == 1
    assert "#EXT-X-MEDIA-SEQUENCE:80014" in recovered
    assert fake_sxm.count(EDGE_TUNE_PATH) == 2


def test_update_handler_follows_update_interval(fake_sxm, clock):
    update_handler = MagicMock()

    async def scenario():
        client = make_async_client(fake_sxm, update_handler=update_handler)
        await client.get_playlist("octane")
        renewed = client.last_renew

        # inside the interval a playlist brings no new live channel data
        clock.elapsed += client.update_interval
        await client.get_playlist("octane")
        calls_inside_interval = update_handler.call_count

        clock.elapsed += 1
        await client.get_playlist("octane")
        await client.close_session()
        return client, renewed, calls_inside_interval

    client, renewed, calls_inside_interval = run(scenario())

    assert calls_inside_interval == 1
    assert update_handler.call_count == 2
    assert client.last_renew == renewed + client.update_interval + 1
    # the tune brought the first update along; the second one was asked for
    assert fake_sxm.count(EDGE_LIVE_UPDATE_PATH) == 1
    assert (
        update_handler.call_args.args[0]["moduleResponse"]["liveChannelData"][
            "channelId"
        ]
        == "octane"
    )


def test_update_handler_fed_on_every_playlist_reload(fake_sxm, clock):
    # players reload a live playlist once per segment, about every 10
    # seconds, and a song is only a few minutes long
    update_handler = MagicMock()

    async def scenario():
        client = make_async_client(fake_sxm, update_handler=update_handler)
        for _ in range(4):
            await client.get_playlist("octane")
            clock.elapsed += 9.75
        await client.close_session()

    run(scenario())

    assert update_handler.call_count == 4
    # the tune brought the first update along
    assert fake_sxm.count(EDGE_LIVE_UPDATE_PATH) == 3


def test_playlists_skip_live_data_without_update_handler(fake_sxm, clock):
    # nobody is listening for live channel data, so none is fetched
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.get_playlist("octane")
        clock.elapsed += 600
        await client.get_playlist("octane")
        await client.close_session()
        return client

    client = run(scenario())

    assert client.last_renew is not None
    assert fake_sxm.count(EDGE_LIVE_UPDATE_PATH) == 0
    assert fake_sxm.count(LOOKAROUND_PATH) == 0


def test_get_segment(fake_sxm):
    async def scenario():
        client = make_async_client(fake_sxm)
        playlist = await client.get_playlist("octane")
        segment = await client.get_segment(segment_paths(playlist)[0])
        await client.close_session()
        return segment

    assert run(scenario()) == SEGMENT_BODY
    # the segment sits next to the playlist it was listed in
    assert (
        f"{LIVE_URL}/v1/sig-0001/octane/enc/256k/2021196/01/00080010.aac"
        in fake_sxm.urls
    )


def test_segment_unknown_paths(fake_sxm):
    # only paths out of a playlist the client served resolve to a segment
    async def scenario():
        client = make_async_client(fake_sxm)
        await client.get_playlist("octane")

        segments = [
            await client.get_segment(path)
            for path in (
                "AAC_Data/octane/0001.aac",
                "live/0001.aac",
                "live/not-a-channel/primary/0001.aac",
                f"live/{OCTANE_GUID}/tertiary/0001.aac",
                # the secondary stream was never read
                f"live/{OCTANE_GUID}/secondary/0001.aac",
                "xtra/0001.aac",
                "xtra/not-a-clip/0001.aac",
            )
        ]
        await client.close_session()
        return segments

    assert run(scenario()) == [None] * 7
    assert not any(url.endswith(".aac") for url in fake_sxm.urls)


def test_segment_unavailable(fake_sxm):
    # a CDN hiccup on a segment returns nothing rather than raising, so
    # callers can skip the bad segment
    fake_sxm.segment_status = 500

    async def scenario():
        client = make_async_client(fake_sxm)
        playlist = await client.get_playlist("octane")
        segment = await client.get_segment(segment_paths(playlist)[0])
        await client.close_session()
        return segment

    assert run(scenario()) is None


def test_segment_unreachable_retries(fake_sxm, monkeypatch):
    # a dropped connection is tried again before it is given up on, so a
    # blip on the CDN does not cost the player a segment
    sleeps = []

    async def record_sleep(delay):
        sleeps.append(float(delay))

    # tenacity attaches the retry controller as a dynamic `.retry` attribute
    retrying = SXMClientAsync.get_segment.retry  # type: ignore[ty:missing-attribute]
    monkeypatch.setattr(retrying, "sleep", record_sleep)

    async def scenario():
        client = make_async_client(fake_sxm)
        playlist = await client.get_playlist("octane")
        path = segment_paths(playlist)[0]

        fake_sxm.unreachable = {LIVE_HOST}
        try:
            await client.get_segment(path)
            raised = False
        except RetryError:
            raised = True

        fake_sxm.unreachable = set()
        segment = await client.get_segment(path)
        await client.close_session()
        return raised, segment

    assert run(scenario()) == (True, SEGMENT_BODY)
    assert sleeps == [1.0] * 4
    # five attempts while the CDN was down, then the one that got through
    assert sum(url.endswith(".aac") for url in fake_sxm.urls) == 6


def test_segment_refused_raises_and_retunes(fake_sxm, clock, monkeypatch):
    # a refused segment means the stream urls lapsed: it raises once the
    # retries run out, and the channel's next playlist tunes it again
    sleeps = []

    async def record_sleep(delay):
        sleeps.append(float(delay))

    # tenacity attaches the retry controller as a dynamic `.retry` attribute
    retrying = SXMClientAsync.get_segment.retry  # type: ignore[ty:missing-attribute]
    monkeypatch.setattr(retrying, "sleep", record_sleep)

    async def scenario():
        client = make_async_client(fake_sxm)
        playlist = await client.get_playlist("octane")
        path = segment_paths(playlist)[-1]

        fake_sxm.segment_status = 403
        try:
            await client.get_segment(path)
            raised = False
        except RetryError:
            raised = True

        fake_sxm.segment_status = 200
        clock.elapsed += 30
        await client.get_playlist("octane")
        segment = await client.get_segment(path)
        await client.close_session()
        return raised, segment

    assert run(scenario()) == (True, SEGMENT_BODY)
    assert sleeps == [1.0] * 4
    assert fake_sxm.count(EDGE_TUNE_PATH) == 2
    assert fake_sxm.urls[-1].startswith(f"{LIVE_URL}/v1/sig-0002/")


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

    channels = client.channels
    assert len(channels) == 363
    assert client.get_channel("octane").pretty_name == "#37 Octane"
    assert client.favorite_channels == {}
    assert client.get_channel("bogus") is None

    playlist = client.get_playlist("octane")
    assert len(segment_paths(playlist)) == 30
    assert client.get_segment(segment_paths(playlist)[0]) == SEGMENT_BODY
    assert client.get_playback_key(PRIMARY_KEY_ID) == bytes(range(16))

    octane = client.get_channel("octane")
    assert client.get_now_playing(octane)["messages"][0]["code"] == 100

    # the raw accessor form stays available alongside the parsed view
    assert len(client.get_channels()) == 363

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


def test_playlist_retries_transient_errors(fake_sxm, xtra_channels_response):
    # one transient upstream blip should not surface to the caller
    fake_sxm.xtra_channels = xtra_channels_response
    fake_sxm.clip_failures = 1

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()
        playlist = await client.get_playlist("nitro")
        await client.close()
        return playlist

    playlist = run(scenario())

    # the clip that hit the blip is skipped and the next one plays
    assert "xtra/clip-0001/" in playlist


def test_playlist_gives_up_quickly_on_dead_upstream(
    fake_sxm, xtra_channels_response, monkeypatch
):
    # a dead upstream must exhaust quickly (~4s), not hang for ~25s
    fake_sxm.xtra_channels = xtra_channels_response
    fake_sxm.clip_failures = 100
    sleeps = []

    async def record_sleep(delay):
        sleeps.append(float(delay))

    # tenacity attaches the retry controller as a dynamic `.retry` attribute
    retrying = SXMClientAsync.get_playlist.retry  # type: ignore[ty:missing-attribute]
    monkeypatch.setattr(retrying, "sleep", record_sleep)

    async def scenario():
        client = make_async_client(fake_sxm)
        await client.authenticate()

        try:
            await client.get_playlist("nitro")
            raised = False
        except RetryError:
            raised = True
        await client.close()
        return raised

    assert run(scenario()) is True
    # five attempts with exponential backoff (0.25s doubling to a 2s cap)
    assert fake_sxm.clip_failures == 95
    assert sleeps == [0.25, 0.5, 1.0, 2.0]
    assert sum(sleeps) < 5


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
    assert client.update_interval == 5
    assert client.last_renew is None
    assert client.primary is True

    client.set_primary(False)
    assert client.primary is False
    client.set_primary(True)
    assert client.primary is True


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
        await client.get_channels()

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
        await client.get_channels()

        for _ in range(100):
            if client._metronome_task is not None:
                break
            await asyncio.sleep(0)

        old_task = client._metronome_task
        old_task.cancel()
        with contextlib.suppress(CancelledError):
            await old_task

        # any later API call notices the dead task and restarts it
        await client.get_channels()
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
