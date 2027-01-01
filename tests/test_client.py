"""
End-to-end tests for the public SXM clients against a fake SXM server.

The fake server serves the same response shapes as the SXM edge-gateway
API (sessions, the unified channel catalog, linear and XTRA playback,
live metadata) and its stream CDN from the sample fixtures in
`tests/sample_data`, so every flow below runs the real client code fully
offline and only through the public API.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import email.utils
import json
import threading
import time as _time
from asyncio.exceptions import CancelledError
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    TypeVar,
    override,
)
from unittest.mock import MagicMock, patch

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from tenacity import RetryError

from sxm import (
    ChannelSort,
    ChannelType,
    MusicChannelType,
    QualitySize,
    SegmentRetrievalException,
    SXMClient,
    SXMClientAsync,
    XMLiveChannel,
    XMSong,
)
from sxm.api.catalog import (
    BROWSE_ALL_CHANNELS_CONTAINER_ID,
    BROWSE_ALL_CHANNELS_PAGE_ID,
    BROWSE_ALL_CHANNELS_SET_ID,
)
from sxm.api.client import _SyncLoop
from sxm.api.credentials import Credentials
from sxm.api.episode import EpisodePlaybackState
from sxm.api.hls import parse_stream_playlist
from sxm.api.linear import LinearPlaybackState
from sxm.api.session import FALLBACK_UA, SXMSession
from sxm.api.xtra import XtraPlaybackState
from sxm.models import EDGE_IMAGE_BASE, XMChannel

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Coroutine, Iterable

# Captured before any attach_fake() call: attach_fake replaces
# Credentials.load with a per-client stub, so restoring from a later
# __dict__ lookup would re-capture a leaked stub.
_REAL_LOAD = Credentials.__dict__["load"]


@pytest.fixture(name="restore_real_load", autouse=True)
def restore_real_load_fixture() -> Iterable[None]:
    """Restore the real Credentials.load after each test."""
    yield
    Credentials.load = _REAL_LOAD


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
EDGE_REFRESH_PATH = "/session/v1/sonos/sessions/refresh"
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
NITRO_GUID = "0e96d823-844f-3ab7-fdd7-5d74de02e8a7"
OCTANE_TOP_HITS_GUID = "54bb62a4-c098-0866-12db-bb2f4e149a3d"
# the sample catalog lists its linear channels first, then the XTRA ones,
# and the fake server hands it out three channels to a page
LINEAR_CHANNELS = 5
ALL_CHANNELS = 7
CATALOG_PAGES = 3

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
LIVE_START = datetime(2021, 7, 15, 1, tzinfo=UTC).timestamp()
SEGMENT_BODY = b"segment-bytes"


def edge_time(timestamp: float, zulu: bool = True) -> str:
    # the millisecond ISO time SXM stamps its payloads and playlists with
    """Format a timestamp as an edge-gateway time string."""
    stamp = datetime.fromtimestamp(timestamp, tz=UTC).isoformat(timespec="milliseconds")
    return stamp.replace("+00:00", "Z") if zulu else stamp


def encrypted_adts(frames: int, index: int) -> bytes:
    # an XTRA clip segment: 44.1 kHz stereo ADTS frames, AES-128-CBC
    # encrypted with the fake server's key and the segment index as the IV
    """Build an encrypted ADTS frame payload."""
    frame = bytes([0xFF, 0xF1, 0x50, 0x80, 0x02, 0x1F, 0xFC]) + bytes(9)
    plain = frame * frames
    pad = 16 - len(plain) % 16
    encryptor = Cipher(
        algorithms.AES(bytes(range(16))), modes.CBC(index.to_bytes(16, "big"))
    ).encryptor()
    return encryptor.update(plain + bytes([pad]) * pad) + encryptor.finalize()


def segment_paths(playlist: str | None) -> list[str]:
    """Extract segment paths from a playlist."""
    assert playlist is not None
    return [line for line in playlist.split("\n") if line.endswith(".aac")]


def slugs(channels: Iterable[dict[str, Any]]) -> list[str]:
    """Extract channel slugs from a catalog page."""
    return [channel["entity"]["texts"]["slug"]["default"] for channel in channels]


def is_xtra(channel: dict[str, Any]) -> bool:
    """Report whether a channel entry is an XTRA channel."""
    return bool(channel["entity"]["type"] == "channel-xtra")


# the modules of the package that read the clock
CLOCK_MODULES = [
    "sxm.api.client",
    "sxm.api.linear",
    "sxm.api.now_playing",
    "sxm.api.session",
    "sxm.utils",
    "sxm.api.xtra",
]


class FakeClock:
    """Hand-driven stand-in for the `time` module the package reads."""

    def __init__(self) -> None:
        self.elapsed = 0.0
        self._start = _time.time()

    def monotonic(self) -> float:
        """Return the current fake monotonic time."""
        return 1000.0 + self.elapsed

    def time(self) -> float:
        """Return the current fake wall-clock time."""
        return self._start + self.elapsed


class FakeSXM:
    """
    Fake SXM edge-gateway API and stream CDN backed by sample fixtures.

    Supports the minimum surface the clients exercise: the device,
    identity and session chain behind a login, the unified channel
    catalog, linear playback (tuning, the stream playlists and segments,
    live metadata), XTRA playback (tune, peek and clips), playback keys
    and the metronome.

    Logging in refreshes the stored Sonos credentials.
    Playback endpoints answer 401 without a session token and 403 for the
    anonymous one, like SXM does, and no other host accepts the token.

    State knobs for failure scenarios:
      * `error_paths` -- paths that respond with a server error
      * `unreachable` -- hosts and paths whose requests fail with a
        connection error
      * `timeout_paths` -- paths whose requests fail with a connect timeout
      * `raw_bodies` -- raw replacement bodies by path, served with a 200
      * `token_expiry` -- expiry stamped on the session tokens handed out
      * `identity_statuses` / `tune_statuses` / `live_update_statuses` /
        `browse_statuses` -- HTTP statuses served in order by that
        endpoint (falls back to 200)
      * `browse_body` -- replacement catalog page body
      * `page_size` -- most channels a catalog page holds, however many
        the client asks for
      * `library` -- guids of the channels saved to the account's library,
        which is what the `in-library` catalog filter lists
      * `filters_seen` / `sorts_seen` -- filter and sort ids the client
        sent with each catalog page request
      * `tune_requests` / `live_update_requests` -- bodies the client
        sent to those endpoints
      * `peek_requests` -- XTRA peek request bodies the client sent
      * `xtra_clips` -- clip id lists scripted for upcoming XTRA tune/peek
        responses, in order (for a rotation repeating clip ids)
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
      * `clip_frames` -- ADTS frames each segment of an XTRA clip holds;
        when set the segments are real encrypted audio, while the clip
        playlist goes on declaring 10 seconds for each
    """

    def __init__(
        self, channels: list[dict[str, Any]], live_update: dict[str, Any]
    ) -> None:
        self.channels = channels
        self.live_update = live_update

        self.error_paths = set()
        self.unreachable = set()
        self.timeout_paths = set()
        self.raw_bodies = {}
        self.token_expiry = EDGE_TOKEN_EXPIRY
        self.identity_statuses = []
        self.tune_statuses = []
        self.live_update_statuses = []
        self.browse_body = None
        self.page_size = 3
        self.library = set()
        self.browse_statuses = []
        self.filters_seen = []
        self.sorts_seen = []
        self.tune_requests = []
        self.live_update_requests = []
        self.peek_requests = []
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
        self.xtra_clips = []
        self.xtra_responses = 0
        self.clip_failures = 0
        self.clip_frames = None
        self.requests = []
        self.urls = []
        self.user_agents = []

    def count(self, path: str) -> int:
        """Count requests to a path."""
        return self.requests.count(path)

    def handler(self, request: httpx.Request) -> httpx.Response:  # noqa: C901, PLR0911, PLR0912
        """Record a request and dispatch it to the fake server."""
        self.requests.append(request.url.path)
        self.urls.append(str(request.url))
        self.user_agents.append(request.headers.get("user-agent"))
        path = request.url.path

        if request.url.host in self.unreachable or path in self.unreachable:
            msg = "host unreachable"
            raise httpx.ConnectError(msg, request=request)

        if path in self.timeout_paths:
            msg = ""
            raise httpx.ConnectTimeout(msg, request=request)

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

        if path == EDGE_REFRESH_PATH:
            status = self._next_status(self.identity_statuses)
            if self._bearer(request) not in ("refresh-token", "refresh-token-2"):
                status = 401
            if status != 200:
                return httpx.Response(status)
            return self._raw_json(
                {
                    "accessToken": "auth-token",
                    "accessTokenExpiresAt": self.token_expiry,
                    "refreshToken": "refresh-token-2",
                    "refreshTokenExpiresAt": self.token_expiry,
                }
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

    def _playback_response(self, request: httpx.Request) -> httpx.Response:  # noqa: PLR0911
        """Serve the playback endpoints, which want the authenticated session."""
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
            self.peek_requests.append(json.loads(request.content))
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

    def _cdn_response(self, request: httpx.Request) -> httpx.Response:
        """Serve everything that lives outside the edge-gateway api."""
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
                msg = "clip host unreachable"
                raise httpx.ConnectError(msg, request=request)
            return self._clip_response(request)

        if path.startswith("/v1/"):
            return self._stream_response(request)

        if path.endswith((".m3u8", ".aac")):
            # a playlist can point anywhere, not just at SXM's own layout
            return self._media_response(request, secondary=False)

        return httpx.Response(404)

    @staticmethod
    def _bearer(request: httpx.Request) -> str:
        return str(request.headers.get("authorization", "")).replace("Bearer ", "")

    @staticmethod
    def _next_status(statuses: list[int]) -> int:
        return statuses.pop(0) if statuses else 200

    @staticmethod
    def _raw_json(payload: dict[str, Any], status: int = 200) -> httpx.Response:
        # edge-gateway endpoints reply with bare JSON bodies
        body = json.dumps(payload).encode()
        return httpx.Response(
            status, content=body, headers={"Content-Type": "application/json"}
        )

    @staticmethod
    def _decode_browse_query(q: str) -> dict[str, dict[str, Any]]:
        # inverse of the client's `_encode_browse_query`: strip the "1."
        # version prefix, restore base64 padding, and decode the ViewInput
        raw = q.removeprefix("1.")
        padded = raw + "=" * (-len(raw) % 4)
        return json.loads(base64.urlsafe_b64decode(padded))

    def _browse_page_response(self, request: httpx.Request) -> httpx.Response:
        """Serve one page of the unified channel catalog."""
        view = self._decode_browse_query(request.url.params["q"])

        self.filters_seen.append(view.get("filter", {}).get("one", {}).get("filterId"))
        set_input = view.get("sets", {}).get(BROWSE_ALL_CHANNELS_SET_ID, {})
        self.sorts_seen.append(set_input.get("sort", {}).get("sortId"))
        pagination = set_input.get("pagination", {}).get("offset", {})
        offset = pagination.get("setItemsOffset", 0)
        limit = min(pagination.get("setItemsLimit", 100), self.page_size)

        channels = self.channels
        if self.filters_seen[-1] == "in-library":
            # only the library view says when a channel was saved to it
            channels = [
                {
                    **channel,
                    "decorations": {
                        **channel["decorations"],
                        "addedTimeToLibrary": "2026-12-01T00:00:00.000Z",
                    },
                }
                for channel in self.channels
                if channel["entity"]["id"] in self.library
            ]

        return self._raw_json(
            {
                "container": {
                    "sets": [
                        {
                            "id": BROWSE_ALL_CHANNELS_SET_ID,
                            "items": channels[offset : offset + limit],
                            "pagination": {
                                "offset": {
                                    "offset": offset,
                                    "limit": limit,
                                    "size": len(channels),
                                }
                            },
                        }
                    ]
                }
            }
        )

    def _linear_response(self, guid: str) -> dict[str, Any]:
        """Build a linear tune response with freshly signed stream urls."""
        self.signature_counter += 1
        signature = f"sig-{self.signature_counter:04d}"
        base = f"{LIVE_URL}/v1/{signature}"
        slug = next(
            channel["entity"]["texts"]["slug"]["default"]
            for channel in self.channels
            if channel["entity"]["id"] == guid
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

    def _stream_response(self, request: httpx.Request) -> httpx.Response:
        """Serve a linear stream's playlists and segments."""
        # /v1/<signature>/<channel>/enc/... is the primary stream and
        # /v1/<signature>/sec-1/AAC_Data/<channel>/... the secondary one
        parts = request.url.path.strip("/").split("/")
        name = "secondary" if parts[2] == "sec-1" else "primary"

        if parts[1] in self.lapsed_signatures:
            return httpx.Response(403)
        if name in self.stream_statuses:
            return httpx.Response(self.stream_statuses[name])

        return self._media_response(request, secondary=name == "secondary")

    def _media_response(
        self, request: httpx.Request, secondary: bool
    ) -> httpx.Response:
        """Serve a master playlist, a segment playlist or a segment."""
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
            body = self.master_playlist or self._master_playlist(path, secondary)
        else:
            body = self.segment_playlist or self._segment_playlist(secondary)
        return httpx.Response(200, content=body)

    @staticmethod
    def _master_playlist(path: str, secondary: bool) -> bytes:
        """Build the master playlist SXM serves for a linear stream."""
        if secondary:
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

    def _segment_playlist(self, secondary: bool) -> bytes:
        """Build the live playlist SXM serves for a linear stream."""

        def starts_at(sequence: int) -> float:
            return LIVE_START + LIVE_SEGMENT_SECONDS * (sequence - LIVE_SEQUENCE)

        sequences = range(self.live_sequence, self.live_sequence + LIVE_SEGMENTS)
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:3",
            "#EXT-X-TARGETDURATION:10",
            f"#EXT-X-MEDIA-SEQUENCE:{self.live_sequence}",
        ]
        if secondary:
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

    def _xtra_response(self, count: int) -> dict[str, Any]:
        """
        Build a tune/peek response queueing `count` new clips.

        `xtra_clips` scripts the clip ids of upcoming responses instead,
        one list of ids per response (for a rotation repeating clip ids)
        """
        if self.xtra_clips:
            ids = self.xtra_clips.pop(0)
        else:
            ids = []
            for _ in range(count):
                ids.append(f"clip-{self.clip_counter:04d}")
                self.clip_counter += 1

        streams = [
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
                        "channelNumber": 1049,
                        "sourceContextId": "sample-context-id",
                        "startOffset": 0,
                        "items": [
                            {
                                "id": f"track-{sid}",
                                "type": "xtra-channel-track",
                                "name": f"Sample Song {sid}",
                                "artistName": "Sample Artist",
                                "duration": 40000,
                                "images": {
                                    "tile": {
                                        "aspect_1x1": {
                                            "preferredImage": {
                                                "url": "https://example.com/art.png",
                                                "width": 240,
                                                "height": 240,
                                            }
                                        }
                                    }
                                },
                            }
                        ],
                    }
                },
            }
            for sid in ids
        ]
        self.xtra_responses += 1
        return {
            "sequenceToken": f"sample-sequence-token-{self.xtra_responses:04d}",
            "streams": streams,
        }

    def _clip_response(self, request: httpx.Request) -> httpx.Response:
        """Serve XTRA clip manifests and segments."""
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
            for i in range(len(self.clip_frames or [0] * 4)):
                lines.append("#EXTINF:10.0,")
                lines.append(f"{sid}_256k_4_081400000000_000000{i:02d}_v3.aac")
            lines.append("#EXT-X-ENDLIST")
            return httpx.Response(200, content="\n".join(lines).encode())

        if self.segment_status != 200:
            return httpx.Response(self.segment_status)
        if self.clip_frames is not None:
            index = int(parts[-1].rsplit("_", 2)[1])
            return httpx.Response(
                200, content=encrypted_adts(self.clip_frames[index], index)
            )
        return httpx.Response(200, content=b"clip-segment-" + parts[-1].encode())


T = TypeVar("T")


def run(coro: Coroutine[Any, Any, T]) -> T:  # noqa: UP047
    """Run a coroutine to completion."""
    return asyncio.run(coro)


class LoopBoundTransport(httpx.MockTransport):
    """Fake transport that, like real connections, only works on one event loop."""

    def __init__(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        super().__init__(handler)
        self.loop = None

    def claim_loop(self) -> None:
        """Claim the running event loop for the fake server."""
        loop = asyncio.get_running_loop()
        if self.loop is None:
            self.loop = loop
        if self.loop is not loop:
            msg = "HTTP session used on a second event loop"
            raise RuntimeError(msg)

    @override
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.claim_loop()
        return await super().handle_async_request(request)

    @override
    async def aclose(self) -> None:
        self.claim_loop()


def attach_fake(client: SXMClientAsync, fake: FakeSXM) -> SXMClientAsync:
    # every HTTP session the client opens is served by the fake server
    """Attach the fake SXM server to a client."""
    from sxm.api.credentials import Credentials  # noqa: PLC0415

    client._session.credentials = Credentials(
        refresh_token="refresh-token",
        refresh_token_expires_at=9999999999.0,
        device_grant_expires_at=9999999999.0,
    )
    client._session.factory = lambda: httpx.AsyncClient(
        transport=LoopBoundTransport(fake.handler)
    )
    client._session.open()
    # _authenticate_passwordless re-reads the store via Credentials.load()
    # (not the session's cached copy); seed it with the same credentials
    # so the fake refresh handler accepts the bearer token. The override
    # is scoped to this client's session, so it never leaks into other
    # tests that call the real Credentials.load.
    from sxm.api import session as session_module  # noqa: PLC0415

    # tests that patch load themselves (staticmethod) keep theirs
    if Credentials.__dict__.get("load") is _REAL_LOAD:

        async def _load(
            cls: type[Credentials], *_args: object, **_kwargs: object
        ) -> Credentials | None:
            return client._session.credentials

        session_module.Credentials.load = classmethod(_load)  # type: ignore[ty:invalid-assignment]
    return client


def make_async_client(
    fake: FakeSXM, update_handler: MagicMock | None = None
) -> SXMClientAsync:
    """Build an async client wired to the fake server."""
    return attach_fake(
        SXMClientAsync(user_agent=TEST_UA, update_handler=update_handler),
        fake,
    )


def make_sync_client(
    fake: FakeSXM, update_handler: MagicMock | None = None
) -> SXMClient:
    """Build a sync client wired to the fake server."""
    client = SXMClient(user_agent=TEST_UA, update_handler=update_handler)
    attach_fake(client.async_client, fake)
    return client


def make_cached_client(fake: FakeSXM) -> SXMClientAsync:
    # a client with the on-disk lineup cache switched on, the way the CLI
    # commands build one
    """Build a cached client wired to the fake server."""
    return attach_fake(SXMClientAsync(user_agent=TEST_UA, channel_cache=True), fake)


@pytest.fixture(name="fake_sxm")
def fake_sxm_fixture(
    channels_response: list[dict[str, Any]],
    live_update_response: dict[str, Any],
) -> FakeSXM:
    """Provide a fake SXM server for the client tests."""
    return FakeSXM(channels_response, live_update_response)


@pytest.fixture(name="clock")
def clock_fixture(monkeypatch: pytest.MonkeyPatch, fake_sxm: FakeSXM) -> FakeClock:
    # the package only reads time.monotonic()/time.time(), so swapping the
    # module its code sees lets a test move its clock by hand; the fake
    # server stamps stream url expiries from the same clock
    """Provide a fake clock for the client tests."""
    fake_clock = FakeClock()
    for module in CLOCK_MODULES:
        monkeypatch.setattr(f"{module}.time", fake_clock)
    fake_sxm.time = fake_clock.time
    return fake_clock


def test_client_defaults(fake_sxm: FakeSXM) -> None:
    """Test SXMClientAsync defaults."""

    async def scenario() -> tuple[QualitySize, bool, int, float | None, bool]:
        client = make_async_client(fake_sxm)
        return (
            client.stream_quality,
            client.primary,
            client.update_interval,
            client.last_renew,
            client.is_logged_in,
        )

    quality, primary, update_interval, last_renew, logged_in = run(scenario())

    assert quality == QualitySize.LARGE_256k
    assert primary is True
    assert update_interval == 5
    assert last_renew is None
    assert logged_in is False


def test_login_and_authentication(fake_sxm: FakeSXM) -> None:
    """Test login and authenticate."""

    async def scenario() -> tuple[SXMClientAsync, bool, bool]:
        client = make_async_client(fake_sxm)
        logged_in = await client.login()
        authenticated = await client.authenticate()

        return client, logged_in, authenticated

    client, logged_in, authenticated = run(scenario())

    assert logged_in is True
    assert client.is_logged_in is True
    assert authenticated is True

    # authenticating reuses the session the login opened
    assert fake_sxm.count(EDGE_REFRESH_PATH) == 1

    # the configured user agent is what SXM sees
    assert fake_sxm.user_agents[0] == TEST_UA


def test_login_replaces_session(fake_sxm: FakeSXM) -> None:
    """Test login opening a new session over a working one."""

    # an explicit login always opens a new session, even when the client
    # already holds a working one
    async def scenario() -> tuple[bool, bool]:
        client = make_async_client(fake_sxm)
        return await client.login(), await client.login()

    assert run(scenario()) == (True, True)
    assert fake_sxm.count(EDGE_REFRESH_PATH) == 2


def test_sync_client_context_manager_closes_session(fake_sxm: FakeSXM) -> None:
    """Test the SXMClient context manager closing the session."""
    # exiting a `with` block closes the underlying HTTP session
    with make_sync_client(fake_sxm) as client:
        assert client.authenticate() is True
        assert client.is_logged_in is True

    assert client.is_logged_in is False


def test_async_client_context_manager_closes_session(fake_sxm: FakeSXM) -> None:
    """Test the SXMClientAsync context manager closing the session."""

    # exiting an `async with` block closes the underlying HTTP session
    async def scenario() -> SXMClientAsync:
        async with make_async_client(fake_sxm) as client:
            assert await client.authenticate() is True
            assert client.is_logged_in is True
        return client

    client = run(scenario())

    assert client.is_logged_in is False


def test_get_session_recreates_after_close(fake_sxm: FakeSXM) -> None:
    """Test a request after close_session recreating the HTTP session."""

    # a request against a closed client lazily recreates the session
    # instead of failing on the closed one
    async def scenario() -> tuple[SXMClientAsync, bool, httpx.AsyncClient]:
        client = make_async_client(fake_sxm)
        await client.close_session()
        closed = client._session.closed
        http = client._session.http()
        return client, closed, http

    client, closed, http = run(scenario())

    assert closed is True
    assert http is not None
    assert client._session.closed is False


def test_closed_client_logs_in_again(fake_sxm: FakeSXM) -> None:
    """Test a closed client logging in again on the next request."""

    # closing drops the session token along with the HTTP session, so the
    # next request starts over with a new login
    async def scenario() -> list[dict[str, Any]]:
        client = make_async_client(fake_sxm)
        await client.authenticate()
        await client.close_session()

        channels = await client.get_channels()
        await client.close_session()
        return channels

    assert len(run(scenario())) == LINEAR_CHANNELS
    assert fake_sxm.count(EDGE_REFRESH_PATH) == 2


def test_session_is_kept_within_an_event_loop(fake_sxm: FakeSXM) -> None:
    """Test the HTTP session being kept within one event loop."""

    # connections are only reused while requests share one HTTP session
    async def scenario() -> bool:
        client = make_async_client(fake_sxm)
        http = client._session.http()
        await client.get_channels()
        kept = client._session.http() is http
        await client.close_session()
        return kept

    assert run(scenario()) is True


def test_sync_calls_share_one_login(fake_sxm: FakeSXM) -> None:
    """Test SXMClient calls sharing one login."""
    # sync calls share one event loop, so the HTTP session (and its
    # connections) carries over between them and the login only happens once
    client = make_sync_client(fake_sxm)

    assert client.authenticate() is True
    http = client.async_client._session._http
    octane = client.get_channel("octane")
    assert octane is not None
    now_playing = client.get_now_playing(octane)
    assert now_playing is not None
    assert now_playing["id"] == OCTANE_GUID
    assert client.async_client._session._http is http
    client.close_session()

    assert fake_sxm.count(EDGE_REFRESH_PATH) == 1


def test_async_client_follows_a_new_event_loop(fake_sxm: FakeSXM) -> None:
    """Test the async client following a new event loop."""
    # the web server logs in through the sync client, then serves requests
    # from its async client on the loop aiohttp starts
    client = make_sync_client(fake_sxm)
    assert client.authenticate() is True

    playlist = run(client.async_client.get_playlist("octane"))
    client.close_session()

    assert len(segment_paths(playlist)) == 30
    assert fake_sxm.count(EDGE_REFRESH_PATH) == 1


def test_close_session_from_another_event_loop(fake_sxm: FakeSXM) -> None:
    """Test close_session from another event loop."""
    # connections can only be closed on the event loop that opened them,
    # which is often gone by the time a client is closed
    client = make_async_client(fake_sxm)
    assert run(client.authenticate()) is True

    run(client.close_session())

    assert client._session.closed
    assert client.is_logged_in is False


def test_sync_client_closes_after_iterating(fake_sxm: FakeSXM) -> None:
    """Test SXMClient closing its session after iterating."""
    # the sync iterators share the client's event loop; exiting the context
    # closes the HTTP session
    with make_sync_client(fake_sxm) as client:
        channels = list(client.iter_channels())

    assert len(channels) == LINEAR_CHANNELS
    assert client.is_logged_in is False


def test_sync_client_works_from_worker_thread(fake_sxm: FakeSXM) -> None:
    """Test SXMClient working from a worker thread."""
    # a fresh worker thread has no ambient event loop; the sync client
    # must still construct, authenticate and fetch a playlist there
    results = {}

    def work() -> None:
        with make_sync_client(fake_sxm) as client:
            results["authenticated"] = client.authenticate()
            results["playlist"] = client.get_playlist("octane")
        results["closed"] = not client.is_logged_in

    thread = threading.Thread(target=work)
    thread.start()
    thread.join()

    assert results["authenticated"] is True
    assert len(segment_paths(results["playlist"])) == 30
    assert results["closed"] is True


def test_login_rejected(fake_sxm: FakeSXM) -> None:
    """Test login with a rejected refresh token."""
    # SXM turns a wrong refresh token down; the client is left with an
    # anonymous session that can still browse the catalog
    fake_sxm.identity_statuses = [401] * 30

    async def scenario() -> tuple[bool, bool, bool, int]:
        client = attach_fake(SXMClientAsync(user_agent=TEST_UA), fake_sxm)
        logged_in = await client.login()
        authenticated = await client.authenticate()
        channels = await client.get_channels()
        is_logged_in = client.is_logged_in
        await client.close_session()
        return logged_in, authenticated, is_logged_in, len(channels)

    assert run(scenario()) == (False, False, False, 0)


def test_read_only_session_uses_stored_access_token(
    fake_sxm: FakeSXM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test a read-only session never POSTs refresh or saves."""
    from sxm.api.credentials import Credentials  # noqa: PLC0415

    stored = Credentials(
        refresh_token="refresh-token",
        refresh_token_expires_at=9999999999.0,
        access_token="auth-token",
        access_token_expires_at=9999999999.0,
    )
    saved: list[Credentials] = []

    async def _load(*_args: object, **_kwargs: object) -> Credentials:
        return stored

    async def _save(self: Credentials, *_args: object, **_kwargs: object) -> None:
        saved.append(self)

    monkeypatch.setattr("sxm.api.session.Credentials.load", staticmethod(_load))
    monkeypatch.setattr(Credentials, "save", _save)

    async def scenario() -> tuple[bool, bool]:
        client = attach_fake(
            SXMClientAsync(user_agent=TEST_UA, refresh_owner=False), fake_sxm
        )
        logged_in = await client.login()
        is_logged_in = client.is_logged_in
        await client.close_session()
        return logged_in, is_logged_in

    assert run(scenario()) == (True, True)
    assert fake_sxm.count(EDGE_REFRESH_PATH) == 0
    assert saved == []


def test_dead_refresh_token_posts_once(
    fake_sxm: FakeSXM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test a 401 with an unchanged store POSTs refresh only once."""
    from sxm.api.credentials import Credentials  # noqa: PLC0415

    stored = Credentials(
        refresh_token="refresh-token", refresh_token_expires_at=9999999999.0
    )
    fake_sxm.identity_statuses = [401] * 30

    async def _load(*_args: object, **_kwargs: object) -> Credentials:
        return stored

    monkeypatch.setattr("sxm.api.session.Credentials.load", staticmethod(_load))

    async def scenario() -> bool:
        client = attach_fake(SXMClientAsync(user_agent=TEST_UA), fake_sxm)
        logged_in = await client.login()
        await client.close_session()
        return logged_in

    assert run(scenario()) is False
    assert fake_sxm.count(EDGE_REFRESH_PATH) == 1


def test_refresh_owner_post_refresh_and_saves(
    fake_sxm: FakeSXM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test the refresh owner POSTs refresh, saves, and broadcasts."""
    from sxm.api.credentials import Credentials  # noqa: PLC0415

    stored = Credentials(
        refresh_token="refresh-token", refresh_token_expires_at=9999999999.0
    )
    saved: list[Credentials] = []

    async def _load(*_args: object, **_kwargs: object) -> Credentials:
        return stored

    async def _save(self: Credentials, *_args: object, **_kwargs: object) -> None:
        saved.append(self)

    monkeypatch.setattr("sxm.api.session.Credentials.load", staticmethod(_load))
    monkeypatch.setattr(Credentials, "save", _save)

    async def scenario() -> tuple[bool, bool]:
        client = attach_fake(SXMClientAsync(user_agent=TEST_UA), fake_sxm)
        logged_in = await client.login()
        await client.close_session()
        return logged_in, client._session.credentials_updated.is_set()

    assert run(scenario()) == (True, True)
    assert fake_sxm.count(EDGE_REFRESH_PATH) == 1
    assert len(saved) == 1


def test_login_server_error(fake_sxm: FakeSXM) -> None:
    """Test login with a server error."""

    # an outage at any step of the login leaves the client logged out
    async def scenario(path: str) -> tuple[bool, bool]:
        fake_sxm.error_paths = {path}
        client = make_async_client(fake_sxm)
        logged_in = await client.login()
        is_logged_in = client.is_logged_in
        await client.close_session()
        return logged_in, is_logged_in

    for path in (EDGE_REFRESH_PATH,):
        assert run(scenario(path)) == (False, False)


def test_login_survives_malformed_responses(fake_sxm: FakeSXM) -> None:
    """Test login surviving malformed responses."""

    # SXM occasionally changes its response shapes, and a gateway in front
    # of it can answer with an error page; a login that cannot be
    # understood must report failure instead of crashing
    async def scenario(path: str, body: bytes) -> bool:
        fake_sxm.raw_bodies = {path: body}
        client = make_async_client(fake_sxm)
        logged_in = await client.login()
        await client.close_session()
        return logged_in

    for path in (EDGE_REFRESH_PATH,):
        fake_sxm.identity_statuses = [500, 500, 500]
        assert run(scenario(path, b'{"unexpected": "payload"}')) is False
        fake_sxm.identity_statuses = [500, 500, 500]
        assert run(scenario(path, b"<html>502 Bad Gateway</html>")) is False


def test_login_survives_unreachable_endpoints(fake_sxm: FakeSXM) -> None:
    """Test login surviving unreachable endpoints."""

    # a connection that drops partway through the login reports failure
    # too, whichever step it dies on
    async def scenario(path: str) -> bool:
        fake_sxm.unreachable = {path}
        client = make_async_client(fake_sxm)
        logged_in = await client.login()
        await client.close_session()
        return logged_in

    for path in (EDGE_REFRESH_PATH,):
        assert run(scenario(path)) is False


def test_session_without_expiry_is_short_lived(
    fake_sxm: FakeSXM, clock: FakeClock
) -> None:
    """Test a session without an expiry being short-lived."""
    # a session SXM hands out without an expiry is only trusted for a
    # couple of hours
    fake_sxm.identity_statuses = [200]
    fake_sxm.raw_bodies = {
        EDGE_REFRESH_PATH: (
            b'{"accessToken": "auth-token", "refreshToken": "refresh-token-2"}'
        ),
    }

    async def scenario() -> tuple[bool, bool]:
        client = make_async_client(fake_sxm)
        logged_in = await client.login()
        clock.elapsed += 2 * 60 * 60
        return logged_in, client.is_logged_in

    assert run(scenario()) == (True, False)


def test_requests_report_no_session(fake_sxm: FakeSXM) -> None:
    """Test requests returning nothing without a session."""
    # when SXM cannot be logged into, requests depending on a session
    # return nothing instead of raising
    fake_sxm.error_paths.add(EDGE_REFRESH_PATH)

    async def scenario() -> tuple[
        bool, list[dict[str, Any]], str | None, bytes | None, timedelta | None
    ]:
        client = make_async_client(fake_sxm)
        return (
            await client.authenticate(),
            await client.get_channels(),
            await client.get_playlist("octane"),
            await client.get_playback_key(PRIMARY_KEY_ID),
            await client.get_offset(),
        )

    assert run(scenario()) == (False, [], None, None, None)


def test_requests_survive_unreachable_api(fake_sxm: FakeSXM) -> None:
    """Test requests surviving an unreachable API."""

    # SXM's api dropping off the network mid-session degrades every
    # request to an empty answer, while a channel that is already tuned
    # keeps playing off the stream urls in hand
    async def scenario() -> tuple[
        list[dict[str, Any]], dict[str, Any] | None, bytes | None, timedelta | None, int
    ]:
        client = make_async_client(fake_sxm)
        octane = await client.get_channel("octane")
        await client.get_playlist("octane")

        fake_sxm.unreachable = {EDGE_HOST}
        assert octane is not None
        return (
            await client.get_channels(),
            await client.get_now_playing(octane),
            await client.get_playback_key(PRIMARY_KEY_ID),
            await client.get_offset(),
            len(segment_paths(await client.get_playlist("octane"))),
        )

    assert run(scenario()) == ([], None, None, None, 30)


def test_session_token_renews_before_expiry(
    fake_sxm: FakeSXM, clock: FakeClock
) -> None:
    """Test the session token renewing before it expires."""
    # session tokens only last a few hours; a lapsed one is swapped for a
    # new one by the next request without the caller logging in again
    fake_sxm.token_expiry = edge_time(clock.time() + 3600)

    async def scenario() -> tuple[int, bool, int, bool]:
        client = make_async_client(fake_sxm)
        await client.authenticate()
        await client.get_channels()
        logins = fake_sxm.count(EDGE_REFRESH_PATH)

        clock.elapsed += 3600
        lapsed = not client.is_logged_in
        fake_sxm.token_expiry = edge_time(clock.time() + 3600)
        channels = await client.get_channels()
        renewed = client.is_logged_in
        await client.close_session()
        return logins, lapsed, len(channels), renewed

    assert run(scenario()) == (1, True, LINEAR_CHANNELS, True)
    assert fake_sxm.count(EDGE_REFRESH_PATH) == 2


def test_fallback_user_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test the fallback user agent when the generator fails."""
    # when the browser user-agent generator blows up for any reason the
    # client still works with the hard-coded fallback
    monkeypatch.setattr(
        "sxm.api.session.UserAgent", MagicMock(side_effect=RuntimeError("offline"))
    )

    # reuse the fake server without the explicit user agent
    fake = FakeSXM([], {})

    async def scenario() -> tuple[bool, SXMClientAsync]:
        client = attach_fake(SXMClientAsync(), fake)
        return await client.login(), client

    logged_in, _client = run(scenario())

    assert logged_in is True
    assert fake.user_agents[0] == FALLBACK_UA


def test_generated_user_agent(fake_sxm: FakeSXM) -> None:
    """Test the generated user agent with user_agent=None."""

    # with user_agent=None the client takes a real Chrome UA string from
    # fake-useragent's bundled database (offline since 1.x) and sends it
    # to SXM instead of the fallback
    async def scenario() -> tuple[bool, SXMClientAsync]:
        client = attach_fake(SXMClientAsync(), fake_sxm)
        return await client.login(), client

    logged_in, _client = run(scenario())

    assert logged_in is True
    assert fake_sxm.user_agents[0] != FALLBACK_UA
    # Chrome calls itself CriOS on iOS
    assert any(name in fake_sxm.user_agents[0] for name in ("Chrome", "CriOS"))


def test_browse_channels(fake_sxm: FakeSXM) -> None:
    """Test browsing the channel lineup."""

    async def scenario() -> tuple[
        dict[str, XMChannel],
        XMChannel | None,
        XMChannel | None,
        dict[str, XMChannel],
        XMChannel | None,
    ]:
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

    assert len(channels) == ALL_CHANNELS
    numbers = [channel.channel_number for channel in channels.values()]
    assert numbers == sorted(numbers)
    # the lineup is keyed by channel guid, not channel id
    assert set(channels) == {channel.guid for channel in channels.values()}
    assert by_id is not None
    assert by_id.id == "octane"
    assert by_id.pretty_name == "#37 Octane"
    assert by_name is not None
    assert by_name.id == "octane"
    # nothing is saved to the account's library
    assert favorites == {}
    assert miss is None


def test_favorite_channels_come_from_the_library(fake_sxm: FakeSXM) -> None:
    """Test get_channels marking favorites from the account's library."""
    # the catalog only tells favorites apart when it is asked for the
    # account's library, so the lineup is matched against that
    fake_sxm.library = {OCTANE_GUID, NITRO_GUID}

    async def scenario() -> tuple[
        dict[str, XMChannel], dict[str, XMChannel], list[dict[str, Any]]
    ]:
        client = make_async_client(fake_sxm)
        channels = await client.channels
        favorites = await client.favorite_channels
        raw = await client.get_channels(
            xtra_channels=True, channel_type=ChannelType.IN_LIBRARY
        )
        await client.close_session()
        return channels, favorites, raw

    channels, favorites, raw = run(scenario())

    assert list(favorites) == [OCTANE_GUID, NITRO_GUID]
    assert favorites[OCTANE_GUID] is channels[OCTANE_GUID]
    assert [channel.id for channel in channels.values() if channel.is_favorite] == [
        "octane",
        "nitro",
    ]
    assert slugs(raw) == ["octane", "nitro"]
    # the lineup was walked once, then the library was asked for
    assert fake_sxm.filters_seen[: CATALOG_PAGES + 1] == (
        [None] * CATALOG_PAGES + ["in-library"]
    )


def test_channels_are_cached(fake_sxm: FakeSXM) -> None:
    """Test get_channels caching the lineup."""

    async def scenario() -> tuple[int, int]:
        client = make_async_client(fake_sxm)
        await client.authenticate()

        first = await client.channels
        second = await client.channels
        return len(first), len(second)

    assert run(scenario()) == (ALL_CHANNELS, ALL_CHANNELS)
    # the second access is served from the client's cache; the first
    # walked the catalog page by page, then asked for the library
    assert fake_sxm.count(BROWSE_PATH) == CATALOG_PAGES + 1


@pytest.mark.storage_paths
def test_channel_cache_round_trips(
    channels_response: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Test the on-disk channel cache round-tripping the catalog."""
    # the on-disk lineup cache: a client with channel_cache set writes the
    # catalog after fetching it, and a later client resolves the same
    # lineup — and a filtered XTRA-free view of it — without a request
    monkeypatch.setenv("SXM_CACHE_DIR", str(tmp_path / "sxm-player"))
    fake = FakeSXM(channels_response, {})

    async def fetch() -> list[dict[str, Any]]:
        client = make_cached_client(fake)
        await client.authenticate()
        channels = await client.get_channels(xtra_channels=True)
        await client.close_session()
        return channels

    assert len(run(fetch())) == ALL_CHANNELS
    assert fake.count(BROWSE_PATH) == CATALOG_PAGES
    assert (tmp_path / "sxm-player" / "channels" / "cli.json").is_file()

    # no fake server attached: a cache hit must not touch the network
    reader = SXMClientAsync(user_agent=TEST_UA, channel_cache=True)
    assert len(run(reader.get_channels(xtra_channels=True))) == ALL_CHANNELS
    assert len(run(reader.get_channels())) == LINEAR_CHANNELS


@pytest.mark.storage_paths
def test_channel_cache_is_opt_in(
    channels_response: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Test the on-disk channel cache being opt-in."""
    monkeypatch.setenv("SXM_CACHE_DIR", str(tmp_path / "sxm-player"))
    fake = FakeSXM(channels_response, {})

    async def fetch() -> list[dict[str, Any]]:
        client = make_async_client(fake)
        await client.authenticate()
        channels = await client.get_channels(xtra_channels=True)
        await client.close_session()
        return channels

    assert len(run(fetch())) == ALL_CHANNELS
    assert len(run(fetch())) == ALL_CHANNELS
    # without the flag nothing is cached: both fetches walked the catalog
    assert fake.count(BROWSE_PATH) == CATALOG_PAGES * 2
    assert not (tmp_path / "sxm-player" / "channels" / "cli.json").exists()


@pytest.mark.storage_paths
def test_channel_cache_refreshes_when_a_day_old(
    channels_response: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Test the on-disk channel cache refreshing when a day old."""
    monkeypatch.setenv("SXM_CACHE_DIR", str(tmp_path / "sxm-player"))
    fake = FakeSXM(channels_response, {})

    async def fetch() -> list[dict[str, Any]]:
        client = make_cached_client(fake)
        await client.authenticate()
        channels = await client.get_channels(xtra_channels=True)
        await client.close_session()
        return channels

    assert len(run(fetch())) == ALL_CHANNELS
    cache_file = tmp_path / "sxm-player" / "channels" / "cli.json"

    # age the entry past the CLI TTL: the next call rewalks the catalog
    # and rewrites the entry
    meta_file = Path(str(cache_file) + ".meta")
    payload = json.loads(meta_file.read_text())
    payload["expires"] = _time.time() - 1
    meta_file.write_text(json.dumps(payload))

    assert len(run(fetch())) == ALL_CHANNELS
    assert fake.count(BROWSE_PATH) == CATALOG_PAGES * 2
    assert json.loads(meta_file.read_text())["expires"] > payload["expires"]


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        '{"channels": []}',
        '{"version": 1}',
        '{"version": 99, "channels": [{}]}',
    ],
)
@pytest.mark.storage_paths
def test_channel_cache_treats_bad_files_as_misses(
    channels_response: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    body: str,
) -> None:
    """Test the on-disk channel cache treating bad files as misses."""
    # a corrupt, empty, or foreign-format cache reads as a miss: the
    # catalog is fetched again and the unusable file is replaced
    monkeypatch.setenv("SXM_CACHE_DIR", str(tmp_path / "sxm-player"))
    cache_dir = tmp_path / "sxm-player" / "channels"
    cache_dir.mkdir(parents=True)
    (cache_dir / "cli.json").write_text(body)

    fake = FakeSXM(channels_response, {})

    async def fetch() -> list[dict[str, Any]]:
        client = make_cached_client(fake)
        await client.authenticate()
        channels = await client.get_channels(xtra_channels=True)
        await client.close_session()
        return channels

    assert len(run(fetch())) == ALL_CHANNELS
    assert fake.count(BROWSE_PATH) == CATALOG_PAGES
    stored = json.loads((cache_dir / "cli.json").read_text())
    assert len(stored["channels"]) == ALL_CHANNELS


@pytest.mark.storage_paths
def test_channel_cache_never_stores_an_empty_catalog(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test the on-disk channel cache never storing an empty catalog."""
    monkeypatch.setenv("SXM_CACHE_DIR", str(tmp_path / "sxm-player"))
    fake = FakeSXM([], {})

    async def fetch() -> list[dict[str, Any]]:
        client = make_cached_client(fake)
        await client.authenticate()
        channels = await client.get_channels(xtra_channels=True)
        await client.close_session()
        return channels

    assert run(fetch()) == []
    assert not (tmp_path / "sxm-player" / "channels" / "cli.json").exists()


@pytest.mark.storage_paths
def test_channel_cache_marks_favorites_live(
    channels_response: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Test the on-disk channel cache leaving favorites to a live request."""
    # favorites are not part of the cache: the library request still runs
    # even when the catalog itself came from the file
    monkeypatch.setenv("SXM_CACHE_DIR", str(tmp_path / "sxm-player"))

    async def seed() -> None:
        client = make_cached_client(FakeSXM(channels_response, {}))
        await client.authenticate()
        await client.get_channels(xtra_channels=True)
        await client.close_session()

    run(seed())

    fresh = FakeSXM(channels_response, {})
    fresh.library = {OCTANE_GUID}

    async def lookup() -> dict[str, XMChannel]:
        client = make_cached_client(fresh)
        lineup = await client.channels
        await client.close_session()
        return lineup

    lineup = run(lookup())
    assert lineup[OCTANE_GUID].is_favorite is True
    # the catalog was served from the cache: only the library page was hit
    assert fresh.count(BROWSE_PATH) == 1
    assert fresh.filters_seen == ["in-library"]


@pytest.mark.storage_paths
def test_channel_cache_bypasses_on_filtered_or_sorted_views(
    channels_response: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Test the on-disk channel cache being bypassed for filtered or sorted views."""
    # the file holds the full unfiltered catalog; filtered and sorted
    # calls go to SXM even with a warm cache, and never rewrite it
    monkeypatch.setenv("SXM_CACHE_DIR", str(tmp_path / "sxm-player"))

    async def seed() -> None:
        client = make_cached_client(FakeSXM(channels_response, {}))
        await client.authenticate()
        await client.get_channels(xtra_channels=True)
        await client.close_session()

    run(seed())

    fresh = FakeSXM(channels_response, {})
    fresh.library = {OCTANE_GUID}

    async def views() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        client = make_cached_client(fresh)
        await client.authenticate()
        library = await client.get_channels(
            xtra_channels=True, channel_type=ChannelType.IN_LIBRARY
        )
        alphabetical = await client.get_channels(
            xtra_channels=True, sort=ChannelSort.ALPHABETICAL
        )
        await client.close_session()
        return library, alphabetical

    library, alphabetical = run(views())
    assert len(library) == 1
    assert len(alphabetical) == ALL_CHANNELS
    # one page for the single-channel library view, CATALOG_PAGES for the
    # sorted full catalog: neither call read the cache
    assert fresh.count(BROWSE_PATH) == 1 + CATALOG_PAGES


@pytest.mark.storage_paths
def test_sync_client_uses_the_channel_cache(
    channels_response: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Test SXMClient using the on-disk channel cache."""
    monkeypatch.setenv("SXM_CACHE_DIR", str(tmp_path / "sxm-player"))
    fake = FakeSXM(channels_response, {})

    with SXMClient(user_agent=TEST_UA, channel_cache=True) as writer:
        attach_fake(writer.async_client, fake)
        assert len(writer.get_channels(xtra_channels=True)) == ALL_CHANNELS

    assert (tmp_path / "sxm-player" / "channels" / "cli.json").is_file()

    with SXMClient(user_agent=TEST_UA, channel_cache=True) as reader:
        assert len(reader.get_channels(xtra_channels=True)) == ALL_CHANNELS
        assert len(reader.get_channels()) == LINEAR_CHANNELS


def test_channels_survive_bad_responses() -> None:
    """Test get_channels surviving bad responses."""

    async def scenario(
        browse_body: dict[str, str],
    ) -> tuple[list[dict[str, Any]], dict[str, XMChannel]]:
        fake = FakeSXM([], {})
        fake.browse_body = browse_body

        client = attach_fake(SXMClientAsync(user_agent=TEST_UA), fake)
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

    async def outage_scenario() -> list[dict[str, Any]]:
        client = attach_fake(SXMClientAsync(user_agent=TEST_UA), fake)
        await client.authenticate()
        raw = await client.get_channels()
        await client.close_session()
        return raw

    assert run(outage_scenario()) == []


def test_catalog_view_without_sets_is_not_retried() -> None:
    """Test get_channels not retrying a catalog view without sets."""
    # a view with nothing in it is an answer, so it is not asked for again
    fake = FakeSXM([], {})
    fake.browse_body = {"container": {"sets": []}}

    async def scenario() -> list[dict[str, Any]]:
        client = attach_fake(SXMClientAsync(user_agent=TEST_UA), fake)
        raw = await client.get_channels()
        await client.close_session()
        return raw

    assert run(scenario()) == []
    assert fake.count(BROWSE_PATH) == 1


def test_channels_recover_expired_session(fake_sxm: FakeSXM) -> None:
    """Test get_channels recovering from an expired session."""
    # an expired edge-gateway token triggers a re-authentication and the
    # next catalog request succeeds
    fake_sxm.browse_statuses = [401]

    async def scenario() -> dict[str, XMChannel]:
        client = make_async_client(fake_sxm)
        await client.authenticate()
        channels = await client.channels
        await client.close_session()
        return channels

    assert len(run(scenario())) == ALL_CHANNELS
    assert fake_sxm.count(BROWSE_PATH) == CATALOG_PAGES + 2
    assert fake_sxm.count(EDGE_REFRESH_PATH) == 2


def test_channels_give_up_after_repeat_expiry(fake_sxm: FakeSXM) -> None:
    """Test get_channels giving up after repeated session expiry."""
    # if the edge-gateway auth chain keeps failing, the client stops
    # retrying instead of looping forever
    fake_sxm.error_paths.add(EDGE_REFRESH_PATH)

    async def scenario() -> dict[str, XMChannel]:
        client = make_async_client(fake_sxm)
        await client.authenticate()
        channels = await client.channels
        await client.close_session()
        return channels

    assert run(scenario()) == {}


def test_iter_channels_yields_full_lineup(fake_sxm: FakeSXM) -> None:
    """Test iter_channels yielding the full lineup."""

    async def scenario() -> list[str]:
        client = make_async_client(fake_sxm)
        await client.authenticate()

        channels = [channel async for channel in client.iter_channels()]
        await client.close_session()
        return slugs(channels)

    ids = run(scenario())
    assert len(ids) == LINEAR_CHANNELS
    assert ids.count("octane") == 1
    # the lineup is walked lazily, a page at a time
    assert fake_sxm.count(BROWSE_PATH) == CATALOG_PAGES


def test_iter_channels_recovers_mid_iteration(fake_sxm: FakeSXM) -> None:
    """Test iter_channels recovering mid-iteration."""
    # the first page 500s; iteration retries and still yields the lineup lazily
    fake_sxm.browse_statuses = [500]

    async def scenario() -> dict[str, Any]:
        client = make_async_client(fake_sxm)
        await client.authenticate()

        first = await client.iter_channels().asend(None)
        await client.close_session()
        return first

    # the raw lineup order is whatever SXM sends; only check a channel came
    # back after the mid-iteration recovery
    assert "entity" in run(scenario())


def test_edge_gateway_timeout_error_keeps_its_type(
    fake_sxm: FakeSXM, caplog: pytest.LogCaptureFixture
) -> None:
    """Test edge-gateway request errors logging the exception type."""
    # a connect timeout stringifies to '' under %s; the log line must keep
    # the type, the way linear playlist errors do
    fake_sxm.timeout_paths.add(BROWSE_PATH)

    async def scenario() -> list[dict[str, Any]]:
        client = make_async_client(fake_sxm)
        await client.authenticate()
        channels = await client.get_channels(max_attempts=1)
        await client.close_session()
        return channels

    assert run(scenario()) == []
    assert "Error making edge-gateway request to" in caplog.text
    assert "ConnectTimeout" in caplog.text


def test_iter_channels_reports_remaining_attempts(
    fake_sxm: FakeSXM, caplog: pytest.LogCaptureFixture
) -> None:
    """Test iter_channels warning reporting the remaining retry budget."""
    # every failed page names how many attempts are left, so a burst of
    # warnings reads as a draining budget, not a stuck loop
    fake_sxm.browse_statuses = [500, 500, 500, 500]

    async def scenario() -> list[dict[str, Any]]:
        client = make_async_client(fake_sxm)
        await client.authenticate()
        channels = [channel async for channel in client.iter_channels(max_attempts=3)]
        await client.close_session()
        return channels

    assert run(scenario()) == []
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name == "sxm.api.catalog"
        and "Unable to get channel catalog page" in record.getMessage()
    ]
    assert warnings == [
        "Unable to get channel catalog page (3 attempts left)",
        "Unable to get channel catalog page (2 attempts left)",
        "Unable to get channel catalog page (1 attempts left)",
        "Unable to get channel catalog page (0 attempts left)",
    ]


def test_sync_iter_channels(fake_sxm: FakeSXM) -> None:
    """Test SXMClient.iter_channels."""
    client = make_sync_client(fake_sxm)
    client.authenticate()

    ids = slugs(client.iter_channels())
    assert len(ids) == LINEAR_CHANNELS
    assert fake_sxm.count(BROWSE_PATH) == CATALOG_PAGES


def test_xtra_channels_appended_to_lineup(fake_sxm: FakeSXM) -> None:
    """Test get_channels appending XTRA channels to the lineup."""

    async def scenario() -> tuple[
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
    ]:
        client = make_async_client(fake_sxm)
        await client.authenticate()

        linear = await client.get_channels()
        both = await client.get_channels(xtra_channels=True)
        xtra = await client.get_xtra_channels()
        unknown_filter = await client.get_channels(channel_type="bogus--filter")
        await client.close_session()
        return linear, both, xtra, unknown_filter

    linear, both, xtra, unknown_filter = run(scenario())

    assert len(linear) == LINEAR_CHANNELS
    assert not any(is_xtra(channel) for channel in linear)
    assert len(both) == ALL_CHANNELS
    assert slugs(both[-2:]) == ["octane-top-hits", "nitro"]
    assert slugs(xtra) == ["octane-top-hits", "nitro"]
    assert all(is_xtra(channel) for channel in xtra)
    # unknown filter ids silently return the unfiltered lineup, like SXM
    assert len(unknown_filter) == LINEAR_CHANNELS


def test_xtra_channel_resolution(fake_sxm: FakeSXM) -> None:
    """Test get_channel resolving XTRA channels."""

    async def scenario() -> tuple[dict[str, XMChannel], XMChannel | None]:
        client = make_async_client(fake_sxm)
        await client.authenticate()

        channels = await client.channels
        nitro = await client.get_channel("nitro")
        await client.close_session()
        return channels, nitro

    channels, nitro = run(scenario())

    assert len(channels) == ALL_CHANNELS
    assert nitro is not None
    assert nitro.id == "nitro"
    assert nitro.pretty_name == "#1049 Nitro"
    assert nitro.is_xtra
    assert nitro.ip_only


def test_channel_filters_are_forwarded(fake_sxm: FakeSXM) -> None:
    """Test get_channels forwarding channel filters."""

    async def scenario() -> None:
        client = make_async_client(fake_sxm)
        await client.authenticate()

        await client.get_channels(channel_type=ChannelType.MUSIC)
        await client.get_xtra_channels(channel_type=MusicChannelType.ROCK)
        await client.close_session()

    run(scenario())

    assert fake_sxm.filters_seen == (
        ["music"] * CATALOG_PAGES + ["music--rock"] * CATALOG_PAGES
    )


def test_channel_sort_is_forwarded(fake_sxm: FakeSXM) -> None:
    """Test get_channels forwarding the channel sort."""

    async def scenario() -> None:
        client = make_async_client(fake_sxm)
        await client.authenticate()

        await client.get_channels(sort=ChannelSort.ALPHABETICAL)
        await client.close_session()

    run(scenario())

    assert fake_sxm.sorts_seen == ["ALPHABETICAL_ASC"] * CATALOG_PAGES


def test_edge_identity_failure_falls_back_to_anonymous(fake_sxm: FakeSXM) -> None:
    """Test authenticate falling back to anonymous when identity auth fails."""
    # the catalog still loads with the anonymous session when identity
    # auth (which upgrades the session for playback) fails
    fake_sxm.error_paths.add(EDGE_REFRESH_PATH)

    async def scenario() -> tuple[bool, list[dict[str, Any]]]:
        client = make_async_client(fake_sxm)
        authenticated = await client.authenticate()
        channels = await client.get_channels()
        await client.close_session()
        return authenticated, channels

    authenticated, channels = run(scenario())

    assert authenticated is False
    assert channels == []


def test_playback_logs_in_again_after_anonymous_fallback(
    fake_sxm: FakeSXM, clock: FakeClock
) -> None:
    """Test get_playlist logging in again after an anonymous fallback."""
    # an anonymous session cannot play anything; playback turning it down
    # triggers another login, but no more than one a minute so a rejected
    # refresh is not hammered
    fake_sxm.identity_statuses = [500] * 30

    async def scenario() -> tuple[bool, str | None, int, str | None, str | None, bool]:
        client = make_async_client(fake_sxm)
        authenticated = await client.authenticate()
        refused = await client.get_playlist("octane")
        logins_after_refusal = fake_sxm.count(EDGE_REFRESH_PATH)

        clock.elapsed += 60
        fake_sxm.identity_statuses = [500] * 30
        client._linear_states.clear()
        still_refused = await client.get_playlist("octane", use_cache=False)

        clock.elapsed += 60
        fake_sxm.identity_statuses = [200]
        client._linear_states.clear()
        playlist = await client.get_playlist("octane", use_cache=False)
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
    assert logins_after_refusal > 0
    assert still_refused is None
    assert playlist is not None
    assert logged_in is True
    assert fake_sxm.count(EDGE_REFRESH_PATH) > 30


def test_xtra_playlist_shape(fake_sxm: FakeSXM) -> None:
    """Test get_playlist shape for an XTRA channel."""

    async def scenario() -> str | None:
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


def test_xtra_playlist_slides_and_peeks(fake_sxm: FakeSXM, clock: FakeClock) -> None:
    """Test the XTRA playlist sliding and peeking."""

    async def scenario() -> tuple[str | None, str | None, int]:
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
    assert second is not None
    assert "#EXT-X-MEDIA-SEQUENCE:1" in second
    assert peeks_after_second == 1

    # +130s total: the window has slid onto clip 3 and two more peeks
    # refilled the buffer
    assert third is not None
    assert "xtra/clip-0003/" in third
    assert "#EXT-X-MEDIA-SEQUENCE:10" in third
    assert fake_sxm.count(EDGE_PEEK_PATH) == 3


def test_xtra_repeats_a_played_out_clip(fake_sxm: FakeSXM, clock: FakeClock) -> None:
    """Test the XTRA playlist repeating a played-out clip."""

    async def scenario() -> tuple[str | None, str | None, int]:
        client = make_async_client(fake_sxm)
        await client.authenticate()

        await client.get_playlist("nitro")
        # the rotation hands back clip 0 once it has played out
        fake_sxm.xtra_clips = [["clip-0000"]]
        clock.elapsed += 45
        second = await client.get_playlist("nitro")
        tunes_after_second = fake_sxm.count(EDGE_TUNE_PATH)
        clock.elapsed += 80
        third = await client.get_playlist("nitro")
        await client.close_session()
        return second, third, tunes_after_second

    second, third, tunes_after_second = run(scenario())

    # clip 0 was queued again, extending the timeline past the rotation
    assert second is not None
    assert third is not None
    assert tunes_after_second == 1
    assert "xtra/clip-0000/" in third
    assert "#EXT-X-MEDIA-SEQUENCE:9" in third
    assert fake_sxm.count(EDGE_PEEK_PATH) == 3
    assert fake_sxm.count(EDGE_TUNE_PATH) == 1


def test_xtra_peek_of_queued_clip_keeps_the_sequence_token(
    fake_sxm: FakeSXM, clock: FakeClock
) -> None:
    """Test an XTRA peek of a queued clip keeping the sequence token."""

    async def scenario() -> tuple[str | None, str | None]:
        client = make_async_client(fake_sxm)
        await client.authenticate()

        await client.get_playlist("nitro")
        # the rotation repeats a clip that has not played out yet
        fake_sxm.xtra_clips = [["clip-0001"]]
        clock.elapsed += 45
        second = await client.get_playlist("nitro")
        clock.elapsed += 45
        third = await client.get_playlist("nitro")
        await client.close_session()
        return second, third

    second, third = run(scenario())

    # the repeat queued nothing; the next poll peeked with the rotated
    # token instead of a retune throwing the cursor away
    assert second is not None
    assert third is not None
    assert fake_sxm.count(EDGE_TUNE_PATH) == 1
    assert [body["sequenceToken"] for body in fake_sxm.peek_requests] == [
        "sample-sequence-token-0001",
        "sample-sequence-token-0002",
        "sample-sequence-token-0003",
    ]
    assert fake_sxm.count(EDGE_PEEK_PATH) == 3


def test_xtra_failed_peek_retunes(fake_sxm: FakeSXM, clock: FakeClock) -> None:
    """Test a failed XTRA peek retuning."""

    async def scenario() -> str | None:
        client = make_async_client(fake_sxm)
        await client.authenticate()

        await client.get_playlist("nitro")
        fake_sxm.error_paths.add(EDGE_PEEK_PATH)
        clock.elapsed += 45
        second = await client.get_playlist("nitro")
        await client.close_session()
        return second

    second = run(scenario())

    # the failed peek fell back to a retune, which queued fresh clips
    assert second is not None
    assert "#EXT-X-MEDIA-SEQUENCE:1" in second
    assert fake_sxm.count(EDGE_PEEK_PATH) == 1
    assert fake_sxm.count(EDGE_TUNE_PATH) == 2


def test_xtra_ingest_dedupes_only_in_flight_clips(clock: FakeClock) -> None:
    """Test XtraPlaybackState.ingest deduplicating only in-flight clips."""
    state = XtraPlaybackState()

    def response(*ids: str) -> dict[str, list[dict[str, Any]]]:
        return {"streams": [{"id": stream_id} for stream_id in ids]}

    # a clip named twice in one response is only queued once
    assert state.ingest(response("clip-a", "clip-a", "clip-b")) == 2
    assert [stream["id"] for stream in state.pending] == ["clip-a", "clip-b"]

    # while the timeline has not started, appended clips count as in flight
    state.pending.clear()
    state.clips = [
        {"id": "clip-a", "item": None, "start": 0.0, "duration": 40.0},
        {"id": "clip-b", "item": None, "start": 40.0, "duration": 40.0},
    ]
    assert state.ingest(response("clip-a", "clip-b")) == 0

    # at pos 45 clip-a has played out and may be queued again while
    # clip-b, still playing, is deduplicated
    state.epoch = clock.monotonic()
    clock.elapsed += 45
    assert state.ingest(response("clip-a", "clip-b")) == 1
    assert [stream["id"] for stream in state.pending] == ["clip-a"]


def test_xtra_invalidate_drops_clip_urls_and_queue() -> None:
    """Test XtraPlaybackState.invalidate dropping clip URLs and the queue."""
    state = XtraPlaybackState()
    state.tuned = True
    state.bases = {"clip-a": "https://clips.test/clips/clip-a/256k"}
    state.pending.append({"id": "clip-a"})

    state.invalidate()

    assert state.tuned is False
    assert state.bases == {}
    assert not state.pending


def test_xtra_segment_retrieval(fake_sxm: FakeSXM) -> None:
    """Test get_segment for an XTRA channel."""

    async def scenario() -> tuple[str, bytes | None]:
        client = make_async_client(fake_sxm)
        await client.authenticate()

        playlist = await client.get_playlist("nitro")
        assert playlist is not None
        name = next(line for line in playlist.split("\n") if line.endswith(".aac"))
        segment = await client.get_segment(name)
        await client.close_session()
        return name, segment

    name, segment = run(scenario())

    assert segment == b"clip-segment-" + name.rsplit("/", 1)[1].encode()


def test_xtra_live_channel_data_reaches_update_handler(
    fake_sxm: FakeSXM, clock: FakeClock
) -> None:
    """Test XTRA live channel data reaching the update handler."""
    update_handler = MagicMock()

    async def scenario() -> None:
        client = make_async_client(fake_sxm, update_handler=update_handler)
        await client.authenticate()
        await client.get_playlist("nitro")
        await client.close_session()

    run(scenario())

    # the raw tune response, then the live-style data synthesized from the
    # clips the tune queued
    assert update_handler.call_count == 2
    raw_tune = update_handler.call_args_list[0].args[0]
    assert "streams" in raw_tune
    payload = update_handler.call_args_list[1].args[0]
    assert payload["type"] == "channel-xtra"
    assert payload["id"] == NITRO_GUID

    live = XMLiveChannel.from_dict(payload)
    assert live.guid == NITRO_GUID
    assert [cut.cut.title for cut in live.song_cuts] == [
        "Sample Song clip-0000",
        "Sample Song clip-0001",
        "Sample Song clip-0002",
    ]
    assert [cut.duration for cut in live.song_cuts] == [timedelta(seconds=40)] * 3
    epoch = clock.time()
    assert [
        abs(cut.time.timestamp() - (epoch + offset)) < 0.002
        for cut, offset in zip(live.song_cuts, (0, 40, 80), strict=False)
    ]


def test_xtra_timeline_follows_the_audio_a_clip_holds(
    fake_sxm: FakeSXM, clock: FakeClock
) -> None:
    """Test the XTRA timeline counting the audio a clip's segments hold."""
    # SXM declares 10 seconds for every segment of some clips, while a full
    # one holds 420 frames (9.752 s) and the last one less. Counting the
    # declared time would run the timeline ahead of the audio a player gets
    fake_sxm.clip_frames = [420, 420, 420, 183]
    update_handler = MagicMock()

    async def scenario() -> tuple[str | None, list[float]]:
        client = make_async_client(fake_sxm, update_handler=update_handler)
        await client.authenticate()
        playlist = await client.get_playlist("nitro")
        state = client._xtra_states[NITRO_GUID]
        await client.close_session()
        return playlist, [segment["duration"] for segment in state.segments[:4]]

    playlist, durations = run(scenario())

    assert playlist is not None
    assert "#EXTINF:9.752," in playlist
    assert "#EXTINF:10.000," not in playlist
    assert [round(duration, 3) for duration in durations] == [
        9.752,
        9.752,
        9.752,
        4.249,
    ]

    held = (3 * 420 + 183) * 1024 / 44100
    live = XMLiveChannel.from_dict(update_handler.call_args_list[1].args[0])
    assert all(
        abs(cut.duration.total_seconds() - held) < 0.002 for cut in live.song_cuts
    )
    epoch = clock.time()
    assert all(
        abs(cut.time.timestamp() - (epoch + held * index)) < 0.005
        for index, cut in enumerate(live.song_cuts)
    )
    # each clip costs its first and last segment, and the key only once
    assert sum(url.endswith(".aac") for url in fake_sxm.urls) == 2 * len(live.song_cuts)
    assert fake_sxm.count(EDGE_KEY_PATH) == 1


def test_xtra_timeline_trusts_the_playlist_when_audio_cannot_be_measured(
    fake_sxm: FakeSXM, caplog: pytest.LogCaptureFixture
) -> None:
    """Test the XTRA timeline keeping declared lengths for unreadable audio."""
    fake_sxm.clip_frames = [420, 420, 420, 183]
    fake_sxm.segment_status = 500

    async def scenario() -> str | None:
        client = make_async_client(fake_sxm)
        await client.authenticate()
        playlist = await client.get_playlist("nitro")
        await client.close_session()
        return playlist

    playlist = run(scenario())

    assert playlist is not None
    assert "#EXTINF:10.000," in playlist
    assert "#EXTINF:9.752," not in playlist
    assert "Unable to measure the audio of XTRA clip clip-0000" in caplog.text
    # the warning names the segment and the reason, not just the clip id
    assert "Clip segment" in caplog.text
    assert "HTTP 500" in caplog.text


def test_xtra_segment_air_time_follows_the_clip_timeline(
    fake_sxm: FakeSXM, clock: FakeClock
) -> None:
    """Test segment_air_time following the XTRA clip timeline."""

    async def scenario() -> tuple[str, float | None, float | None, float | None]:
        client = make_async_client(fake_sxm)
        await client.authenticate()

        first = await client.get_playlist("nitro")
        clock.elapsed += 45
        second = await client.get_playlist("nitro")

        first_path = segment_paths(first)[0]
        first_air = client.segment_air_time(first_path)
        later_path = next(
            path for path in segment_paths(second) if "/clip-0001/" in path
        )
        later_air = client.segment_air_time(later_path)
        unknown = client.segment_air_time("xtra/clip-9999/nope.aac")
        await client.close_session()
        return first_path, first_air, later_air, unknown

    first_path, first_air, later_air, unknown = run(scenario())

    # the stitched timeline starts at the playlist that created it; the
    # later playlist picks up where that clock left the clips
    epoch = clock.time() - 45
    assert "/clip-0000/" in first_path
    assert first_air == pytest.approx(epoch)
    assert later_air == pytest.approx(epoch + 40)
    assert unknown is None


def test_xtra_segment_air_time_disambiguates_the_requesting_channel(
    fake_sxm: FakeSXM,
) -> None:
    """Test segment_air_time picking the requesting XTRA channel."""

    async def scenario() -> tuple[
        float | None, float | None, float | None, float | None
    ]:
        client = make_async_client(fake_sxm)
        await client.authenticate()
        # load the lineup so channel names/guids resolve to guids
        await client.channels

        shared = "xtra/clip-0000/shared.aac"
        octane = XtraPlaybackState()
        octane.bases = {"clip-0000": "https://clips.test/clips/clip-0000/256k"}
        octane.segment_starts[shared] = 0.0
        octane.epoch_wall = 1000.0
        nitro = XtraPlaybackState()
        nitro.bases = {"clip-0000": "https://clips.test/clips/clip-0000/256k"}
        nitro.segment_starts[shared] = 40.0
        nitro.epoch_wall = 2000.0
        client._xtra_states[OCTANE_TOP_HITS_GUID] = octane
        client._xtra_states[NITRO_GUID] = nitro

        result = (
            client.segment_air_time(shared, channel="nitro"),
            client.segment_air_time(shared, channel="octane-top-hits"),
            client.segment_air_time(shared, channel=NITRO_GUID),
            client.segment_air_time(shared),
        )
        await client.close_session()
        return result

    nitro_air, octane_air, by_guid_air, unscoped_air = run(scenario())

    # the same xtra path exists in both channels' timelines; the requesting
    # channel picks its own state
    assert nitro_air == pytest.approx(2040.0)
    assert octane_air == pytest.approx(1000.0)
    assert by_guid_air == pytest.approx(2040.0)
    # without a requesting channel the first state listing the path wins
    assert unscoped_air == pytest.approx(1000.0)


def test_linear_segment_air_time_follows_the_playlist_clock(fake_sxm: FakeSXM) -> None:
    """Test segment_air_time following the linear playlist clock."""

    async def scenario() -> tuple[list[str], list[float | None], float | None]:
        client = make_async_client(fake_sxm)
        await client.authenticate()

        playlist = await client.get_playlist("octane")
        paths = segment_paths(playlist)
        airs = [client.segment_air_time(path) for path in paths]
        unknown = client.segment_air_time("live/unknown/primary/nope.aac")
        await client.close_session()
        return paths, airs, unknown

    paths, airs, unknown = run(scenario())

    # the primary playlist dates only its first segment; the later ones
    # inherit the clock, and the trimmed window still knows where it starts
    assert len(paths) == 30
    assert all("/primary/" in path for path in paths)
    assert airs[0] == pytest.approx(LIVE_START + LIVE_SEGMENT_SECONDS * 10)
    assert airs[-1] == pytest.approx(LIVE_START + LIVE_SEGMENT_SECONDS * 39)
    assert all(air is not None for air in airs)
    assert unknown is None


def test_secondary_segment_air_time_follows_the_playlist_clock(
    fake_sxm: FakeSXM,
) -> None:
    """Test segment_air_time following the secondary stream's playlist clock."""

    async def scenario() -> tuple[list[str], list[float | None]]:
        client = make_async_client(fake_sxm)
        client.set_primary(value=False)
        await client.authenticate()

        playlist = await client.get_playlist("octane")
        paths = segment_paths(playlist)
        airs = [client.segment_air_time(path) for path in paths]
        await client.close_session()
        return paths, airs

    paths, airs = run(scenario())

    # the secondary playlist dates every segment itself, which lands on the
    # same clock as the primary stream's
    assert len(paths) == 30
    assert all("/secondary/" in path for path in paths)
    assert airs[0] == pytest.approx(LIVE_START + LIVE_SEGMENT_SECONDS * 10)
    assert airs[-1] == pytest.approx(LIVE_START + LIVE_SEGMENT_SECONDS * 39)


def test_sync_segment_air_time_needs_no_event_loop(fake_sxm: FakeSXM) -> None:
    """Test SXMClient.segment_air_time needing no event loop."""
    client = make_sync_client(fake_sxm)
    client.authenticate()
    playlist = client.get_playlist("octane")
    path = segment_paths(playlist)[0]
    air = client.segment_air_time(path)
    client.close_session()

    assert air == pytest.approx(LIVE_START + LIVE_SEGMENT_SECONDS * 10)


def test_xtra_playlist_reports_tune_failure(fake_sxm: FakeSXM) -> None:
    """Test get_playlist reporting an XTRA tune failure."""
    fake_sxm.error_paths.add(EDGE_TUNE_PATH)

    async def scenario() -> str | None:
        client = make_async_client(fake_sxm)
        await client.authenticate()
        playlist = await client.get_playlist("nitro")
        await client.close_session()
        return playlist

    assert run(scenario()) is None


def test_sync_xtra_channels(fake_sxm: FakeSXM) -> None:
    """Test SXMClient with XTRA channels."""
    client = make_sync_client(fake_sxm)
    client.authenticate()

    ids = slugs(client.get_xtra_channels())
    nitro = client.get_channel("nitro")
    playlist = client.get_playlist("nitro")
    client.close_session()

    assert ids == ["octane-top-hits", "nitro"]
    assert nitro is not None
    assert nitro.is_xtra
    assert nitro.ip_only
    assert nitro.channel_number == 1049
    assert playlist is not None
    assert playlist.split("\n")[3] == "#EXT-X-MEDIA-SEQUENCE:0"


def test_playback_key_is_cached(fake_sxm: FakeSXM) -> None:
    """Test get_playback_key caching the key."""

    async def scenario() -> tuple[bytes | None, bytes | None]:
        client = make_async_client(fake_sxm)
        await client.authenticate()

        first = await client.get_playback_key(XTRA_KEY_ID)
        second = await client.get_playback_key(XTRA_KEY_ID)
        await client.close_session()
        return first, second

    assert run(scenario()) == (bytes(range(16)), bytes(range(16)))
    assert fake_sxm.count(EDGE_KEY_PATH) == 1


def test_playback_key_unavailable(fake_sxm: FakeSXM) -> None:
    """Test get_playback_key with an unavailable key."""

    # a key SXM will not hand out, or one that is not an AES-128 key, is
    # reported as missing and asked for again next time
    async def scenario() -> tuple[bytes | None, list[bytes | None], bytes | None]:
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


def test_now_playing(fake_sxm: FakeSXM) -> None:
    """Test get_now_playing."""

    async def scenario() -> dict[str, Any] | None:
        client = make_async_client(fake_sxm)
        await client.authenticate()

        octane = await client.get_channel("octane")
        assert octane is not None
        data = await client.get_now_playing(octane)
        await client.close_session()

        return data

    data = run(scenario())

    # the timeline comes back the way SXM sent it
    assert data is not None
    assert data == fake_sxm.live_update
    assert data["id"] == OCTANE_GUID

    # SXM is asked about the channel by guid, for a window reaching past now
    request = fake_sxm.live_update_requests[0]
    assert request["channelId"] == OCTANE_GUID
    assert request["startTimestamp"] < request["endTimestamp"]


def test_now_playing_reads_into_live_channel_models(fake_sxm: FakeSXM) -> None:
    """Test get_now_playing data reading into XMLiveChannel models."""

    # the models read the shows and cuts straight out of the timeline
    async def scenario() -> dict[str, Any]:
        client = make_async_client(fake_sxm)
        octane = await client.get_channel("octane")
        assert octane is not None
        data = await client.get_now_playing(octane)
        await client.close_session()
        assert data is not None
        return data

    live = XMLiveChannel.from_dict(run(scenario()))
    now = datetime(2026, 12, 17, 0, 45, tzinfo=UTC)

    assert live.guid == OCTANE_GUID
    assert len(live.cut_markers) == 8
    assert len(live.song_cuts) == 6

    latest = live.get_latest_cut(now)
    assert latest is not None
    assert latest.guid == "9c3fbb83-c911-cd35-fa85-6e76218986f5"
    assert latest.time == datetime(2026, 12, 17, 0, 43, 58, 160000, tzinfo=UTC)
    assert latest.duration == timedelta(seconds=268)
    song = latest.cut
    assert isinstance(song, XMSong)
    assert song.title == "Beautiful"
    assert [artist.name for artist in song.artists] == ["Chad Gray"]
    assert song.album is not None
    assert song.album.title == "Beautiful"
    # album art comes as an absolute image server url
    assert len(song.album.arts) == 1
    art = song.album.arts[0]
    assert art.url.startswith(EDGE_IMAGE_BASE)
    assert (art.name, art.width, art.height) == ("tile_aspect_1x1", 450, 450)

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
    assert episode.time == datetime(2026, 12, 17, tzinfo=UTC)
    assert episode.duration == timedelta(hours=5)
    assert episode.episode.title == "Octane with Jose Mangin"
    show = episode.episode.show
    assert show.guid == "6d94e735-19c7-4523-8103-45083eaca96d"
    assert show.title == "Octane with Jose Mangin"
    assert [(art.name, art.width, art.height) for art in show.arts] == [
        ("tile_aspect_16x9", 3840, 2160),
        ("tile_aspect_1x1", 1920, 1920),
    ]


def test_now_playing_falls_back_to_lookaround(fake_sxm: FakeSXM) -> None:
    """Test get_now_playing falling back to the lookAround feed."""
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

    async def scenario() -> dict[str, Any] | None:
        client = make_async_client(fake_sxm)
        octane = await client.get_channel("octane")
        assert octane is not None
        data = await client.get_now_playing(octane)
        await client.close_session()
        return data

    data = run(scenario())
    # the feed's cuts stand in as timeline items
    assert data is not None
    assert [item["name"] for item in data["items"]] == ["Seeing Double"]
    live = XMLiveChannel.from_dict(data)

    assert live.guid == OCTANE_GUID
    assert live.episode_markers == []
    assert len(live.cut_markers) == 1
    cut = live.cut_markers[0]
    assert cut.guid.startswith(OCTANE_GUID)
    assert cut.time == datetime(2026, 12, 17, 0, 32, 50, 580000, tzinfo=UTC)
    # the feed does not say how long a cut runs
    assert cut.duration == timedelta(0)
    assert cut.cut.title == "Seeing Double"
    assert [artist.name for artist in cut.cut.artists] == ["Heartline"]
    assert any(url.endswith(f"{LOOKAROUND_PATH}?delta=") for url in fake_sxm.urls)


def test_now_playing_unavailable(fake_sxm: FakeSXM) -> None:
    """Test get_now_playing with nothing to report."""

    # no timeline and nothing in the lookAround feed leaves nothing to
    # report, whether SXM errors out, answers with something unexpected
    # or just has no data for the channel
    async def scenario() -> tuple[
        dict[str, Any] | None,
        dict[str, Any] | None,
        dict[str, Any] | None,
        dict[str, Any] | None,
        dict[str, Any] | None,
        dict[str, Any] | None,
    ]:
        client = make_async_client(fake_sxm)
        octane = await client.get_channel("octane")

        fake_sxm.live_update_statuses = [500, 404]
        assert octane is not None
        server_error = await client.get_now_playing(octane)
        not_found = await client.get_now_playing(octane)

        # a payload of the wrong shape, which `live_update` is not typed for
        fake_sxm.live_update = ["unexpected", "payload"]  # type: ignore[ty:invalid-assignment]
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


def test_now_playing_xtra_channel(fake_sxm: FakeSXM) -> None:
    """Test get_now_playing for an XTRA channel."""

    # XTRA channels play clips off a queue and have no live timeline
    async def scenario() -> dict[str, Any] | None:
        client = make_async_client(fake_sxm)
        nitro = await client.get_channel("nitro")
        assert nitro is not None
        data = await client.get_now_playing(nitro)
        await client.close_session()
        return data

    assert run(scenario()) is None
    assert fake_sxm.count(EDGE_LIVE_UPDATE_PATH) == 0


def test_playlist_stream(fake_sxm: FakeSXM) -> None:
    """Test get_playlist for a live channel."""
    update_handler = MagicMock()

    async def scenario() -> tuple[str | None, str | None]:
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
    update_handler.assert_called_once_with(fake_sxm.live_update)
    assert fake_sxm.count(EDGE_LIVE_UPDATE_PATH) == 0


def test_playlist_follows_live_edge(fake_sxm: FakeSXM) -> None:
    """Test get_playlist following the live edge."""

    # each call reads SXM's playlist again, so the served window moves
    # along with the broadcast
    async def scenario() -> tuple[str | None, str | None]:
        client = make_async_client(fake_sxm)
        first = await client.get_playlist("octane")
        fake_sxm.live_sequence += 3
        second = await client.get_playlist("octane")
        await client.close_session()
        return first, second

    first, second = run(scenario())

    assert first is not None
    assert "#EXT-X-MEDIA-SEQUENCE:80010" in first
    assert second is not None
    assert "#EXT-X-MEDIA-SEQUENCE:80013" in second
    assert "#EXT-X-PROGRAM-DATE-TIME:2021-07-15T01:02:06.750Z" in second
    assert segment_paths(second)[:27] == segment_paths(first)[3:]
    assert fake_sxm.count(EDGE_TUNE_PATH) == 1


def test_playlist_follows_stream_quality(fake_sxm: FakeSXM) -> None:
    """Test get_playlist following the stream quality."""

    async def scenario(quality: QualitySize) -> str | None:
        client = attach_fake(
            SXMClientAsync(quality=quality, user_agent=TEST_UA),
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


def test_playlist_falls_back_to_first_variant(fake_sxm: FakeSXM) -> None:
    """Test get_playlist falling back to the first variant."""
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

    async def scenario() -> str | None:
        client = make_async_client(fake_sxm)
        playlist = await client.get_playlist("octane")
        await client.close_session()
        return playlist

    assert run(scenario()) is not None
    assert fake_sxm.count("/v1/sig-0001/octane/enc/96k/96k_slide_long.m3u8") == 1
    assert not any("48k" in url for url in fake_sxm.urls)


def test_playlist_absolute_variant_url(fake_sxm: FakeSXM) -> None:
    """Test get_playlist with an absolute variant URL."""
    # an absolute variant entry is fetched as-is, query string included,
    # and its segments resolve next to it without the query getting in
    # the way
    fake_sxm.master_playlist = (
        b"#EXTM3U\nhttps://other-cdn.test/hls/octane/256k.m3u8?token=a/b\n"
    )

    async def scenario() -> tuple[str | None, bytes | None]:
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


def test_playlist_shorter_than_window(fake_sxm: FakeSXM) -> None:
    """Test get_playlist with a playlist shorter than the window."""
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

    async def scenario() -> str:
        client = make_async_client(fake_sxm)
        playlist = await client.get_playlist("octane")
        await client.close_session()
        assert playlist is not None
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


def test_playlist_window_keeps_keys_and_discontinuities(fake_sxm: FakeSXM) -> None:
    """Test the get_playlist window keeping keys and discontinuities."""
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

    async def scenario() -> str:
        client = make_async_client(fake_sxm)
        playlist = await client.get_playlist("octane")
        await client.close_session()
        assert playlist is not None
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


def test_playlist_unusable_bodies(fake_sxm: FakeSXM) -> None:
    """Test get_playlist with unusable playlist bodies."""

    # a 200 that is not a playlist with segments leaves nothing to serve:
    # a gateway error page, an empty playlist, a garbled sequence number
    async def scenario(body: bytes) -> str | None:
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


def test_playlist_unknown_channel(fake_sxm: FakeSXM) -> None:
    """Test get_playlist for an unknown channel."""

    async def scenario() -> str | None:
        client = make_async_client(fake_sxm)
        await client.authenticate()
        return await client.get_playlist("bogus")

    assert run(scenario()) is None
    assert fake_sxm.count(EDGE_TUNE_PATH) == 0


def test_playlist_tune_server_error(fake_sxm: FakeSXM) -> None:
    """Test get_playlist with a tune server error."""
    fake_sxm.error_paths.add(EDGE_TUNE_PATH)

    async def scenario() -> str | None:
        client = make_async_client(fake_sxm)
        await client.authenticate()
        return await client.get_playlist("octane")

    assert run(scenario()) is None


def test_playlist_unusable_tune_responses(fake_sxm: FakeSXM) -> None:
    """Test get_playlist with unusable tune responses."""

    # a gateway error page served with a 200, or a tune response without
    # stream urls, degrades to a missing playlist instead of a crash
    async def scenario(body: bytes) -> str | None:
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


def test_playlist_not_entitled(fake_sxm: FakeSXM) -> None:
    """Test get_playlist for a channel the account is not entitled to."""
    # SXM answers 403 for a channel the account's plan does not include;
    # that is not a session problem, so nothing logs in again over it
    fake_sxm.tune_statuses = [403, 403]

    async def scenario() -> tuple[str | None, str | None]:
        client = make_async_client(fake_sxm)
        await client.authenticate()
        first = await client.get_playlist("octane")
        second = await client.get_playlist("octane")
        await client.close_session()
        return first, second

    assert run(scenario()) == (None, None)
    assert fake_sxm.count(EDGE_TUNE_PATH) == 2
    assert fake_sxm.count(EDGE_REFRESH_PATH) == 1


def test_playlist_recovers_from_expired_session(fake_sxm: FakeSXM) -> None:
    """Test get_playlist recovering from an expired session."""
    # SXM can drop a session token ahead of its expiry; the 401 triggers a
    # new login and the tune goes through on the next attempt
    fake_sxm.tune_statuses = [401]

    async def scenario() -> str | None:
        client = make_async_client(fake_sxm)
        await client.authenticate()
        playlist = await client.get_playlist("octane")
        await client.close_session()
        return playlist

    assert len(segment_paths(run(scenario()))) == 30
    assert fake_sxm.count(EDGE_TUNE_PATH) == 2
    assert fake_sxm.count(EDGE_REFRESH_PATH) == 2


def test_playlist_gives_up_after_repeat_expiry(fake_sxm: FakeSXM) -> None:
    """Test get_playlist giving up after repeated session expiry."""
    # if the session keeps getting refused, the client stops retrying
    # instead of looping forever
    fake_sxm.tune_statuses = [401] * 6

    async def scenario() -> str | None:
        client = make_async_client(fake_sxm)
        await client.authenticate()
        playlist = await client.get_playlist("octane")
        await client.close_session()
        return playlist

    assert run(scenario()) is None
    assert fake_sxm.count(EDGE_TUNE_PATH) == 3


def test_playlist_master_unavailable(fake_sxm: FakeSXM) -> None:
    """Test get_playlist with unavailable master playlists."""
    # both streams' master playlists failing leaves no playlist to fetch
    fake_sxm.stream_statuses = {"primary": 500, "secondary": 500}

    async def scenario() -> str | None:
        client = make_async_client(fake_sxm)
        return await client.get_playlist("octane")

    assert run(scenario()) is None


def test_playlist_master_without_variants(fake_sxm: FakeSXM) -> None:
    """Test get_playlist with a master playlist without variants."""
    # a master playlist that advertises no variant leaves no playlist to
    # fetch
    fake_sxm.master_playlist = b"#EXTM3U\n"

    async def scenario() -> str | None:
        client = make_async_client(fake_sxm)
        return await client.get_playlist("octane")

    assert run(scenario()) is None


def test_playlist_variant_server_error(fake_sxm: FakeSXM) -> None:
    """Test get_playlist with a variant server error."""
    # the masters answer but neither stream's segment playlist does
    fake_sxm.playlist_statuses = [200, 500, 200, 500]

    async def scenario() -> str | None:
        client = make_async_client(fake_sxm)
        return await client.get_playlist("octane")

    assert run(scenario()) is None


def test_playlist_transport_error(fake_sxm: FakeSXM) -> None:
    """Test get_playlist with a transport error."""
    # an unreachable streaming CDN must degrade to a missing playlist,
    # not an exception
    fake_sxm.unreachable = {LIVE_HOST}

    async def scenario() -> str | None:
        client = make_async_client(fake_sxm)
        return await client.get_playlist("octane")

    assert run(scenario()) is None


def test_playlist_fails_over_to_secondary_stream(fake_sxm: FakeSXM) -> None:
    """Test get_playlist failing over to the secondary stream."""
    # the primary stream failing cuts over to the secondary one without
    # killing playback
    fake_sxm.stream_statuses = {"primary": 500}

    async def scenario() -> tuple[SXMClientAsync, str | None, bytes | None]:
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
    assert playlist is not None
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

    # the working stream took over for the channel, so the dead one is
    # not tried again; the client's own choice of stream stands
    assert client.primary is True
    assert fake_sxm.count("/v1/sig-0001/octane/enc/mv_long.m3u8") == 1


def test_failover_moves_only_the_failing_channel(fake_sxm: FakeSXM) -> None:
    """Test get_playlist failing over one channel and leaving the others."""

    async def scenario() -> tuple[str | None, str | None, str | None]:
        client = make_async_client(fake_sxm)
        fake_sxm.stream_statuses = {"primary": 500}
        failed_over = await client.get_playlist("octane")

        fake_sxm.stream_statuses = {}
        other = await client.get_playlist("siriusxm-turbo")
        again = await client.get_playlist("octane")
        await client.close_session()
        return failed_over, other, again

    failed_over, other, again = run(scenario())

    assert all("/secondary/" in path for path in segment_paths(failed_over))
    assert all("/primary/" in path for path in segment_paths(other))
    # the channel that failed over stays where it is
    assert all("/secondary/" in path for path in segment_paths(again))


def _secondary_playlist(first_sequence: int, segments_ahead: int) -> bytes:
    """
    Build a secondary-stream playlist with its own numbering.

    `segments_ahead` segments later than the fake primary stream.
    """
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        "#EXT-X-TARGETDURATION:10",
        f"#EXT-X-MEDIA-SEQUENCE:{first_sequence}",
        f'#EXT-X-KEY:METHOD=AES-128,URI="{EDGE_KEY_URL}{SECONDARY_KEY_ID}"',
    ]
    for index in range(LIVE_SEGMENTS):
        starts_at = LIVE_START + LIVE_SEGMENT_SECONDS * (index + segments_ahead)
        lines.append(f"#EXT-X-PROGRAM-DATE-TIME:{edge_time(starts_at, zulu=False)}")
        lines.append(f"#EXTINF:{LIVE_SEGMENT_SECONDS},")
        lines.append(f"octane_256k_1_{first_sequence + index:08d}_v3.aac")
    return ("\n".join(lines) + "\n").encode()


def test_failover_keeps_the_media_sequence_continuous(fake_sxm: FakeSXM) -> None:
    """Test get_playlist numbering segments continuously across a failover."""

    # the streams number their segments independently; a player that saw
    # the numbers jump would stall or replay the window
    async def scenario() -> tuple[str | None, str | None, str | None]:
        client = make_async_client(fake_sxm)
        primary = await client.get_playlist("octane")

        fake_sxm.stream_statuses = {"primary": 500}
        fake_sxm.segment_playlist = _secondary_playlist(500, 2)
        secondary = await client.get_playlist("octane")

        fake_sxm.segment_playlist = _secondary_playlist(501, 3)
        later = await client.get_playlist("octane")
        await client.close_session()
        return primary, secondary, later

    primary, secondary, later = run(scenario())

    assert primary is not None
    assert "#EXT-X-MEDIA-SEQUENCE:80010" in primary
    # the primary playlist ended on segment 80039; the secondary segment
    # airing at the same time is its number 537, and it keeps that number
    assert secondary is not None
    assert "#EXT-X-MEDIA-SEQUENCE:80012" in secondary
    served = parse_stream_playlist(secondary)
    assert [segment.seq for segment in served] == list(range(80012, 80042))
    assert served[27].uri.endswith("/secondary/octane_256k_1_00000537_v3.aac")
    # each segment still decrypts with the number SXM gave it
    assert [segment.iv for segment in served] == [
        number.to_bytes(16, "big") for number in range(510, 540)
    ]
    # the numbering carries on while the channel stays on the stream
    assert later is not None
    assert "#EXT-X-MEDIA-SEQUENCE:80013" in later


def test_stream_switch_without_air_times_continues_at_the_live_edge() -> None:
    """Test continue_sequence lining up the live edges without air times."""
    state = LinearPlaybackState()

    assert state.continue_sequence("primary", 100, [None, None, None]) == 0
    # the newest segment of each stream is taken as the same one
    assert state.continue_sequence("secondary", 7, [None, None, None]) == 93
    assert state.continue_sequence("secondary", 8, [None, None, None]) == 93


def test_set_primary_switches_streams(fake_sxm: FakeSXM) -> None:
    """Test set_primary switching streams."""

    async def scenario() -> tuple[SXMClientAsync, str | None, str | None, str | None]:
        client = make_async_client(fake_sxm)
        primary = await client.get_playlist("octane")

        client.set_primary(value=False)
        secondary = await client.get_playlist("octane")

        client.set_primary(value=True)
        back = await client.get_playlist("octane")
        await client.close_session()
        return client, primary, secondary, back

    client, primary, secondary, back = run(scenario())

    assert client.primary is True
    assert primary is not None
    assert f"live/{OCTANE_GUID}/primary/" in primary
    assert secondary is not None
    assert f"live/{OCTANE_GUID}/secondary/" in secondary
    assert f'URI="/key/{SECONDARY_KEY_ID}"' in secondary
    assert back == primary
    # switching streams does not tune the channel again
    assert fake_sxm.count(EDGE_TUNE_PATH) == 1


def test_stale_playlist_served_when_refresh_fails(fake_sxm: FakeSXM) -> None:
    """Test get_playlist serving the stale playlist when a refresh fails."""

    # an outage mid-stream degrades to the last playlist served instead
    # of erroring, and playback picks up where the broadcast is afterwards
    async def scenario() -> tuple[
        SXMClientAsync, str | None, str | None, str | None, str | None
    ]:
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
    assert recovered is not None
    assert "#EXT-X-MEDIA-SEQUENCE:80011" in recovered
    assert client.primary is True


def test_set_primary_drops_buffered_playlists(fake_sxm: FakeSXM) -> None:
    """Test set_primary dropping buffered playlists."""

    # switching streams by hand throws the buffered playlists away, so an
    # outage right after has nothing stale to fall back on
    async def scenario() -> str | None:
        client = make_async_client(fake_sxm)
        await client.get_playlist("octane")

        fake_sxm.stream_statuses = {"primary": 500, "secondary": 500}
        client.set_primary(value=False)
        return await client.get_playlist("octane")

    assert run(scenario()) is None


def test_playlist_use_cache_false_tunes_again(fake_sxm: FakeSXM) -> None:
    """Test get_playlist tuning again with use_cache=False."""

    async def scenario() -> str | None:
        client = make_async_client(fake_sxm)
        await client.get_playlist("octane")
        playlist = await client.get_playlist("octane", use_cache=False)
        await client.close_session()
        return playlist

    assert len(segment_paths(run(scenario()))) == 30
    assert fake_sxm.count(EDGE_TUNE_PATH) == 2
    assert fake_sxm.count("/v1/sig-0002/octane/enc/256k/256k_slide_long.m3u8") == 1


def test_playlist_survives_failed_retune(fake_sxm: FakeSXM) -> None:
    """Test get_playlist surviving a failed retune."""

    # a tune that fails while the stream urls in hand still work does not
    # interrupt playback
    async def scenario() -> str | None:
        client = make_async_client(fake_sxm)
        await client.get_playlist("octane")

        fake_sxm.error_paths.add(EDGE_TUNE_PATH)
        playlist = await client.get_playlist("octane", use_cache=False)
        await client.close_session()
        return playlist

    assert len(segment_paths(run(scenario()))) == 30
    assert fake_sxm.count("/v1/sig-0001/octane/enc/256k/256k_slide_long.m3u8") == 2


def test_playlist_retunes_before_stream_urls_lapse(
    fake_sxm: FakeSXM, clock: FakeClock
) -> None:
    """Test get_playlist retuning before the stream URLs lapse."""
    fake_sxm.stream_lifetime = 3600

    async def scenario() -> tuple[int, bytes | None]:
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


def test_playlist_retunes_when_stream_urls_are_pulled(
    fake_sxm: FakeSXM, clock: FakeClock
) -> None:
    """Test get_playlist retuning when the stream URLs are pulled."""

    # SXM can stop honoring stream urls ahead of their expiry: the last
    # playlist covers for it at first, and the channel is tuned again
    # once the last tune is half a minute back
    async def scenario() -> tuple[str | None, str | None, int, str | None]:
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
    assert recovered is not None
    assert "#EXT-X-MEDIA-SEQUENCE:80014" in recovered
    assert fake_sxm.count(EDGE_TUNE_PATH) == 2


def test_update_handler_follows_update_interval(
    fake_sxm: FakeSXM, clock: FakeClock
) -> None:
    """Test the update handler following the update interval."""
    update_handler = MagicMock()

    async def scenario() -> tuple[SXMClientAsync, float | None, int]:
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
    assert renewed is not None
    assert client.last_renew == renewed + client.update_interval + 1
    # the tune brought the first update along; the second one was asked for
    assert fake_sxm.count(EDGE_LIVE_UPDATE_PATH) == 1
    # both ways of getting it hand over the same timeline
    assert update_handler.call_args_list[0].args == (fake_sxm.live_update,)
    assert update_handler.call_args_list[1].args == (fake_sxm.live_update,)


def test_update_handler_fed_on_every_playlist_reload(
    fake_sxm: FakeSXM, clock: FakeClock
) -> None:
    """Test the update handler being fed on every playlist reload."""
    # players reload a live playlist once per segment, about every 10
    # seconds, and a song is only a few minutes long
    update_handler = MagicMock()

    async def scenario() -> None:
        client = make_async_client(fake_sxm, update_handler=update_handler)
        for _ in range(4):
            await client.get_playlist("octane")
            clock.elapsed += 9.75
        await client.close_session()

    run(scenario())

    assert update_handler.call_count == 4
    # the tune brought the first update along
    assert fake_sxm.count(EDGE_LIVE_UPDATE_PATH) == 3


def test_playlists_skip_live_data_without_update_handler(
    fake_sxm: FakeSXM, clock: FakeClock
) -> None:
    """Test get_playlist skipping live data without an update handler."""

    # nobody is listening for live channel data, so none is fetched
    async def scenario() -> SXMClientAsync:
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


def test_get_segment(fake_sxm: FakeSXM) -> None:
    """Test get_segment."""

    async def scenario() -> bytes | None:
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


def test_segment_unknown_paths(fake_sxm: FakeSXM) -> None:
    """Test get_segment with unknown paths."""

    # only paths out of a playlist the client served resolve to a segment
    async def scenario() -> list[bytes | None]:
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


def test_segment_unavailable(fake_sxm: FakeSXM) -> None:
    """Test get_segment with an unavailable segment."""
    # a CDN hiccup on a segment returns nothing rather than raising, so
    # callers can skip the bad segment
    fake_sxm.segment_status = 500

    async def scenario() -> bytes | None:
        client = make_async_client(fake_sxm)
        playlist = await client.get_playlist("octane")
        segment = await client.get_segment(segment_paths(playlist)[0])
        await client.close_session()
        return segment

    assert run(scenario()) is None


def test_segment_unreachable_retries(
    fake_sxm: FakeSXM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test get_segment retrying an unreachable segment."""
    # a dropped connection is tried again before it is given up on, so a
    # blip on the CDN does not cost the player a segment
    sleeps = []

    async def record_sleep(delay: float) -> None:
        sleeps.append(float(delay))

    # tenacity attaches the retry controller as a dynamic `.retry` attribute
    retrying = SXMClientAsync.get_segment.retry
    monkeypatch.setattr(retrying, "sleep", record_sleep)

    async def scenario() -> tuple[bool, bytes | None]:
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


def test_segment_refused_raises_and_retunes(
    fake_sxm: FakeSXM, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test get_segment raising and retuning on a refused segment."""
    # a refused segment means the stream urls lapsed: it raises right away
    # instead of retrying, and the channel's next playlist tunes it again
    sleeps = []

    async def record_sleep(delay: float) -> None:
        sleeps.append(float(delay))

    # tenacity attaches the retry controller as a dynamic `.retry` attribute
    retrying = SXMClientAsync.get_segment.retry
    monkeypatch.setattr(retrying, "sleep", record_sleep)

    async def scenario() -> tuple[bool, int, bytes | None]:
        client = make_async_client(fake_sxm)
        playlist = await client.get_playlist("octane")
        path = segment_paths(playlist)[-1]

        fake_sxm.segment_status = 403
        try:
            await client.get_segment(path)
            raised = False
        except SegmentRetrievalException:
            raised = True
        refused_requests = sum(url.endswith(".aac") for url in fake_sxm.urls)

        fake_sxm.segment_status = 200
        clock.elapsed += 30
        await client.get_playlist("octane")
        segment = await client.get_segment(path)
        await client.close_session()
        return raised, refused_requests, segment  # type: ignore[ty:unsound-return]  # segment is bytes | None from Any

    raised, refused_requests, segment = run(scenario())

    assert raised is True
    assert refused_requests == 1
    assert sleeps == []
    assert segment == SEGMENT_BODY
    assert fake_sxm.count(EDGE_TUNE_PATH) == 2
    assert fake_sxm.urls[-1].startswith(f"{LIVE_URL}/v1/sig-0002/")


def test_xtra_segment_refused_raises_and_retunes(
    fake_sxm: FakeSXM, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test get_segment raising and retuning on a refused XTRA segment."""
    # a refused clip segment lapses the clip urls: it raises right away
    # instead of retrying, the old paths stop resolving, and the channel's
    # next playlist tunes fresh clips
    sleeps = []

    async def record_sleep(delay: float) -> None:
        sleeps.append(float(delay))

    # tenacity attaches the retry controller as a dynamic `.retry` attribute
    retrying = SXMClientAsync.get_segment.retry
    monkeypatch.setattr(retrying, "sleep", record_sleep)

    async def scenario() -> tuple[bool, int, bytes | None, int, str, bytes | None]:
        client = make_async_client(fake_sxm)
        await client.authenticate()
        playlist = await client.get_playlist("nitro")
        assert playlist is not None
        path = next(
            line
            for line in playlist.split("\n")
            if line.startswith("xtra/clip-0000/") and line.endswith(".aac")
        )

        # building the playlist fetched segments to measure the clips
        measured = sum(url.endswith(".aac") for url in fake_sxm.urls)

        fake_sxm.segment_status = 403
        try:
            await client.get_segment(path)
            raised = False
        except SegmentRetrievalException:
            raised = True
        refused_requests = sum(url.endswith(".aac") for url in fake_sxm.urls)
        refused_requests -= measured

        # the lapsed clip urls are forgotten, so the old path no longer
        # resolves and no more upstream requests are made for it
        forgotten = await client.get_segment(path)
        requests_after_forgotten = sum(url.endswith(".aac") for url in fake_sxm.urls)
        requests_after_forgotten -= measured

        fake_sxm.segment_status = 200
        clock.elapsed += 130
        third = await client.get_playlist("nitro")
        assert third is not None
        fresh_path = next(
            line
            for line in third.split("\n")
            if line.startswith("xtra/clip-0003/") and line.endswith(".aac")
        )
        segment = await client.get_segment(fresh_path)
        await client.close_session()
        return (
            raised,
            refused_requests,
            forgotten,
            requests_after_forgotten,
            fresh_path,
            segment,
        )  # type: ignore[ty:unsound-return]  # segment is bytes | None from Any

    (
        raised,
        refused_requests,
        forgotten,
        requests_after_forgotten,
        fresh_path,
        segment,
    ) = run(scenario())

    assert raised is True
    assert refused_requests == 1
    assert forgotten is None
    assert requests_after_forgotten == refused_requests
    assert segment == b"clip-segment-" + fresh_path.rsplit("/", 1)[1].encode()
    assert sleeps == []
    # the initial tune, then a fresh tune once the clip urls lapsed
    assert fake_sxm.count(EDGE_TUNE_PATH) == 2


def test_reset_session_clears_credentials(fake_sxm: FakeSXM) -> None:
    """Test reset_session clearing the credentials."""

    async def scenario() -> tuple[bool, SXMClientAsync]:
        client = make_async_client(fake_sxm)
        await client.authenticate()
        was_logged_in = client.is_logged_in

        client.reset_session()
        return was_logged_in, client

    was_logged_in, client = run(scenario())

    assert was_logged_in is True
    assert client.is_logged_in is False


def test_sync_client_end_to_end(fake_sxm: FakeSXM) -> None:
    """Test SXMClient end to end."""
    update_handler = MagicMock()
    client = make_sync_client(fake_sxm)
    client.async_client.update_handler = update_handler

    assert client.login() is True
    assert client.authenticate() is True
    assert client.is_logged_in is True

    channels = client.channels
    assert len(channels) == ALL_CHANNELS
    octane = client.get_channel("octane")
    assert octane is not None
    assert octane.pretty_name == "#37 Octane"
    assert client.favorite_channels == {}
    assert client.get_channel("bogus") is None

    playlist = client.get_playlist("octane")
    assert len(segment_paths(playlist)) == 30
    assert client.get_segment(segment_paths(playlist)[0]) == SEGMENT_BODY
    assert client.get_playback_key(PRIMARY_KEY_ID) == bytes(range(16))

    octane = client.get_channel("octane")
    assert octane is not None
    assert client.get_now_playing(octane) == fake_sxm.live_update

    # the raw accessor form stays available alongside the parsed view
    assert len(client.get_channels()) == LINEAR_CHANNELS

    update_handler.assert_called_once()

    client.close_session()
    client.reset_session()


def test_close_releases_the_session(fake_sxm: FakeSXM) -> None:
    """Test close releasing the session."""

    async def scenario() -> bool:
        client = make_async_client(fake_sxm)
        await client.authenticate()

        await client.close()
        closed = client._session.closed
        await client.close()  # closing an already-closed client is safe

        return closed

    assert run(scenario()) is True


def test_sync_client_close(fake_sxm: FakeSXM) -> None:
    """Test SXMClient.close."""
    client = make_sync_client(fake_sxm)
    assert client.authenticate() is True

    client.close()
    client.close()  # closing an already-closed client is safe

    assert client.async_client._session.closed


def test_del_inside_running_loop_cleans_up(fake_sxm: FakeSXM) -> None:
    """Test session __del__ cleaning up inside a running loop."""

    # garbage collection inside async code cannot block on a running loop;
    # teardown must run on that loop instead of blowing up
    async def scenario() -> bool:
        client = make_async_client(fake_sxm)
        await client.authenticate()

        client._session.__del__()
        # let the scheduled teardown task run; it now cancels and joins the
        # metronome task before closing the session, so it takes a few hops
        for _ in range(10):
            if client._session.closed:
                break
            await asyncio.sleep(0)

        return client._session.closed

    assert run(scenario()) is True


def test_del_after_loop_closed(fake_sxm: FakeSXM) -> None:
    """Test session __del__ after its event loop closed."""
    # the normal short-script case: the client outlives its event loop
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    client = make_async_client(fake_sxm)
    loop.run_until_complete(client.authenticate())
    loop.close()

    client._session.__del__()  # must not raise despite the dead loop

    assert client._session.closed
    asyncio.set_event_loop(asyncio.new_event_loop())


def test_del_abandons_session_when_teardown_fails(fake_sxm: FakeSXM) -> None:
    """Test session __del__ abandoning the session when teardown fails."""

    # if every teardown path fails, __del__ drops the session quietly
    # instead of raising
    async def boom() -> None:
        msg = "teardown exploded"
        raise RuntimeError(msg)

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    client = make_async_client(fake_sxm)
    loop.run_until_complete(client.authenticate())
    loop.close()
    client._session.close = boom

    client._session.__del__()

    assert client._session.closed
    asyncio.set_event_loop(asyncio.new_event_loop())


def test_playlist_retries_transient_errors(fake_sxm: FakeSXM) -> None:
    """Test get_playlist retrying transient errors."""
    # one transient upstream blip should not surface to the caller
    fake_sxm.clip_failures = 1

    async def scenario() -> str | None:
        client = make_async_client(fake_sxm)
        await client.authenticate()
        playlist = await client.get_playlist("nitro")
        await client.close()
        return playlist

    playlist = run(scenario())

    # the clip that hit the blip is skipped and the next one plays
    assert playlist is not None
    assert "xtra/clip-0001/" in playlist


def test_playlist_gives_up_quickly_on_dead_upstream(
    fake_sxm: FakeSXM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test get_playlist giving up quickly on a dead upstream."""
    # a dead upstream must exhaust quickly (~4s), not hang for ~25s
    fake_sxm.clip_failures = 100
    sleeps = []

    async def record_sleep(delay: float) -> None:
        sleeps.append(float(delay))

    # tenacity attaches the retry controller as a dynamic `.retry` attribute
    retrying = SXMClientAsync.get_playlist.retry
    monkeypatch.setattr(retrying, "sleep", record_sleep)

    async def scenario() -> bool:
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


def test_sync_client_mirrors_async_state() -> None:
    """Test SXMClient mirroring its async client's state."""
    update_handler = MagicMock()
    client = SXMClient(
        quality=QualitySize.SMALL_64k,
        update_handler=update_handler,
    )

    # everything configured at construction is visible on the client
    assert client.stream_quality == QualitySize.SMALL_64k
    assert client.update_handler is update_handler
    assert client.update_interval == 5
    assert client.last_renew is None
    assert client.primary is True

    client.set_primary(value=False)
    assert client.primary is False
    client.set_primary(value=True)
    assert client.primary is True


def test_get_offset_measures_drift(fake_sxm: FakeSXM) -> None:
    """Test get_offset measuring the clock drift."""

    async def scenario() -> timedelta | None:
        # metronome off so the explicit call is the only measurement
        client = attach_fake(
            SXMClientAsync(user_agent=TEST_UA, _metronome=False),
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


def test_metronome_background_task_runs(fake_sxm: FakeSXM) -> None:
    """Test the metronome background task running."""

    async def scenario() -> tuple[asyncio.Task[None] | None, bool, timedelta | None]:
        client = make_async_client(fake_sxm)
        await client.get_channels()

        # the first API call spawned the metronome task; pump the loop
        # until the first measurement lands
        for _ in range(100):
            if client.offset is not None:
                break
            await asyncio.sleep(0)

        task = client._session._metronome_task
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


def test_metronome_task_restarts(fake_sxm: FakeSXM) -> None:
    """Test the metronome task restarting."""

    async def scenario() -> tuple[asyncio.Task[None], asyncio.Task[None] | None, bool]:
        client = make_async_client(fake_sxm)
        await client.get_channels()

        for _ in range(100):
            if client._session._metronome_task is not None:
                break
            await asyncio.sleep(0)

        old_task = client._session._metronome_task
        assert old_task is not None
        old_task.cancel()
        with contextlib.suppress(CancelledError):
            await old_task

        # any later API call notices the dead task and restarts it
        await client.get_channels()
        new_task = client._session._metronome_task
        new_task_running = new_task is not None and not new_task.done()
        await client.close_session()
        return old_task, new_task, new_task_running

    old_task, new_task, new_task_running = run(scenario())

    assert old_task.done()
    assert new_task is not old_task
    assert new_task_running


def test_metronome_disabled_for_sync_client(fake_sxm: FakeSXM) -> None:
    """Test the metronome being disabled for SXMClient."""
    client = make_sync_client(fake_sxm)
    assert client.authenticate() is True

    # the sync client turns the background metronome task off
    assert client.async_client._session._metronome_enabled is False
    assert client.async_client._session._metronome_task is None
    assert client.offset is None

    # the offset can still be measured on demand
    offset = client.get_offset()
    assert offset is not None
    assert timedelta(0) <= offset < timedelta(seconds=1)
    assert client.async_client._session._metronome_task is None


def test_sync_loop_reports_run_failure() -> None:
    """Test _SyncLoop surfacing a failure to start the portal."""
    # if anyio.run dies before the portal reports ready, the exception
    # lands on the future _ensure waits on instead of hanging forever
    loop = _SyncLoop()
    with (
        patch("sxm.api.client.anyio.run", side_effect=RuntimeError("no loop")),
        pytest.raises(RuntimeError, match="no loop"),
    ):
        loop._ensure()


def test_sync_loop_reports_run_failure_once_ready() -> None:
    """Test _SyncLoop ignoring a failure after the portal is ready."""

    # a failure after ready.done() is not reported on the future, so the
    # portal still returns
    class FakePortal:
        """Stand-in for BlockingPortal that stops immediately."""

        async def __aenter__(self) -> MagicMock:
            return MagicMock()

        async def __aexit__(self, *args: object) -> None:
            return None

        async def sleep_until_stopped(self) -> None:
            return None

    def run_and_raise(run_portal: Callable[[], Coroutine[Any, Any, None]]) -> None:
        asyncio.run(run_portal())
        msg = "late"
        raise RuntimeError(msg)

    loop = _SyncLoop()
    with (
        patch("sxm.api.client.BlockingPortal", FakePortal),
        patch("sxm.api.client.anyio.run", run_and_raise),
    ):
        portal = loop._ensure()

    assert isinstance(portal, MagicMock)


def test_set_primary_keeps_playlists_without_reset(
    fake_sxm: FakeSXM,
) -> None:
    """Test set_primary keeping buffered playlists when not resetting."""

    # reset_playlists=False moves the channel but leaves its buffered
    # playlist in place for a later outage to serve
    async def scenario() -> tuple[bool, str | None, bool]:
        client = make_async_client(fake_sxm)
        await client.get_playlist("octane")
        state = client._linear_states[OCTANE_GUID]
        playlist = state.playlist
        client.set_primary(value=False, reset_playlists=False)
        return client.primary, state.playlist, state.playlist is playlist

    primary, playlist, kept = run(scenario())
    assert primary is False
    assert playlist is not None
    assert kept is True


def test_get_segment_refused_without_state_raises(
    fake_sxm: FakeSXM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test get_segment raising on a refused segment with no state."""

    # a 401 on a path no state lists still raises SegmentRetrievalException
    async def scenario() -> bool:
        client = make_async_client(fake_sxm)
        await client.get_playlist("octane")
        fake_sxm.segment_status = 401
        # force the state-less resolution: no state, but a url
        monkeypatch.setattr(
            "sxm.api.client.linear.segment_url",
            lambda states, path: (None, "https://live.test/seg.aac"),
        )
        try:
            await client.get_segment(f"live/{OCTANE_GUID}/tertiary/0001.aac")
            raised = False
        except SegmentRetrievalException:
            raised = True
        await client.close_session()
        return raised

    assert run(scenario()) is True


def test_get_segment_refused_invalidates_xtra_state(
    fake_sxm: FakeSXM,
) -> None:
    """Test get_segment invalidating the XTRA state on a refused segment."""

    # a 403 on an XTRA segment drops the clip bases so the next playlist
    # tunes fresh urls
    async def scenario() -> tuple[bool, bool]:
        client = make_async_client(fake_sxm)
        playlist = await client.get_playlist("nitro")
        path = segment_paths(playlist)[0]
        state = client._xtra_states[NITRO_GUID]
        had_bases = bool(state.bases)
        fake_sxm.segment_status = 403
        try:
            await client.get_segment(path)
            raised = False
        except SegmentRetrievalException:
            raised = True
        await client.close_session()
        return raised, had_bases and not state.bases

    assert run(scenario()) == (True, True)


def test_segment_air_time_xtra_preferred_without_epoch(
    fake_sxm: FakeSXM,
) -> None:
    """Test segment_air_time returning None for a preferred XTRA state."""

    # the requesting channel's state lists the path but has no epoch yet,
    # so the air time is unknown even though the path is known
    async def scenario() -> float | None:
        client = make_async_client(fake_sxm)
        await client.channels
        state = XtraPlaybackState()
        state.segment_starts["xtra/clip-0000/seg.aac"] = 5.0
        client._xtra_states[NITRO_GUID] = state
        result = client.segment_air_time("xtra/clip-0000/seg.aac", channel="nitro")
        await client.close_session()
        return result

    assert run(scenario()) is None


def test_segment_air_time_xtra_fallback_without_epoch(
    fake_sxm: FakeSXM,
) -> None:
    """Test segment_air_time returning None for a fallback XTRA state."""

    # no preferred state lists the path, and the first state that does
    # has no epoch yet
    async def scenario() -> float | None:
        client = make_async_client(fake_sxm)
        state = XtraPlaybackState()
        state.segment_starts["xtra/clip-0000/seg.aac"] = 5.0
        client._xtra_states["some-guid"] = state
        result = client.segment_air_time("xtra/clip-0000/seg.aac")
        await client.close_session()
        return result

    assert run(scenario()) is None


def test_search_shows_returns_none_on_failure(
    fake_sxm: FakeSXM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test search_shows returning None when SXM cannot be searched."""

    async def _none(
        session: SXMSession, query: str, *, episodes_only: bool = False
    ) -> None:
        return None

    monkeypatch.setattr("sxm.api.client.shows.search", _none)

    async def scenario() -> list[dict[str, Any]] | None:
        client = make_async_client(fake_sxm)
        result = await client.search_shows("octane")
        await client.close_session()
        return result

    assert run(scenario()) is None


def test_search_episodes_returns_none_on_failure(
    fake_sxm: FakeSXM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test search_episodes returning None when SXM cannot be searched."""

    async def _none(
        session: SXMSession, query: str, *, episodes_only: bool = False
    ) -> None:
        return None

    monkeypatch.setattr("sxm.api.client.shows.search", _none)

    async def scenario() -> list[dict[str, Any]] | None:
        client = make_async_client(fake_sxm)
        result = await client.search_episodes("octane")
        await client.close_session()
        return result

    assert run(scenario()) is None


def test_get_show_episodes_returns_none_when_page_missing(
    fake_sxm: FakeSXM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test get_show_episodes returning None when the page is missing."""

    async def _none(session: SXMSession, show_id: str) -> None:
        return None

    monkeypatch.setattr("sxm.api.client.shows.get_show_page", _none)

    async def scenario() -> list[dict[str, Any]] | None:
        client = make_async_client(fake_sxm)
        result = await client.get_show_episodes("show-1")
        await client.close_session()
        return result

    assert run(scenario()) is None


def test_get_episode_returns_none_when_entity_missing(
    fake_sxm: FakeSXM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test get_episode returning None when the page has no entity."""

    async def _page(session: SXMSession, episode_id: str) -> dict[str, Any]:
        return {"page": {}}

    monkeypatch.setattr("sxm.api.client.shows.get_episode_page", _page)

    async def scenario() -> dict[str, Any] | None:
        client = make_async_client(fake_sxm)
        result = await client.get_episode("episode-1")
        await client.close_session()
        return result

    assert run(scenario()) is None


def test_get_episode_segment_resolves_playlist_first(
    fake_sxm: FakeSXM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test get_episode_segment resolving the playlist when needed."""
    # a segment request beating the playlist request resolves the playlist
    # first, giving the segment a directory to fetch from
    calls: list[str] = []

    async def _playlist(
        session: SXMSession,
        state: EpisodePlaybackState,
        episode_id: str,
        *,
        quality: QualitySize,
    ) -> str:
        calls.append(episode_id)
        state.directory = "https://episodes.test/episode-1"
        return "#EXTM3U"

    async def _segment(
        session: SXMSession, state: EpisodePlaybackState, name: str
    ) -> bytes:
        return b"segment"

    monkeypatch.setattr("sxm.api.client.episode.get_playlist", _playlist)
    monkeypatch.setattr("sxm.api.client.episode.get_segment", _segment)

    async def scenario() -> tuple[bytes | None, list[str]]:
        client = make_async_client(fake_sxm)
        result = await client.get_episode_segment("episode-1", "seg.aac")
        await client.close_session()
        return result, calls

    assert run(scenario()) == (b"segment", ["episode-1"])


def test_get_episode_segment_range_resolves_playlist_first(
    fake_sxm: FakeSXM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test get_episode_segment_range resolving the playlist when needed."""
    calls: list[str] = []

    async def _playlist(
        session: SXMSession,
        state: EpisodePlaybackState,
        episode_id: str,
        *,
        quality: QualitySize,
    ) -> str:
        calls.append(episode_id)
        state.directory = "https://episodes.test/episode-1"
        return "#EXTM3U"

    async def _range(
        session: SXMSession, state: EpisodePlaybackState, name: str, range_header: str
    ) -> tuple[bytes, int]:
        return b"part", 16

    monkeypatch.setattr("sxm.api.client.episode.get_playlist", _playlist)
    monkeypatch.setattr("sxm.api.client.episode.get_segment_range", _range)

    async def scenario() -> tuple[tuple[bytes, int] | None, list[str]]:
        client = make_async_client(fake_sxm)
        result = await client.get_episode_segment_range(
            "episode-1", "seg.aac", "bytes=0-3"
        )
        await client.close_session()
        return result, calls

    assert run(scenario()) == ((b"part", 16), ["episode-1"])


def test_update_live_returns_without_handler(fake_sxm: FakeSXM) -> None:
    """Test _update_live returning early when no handler is set."""

    # with no update_handler the refresh stamps last_update and stops,
    # never fetching live metadata
    async def scenario() -> float | None:
        client = make_async_client(fake_sxm)
        await client.authenticate()
        state = LinearPlaybackState()
        channel = await client.get_channel("octane")
        assert channel is not None
        await client._update_live(state, channel, None)
        await client.close_session()
        return state.last_update

    assert run(scenario()) is not None


def test_sync_client_delegates_async_calls(fake_sxm: FakeSXM) -> None:
    """Test SXMClient delegating the one-line async wrappers."""
    client = make_sync_client(fake_sxm)
    async_client = client.async_client

    def _coro(result: T) -> Coroutine[Any, Any, T]:
        async def _run() -> T:
            return result

        return _run()

    async_client.get_playback_key = lambda key_id: _coro(b"key")  # type: ignore[ty:invalid-assignment]
    async_client.search_shows = lambda query: _coro([{"show": query}])  # type: ignore[ty:invalid-assignment]
    async_client.search_episodes = lambda query: _coro([{"episode": query}])  # type: ignore[ty:invalid-assignment]
    channel = MagicMock()
    async_client.get_channel_shows = lambda c: _coro([{"channel": c}])  # type: ignore[ty:invalid-assignment]
    async_client.get_channel_episodes = lambda c: _coro([{"channel": c}])  # type: ignore[ty:invalid-assignment]
    async_client.get_show = lambda show_id: _coro({"show": show_id})  # type: ignore[ty:invalid-assignment]
    async_client.get_show_episodes = lambda show_id: _coro([{"show": show_id}])  # type: ignore[ty:invalid-assignment]
    async_client.get_episode = lambda episode_id: _coro({"episode": episode_id})  # type: ignore[ty:invalid-assignment]
    async_client.get_episode_playlist = lambda episode_id: _coro(f"# {episode_id}")  # type: ignore[ty:invalid-assignment]
    async_client.get_episode_segment = lambda episode_id, name: _coro(b"seg")  # type: ignore[ty:invalid-assignment]
    async_client.get_episode_segment_range = (  # type: ignore[ty:invalid-assignment]
        lambda episode_id, name, range_header: _coro((b"part", 16))
    )
    async_client.get_channel = lambda name: _coro(f"channel:{name}")  # type: ignore[ty:invalid-assignment]

    assert client.get_playback_key("key-1") == b"key"
    assert client.search_shows("octane") == [{"show": "octane"}]
    assert client.search_episodes("octane") == [{"episode": "octane"}]
    assert client.get_channel_shows(channel) == [{"channel": channel}]
    assert client.get_channel_episodes(channel) == [{"channel": channel}]
    assert client.get_show("show-1") == {"show": "show-1"}
    assert client.get_show_episodes("show-1") == [{"show": "show-1"}]
    assert client.get_episode("episode-1") == {"episode": "episode-1"}
    assert client.get_episode_playlist("episode-1") == "# episode-1"
    assert client.get_episode_segment("episode-1", "seg.aac") == b"seg"
    assert client.get_episode_segment_range("episode-1", "seg.aac", "bytes=0-3") == (
        b"part",
        16,
    )
    assert client.get_channel("octane") == "channel:octane"


def test_sync_iter_xtra_channels_drains_async_generator(
    fake_sxm: FakeSXM,
) -> None:
    """Test SXMClient.iter_xtra_channels draining the async generator."""
    client = make_sync_client(fake_sxm)

    async def _iter(
        max_attempts: int = 5,
        channel_type: str | None = None,
        sort: str | None = None,
    ) -> AsyncGenerator[dict[str, Any]]:
        yield {"channel": "a"}
        yield {"channel": "b"}

    client.async_client.iter_xtra_channels = _iter
    assert list(client.iter_xtra_channels()) == [{"channel": "a"}, {"channel": "b"}]


def test_search_shows_returns_entities_on_success(
    fake_sxm: FakeSXM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test search_shows returning entities on success."""

    async def _search(
        session: SXMSession, query: str, *, episodes_only: bool = False
    ) -> dict[str, Any]:
        return {"items": []}

    monkeypatch.setattr("sxm.api.client.shows.search", _search)

    async def scenario() -> list[dict[str, Any]] | None:
        client = make_async_client(fake_sxm)
        result = await client.search_shows("octane")
        await client.close_session()
        return result

    assert run(scenario()) == []


def test_search_episodes_returns_entities_on_success(
    fake_sxm: FakeSXM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test search_episodes returning entities on success."""

    async def _search(
        session: SXMSession, query: str, *, episodes_only: bool = False
    ) -> dict[str, Any]:
        return {"items": []}

    monkeypatch.setattr("sxm.api.client.shows.search", _search)

    async def scenario() -> list[dict[str, Any]] | None:
        client = make_async_client(fake_sxm)
        result = await client.search_episodes("octane")
        await client.close_session()
        return result

    assert run(scenario()) == []


def test_get_channel_shows_and_episodes_delegate(
    fake_sxm: FakeSXM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test get_channel_shows and get_channel_episodes delegating."""
    seen: list[tuple[str, str, str]] = []

    async def _catalog(
        session: SXMSession, channel_type: str, guid: str, kind: str
    ) -> list[dict[str, Any]]:
        seen.append((channel_type, guid, kind))
        return [{"kind": kind}]

    monkeypatch.setattr("sxm.api.client.shows.get_channel_catalog", _catalog)

    async def scenario() -> tuple[
        list[dict[str, Any]] | None, list[dict[str, Any]] | None
    ]:
        client = make_async_client(fake_sxm)
        channel = await client.get_channel("octane")
        assert channel is not None
        shows = await client.get_channel_shows(channel)
        episodes = await client.get_channel_episodes(channel)
        await client.close_session()
        return shows, episodes

    shows, episodes = run(scenario())
    assert shows == [{"kind": "show"}]
    assert episodes == [{"kind": "episode-audio"}]
    assert seen[0][0] == "channel-linear"
    assert seen[0][2] == "show"
    assert seen[1][2] == "episode-audio"


def test_get_show_returns_page_entity(
    fake_sxm: FakeSXM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test get_show returning the page entity."""

    async def _page(session: SXMSession, show_id: str) -> dict[str, Any]:
        return {"page": {"entity": {"id": show_id}}}

    monkeypatch.setattr("sxm.api.client.shows.get_show_page", _page)

    async def scenario() -> dict[str, Any] | None:
        client = make_async_client(fake_sxm)
        result = await client.get_show("show-1")
        await client.close_session()
        return result

    assert run(scenario()) == {"id": "show-1"}


def test_get_show_episodes_returns_entities_on_success(
    fake_sxm: FakeSXM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test get_show_episodes returning entities on success."""

    async def _page(session: SXMSession, show_id: str) -> dict[str, Any]:
        return {
            "page": {
                "containers": [
                    {
                        "sets": [
                            {
                                "items": [
                                    {
                                        "entity": {
                                            "id": "e1",
                                            "type": "episode-audio",
                                        }
                                    }
                                ]
                            }
                        ]
                    }
                ]
            }
        }

    monkeypatch.setattr("sxm.api.client.shows.get_show_page", _page)

    async def scenario() -> list[dict[str, Any]] | None:
        client = make_async_client(fake_sxm)
        result = await client.get_show_episodes("show-1")
        await client.close_session()
        return result

    assert run(scenario()) == [{"entity": {"id": "e1", "type": "episode-audio"}}]


def test_get_episode_returns_entity_and_metadata(
    fake_sxm: FakeSXM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test get_episode returning the entity and tuned metadata."""

    async def _page(session: SXMSession, episode_id: str) -> dict[str, Any]:
        return {"page": {"entity": {"id": episode_id}}}

    async def _ensure(
        session: SXMSession, state: EpisodePlaybackState, episode_id: str
    ) -> dict[str, Any]:
        return {"tuned": episode_id}

    monkeypatch.setattr("sxm.api.client.shows.get_episode_page", _page)
    monkeypatch.setattr("sxm.api.client.episode.ensure_tuned", _ensure)

    async def scenario() -> dict[str, Any] | None:
        client = make_async_client(fake_sxm)
        result = await client.get_episode("episode-1")
        await client.close_session()
        return result

    assert run(scenario()) == {
        "entity": {"id": "episode-1"},
        "metadata": {"tuned": "episode-1"},
    }


def test_get_episode_playlist_delegates(
    fake_sxm: FakeSXM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test get_episode_playlist delegating to episode.get_playlist."""

    async def _playlist(
        session: SXMSession,
        state: EpisodePlaybackState,
        episode_id: str,
        *,
        quality: QualitySize,
    ) -> str:
        return f"# {episode_id}"

    monkeypatch.setattr("sxm.api.client.episode.get_playlist", _playlist)

    async def scenario() -> str | None:
        client = make_async_client(fake_sxm)
        result = await client.get_episode_playlist("episode-1")
        await client.close_session()
        return result

    assert run(scenario()) == "# episode-1"


def test_get_episode_segment_uses_existing_directory(
    fake_sxm: FakeSXM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test get_episode_segment skipping playlist resolution."""
    calls: list[str] = []

    async def _playlist(
        session: SXMSession,
        state: EpisodePlaybackState,
        episode_id: str,
        *,
        quality: QualitySize,
    ) -> str:
        calls.append(episode_id)
        return "#EXTM3U"

    async def _segment(
        session: SXMSession, state: EpisodePlaybackState, name: str
    ) -> bytes:
        return b"segment"

    monkeypatch.setattr("sxm.api.client.episode.get_playlist", _playlist)
    monkeypatch.setattr("sxm.api.client.episode.get_segment", _segment)

    async def scenario() -> tuple[bytes | None, list[str]]:
        client = make_async_client(fake_sxm)
        state = client._episode_states.setdefault("episode-1", EpisodePlaybackState())
        state.directory = "https://episodes.test/episode-1"
        result = await client.get_episode_segment("episode-1", "seg.aac")
        await client.close_session()
        return result, calls

    assert run(scenario()) == (b"segment", [])


def test_get_episode_segment_range_uses_existing_directory(
    fake_sxm: FakeSXM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test get_episode_segment_range skipping playlist resolution."""
    calls: list[str] = []

    async def _playlist(
        session: SXMSession,
        state: EpisodePlaybackState,
        episode_id: str,
        *,
        quality: QualitySize,
    ) -> str:
        calls.append(episode_id)
        return "#EXTM3U"

    async def _range(
        session: SXMSession, state: EpisodePlaybackState, name: str, range_header: str
    ) -> tuple[bytes, int]:
        return b"part", 16

    monkeypatch.setattr("sxm.api.client.episode.get_playlist", _playlist)
    monkeypatch.setattr("sxm.api.client.episode.get_segment_range", _range)

    async def scenario() -> tuple[tuple[bytes, int] | None, list[str]]:
        client = make_async_client(fake_sxm)
        state = client._episode_states.setdefault("episode-1", EpisodePlaybackState())
        state.directory = "https://episodes.test/episode-1"
        result = await client.get_episode_segment_range(
            "episode-1", "seg.aac", "bytes=0-3"
        )
        await client.close_session()
        return result, calls

    assert run(scenario()) == ((b"part", 16), [])


def test_segment_air_time_live_unknown_returns_none(
    fake_sxm: FakeSXM,
) -> None:
    """Test segment_air_time returning None for an unknown live path."""

    # a live path whose state is missing falls through to the final return
    async def scenario() -> float | None:
        client = make_async_client(fake_sxm)
        result = client.segment_air_time("other/seg.aac")
        await client.close_session()
        return result

    assert run(scenario()) is None


def test_update_live_with_handler_and_live_data(
    fake_sxm: FakeSXM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test _update_live handing live data to the update handler."""

    # the handler is called with the completed timeline when live data
    # is supplied, covering the 1011->exit branch's other side
    async def scenario() -> bool:
        handler = MagicMock()
        client = make_async_client(fake_sxm, update_handler=handler)
        await client.authenticate()
        state = LinearPlaybackState()
        channel = await client.get_channel("octane")
        assert channel is not None
        live = {"items": [{"id": "cut-1"}]}
        await client._update_live(state, channel, live)
        await client.close_session()
        return handler.called

    assert run(scenario()) is True


def test_update_live_skips_handler_when_data_missing(
    fake_sxm: FakeSXM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test _update_live skipping the handler when data is None."""

    # when the completed timeline is empty, data is None and the handler
    # is not called
    async def _none(
        session: SXMSession, channel: XMChannel, live: dict[str, Any]
    ) -> None:
        return None

    monkeypatch.setattr("sxm.api.client.now_playing.complete_timeline", _none)

    async def scenario() -> bool:
        handler = MagicMock()
        client = make_async_client(fake_sxm, update_handler=handler)
        await client.authenticate()
        state = LinearPlaybackState()
        channel = await client.get_channel("octane")
        assert channel is not None
        await client._update_live(state, channel, {"items": [{"id": "cut-1"}]})
        await client.close_session()
        return handler.called

    assert run(scenario()) is False
