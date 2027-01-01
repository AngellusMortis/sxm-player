"""Provide the SXM proxy server worker."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from asyncio.exceptions import CancelledError
from functools import lru_cache
from time import monotonic
from typing import (
    TYPE_CHECKING,
    Any,
    override,
)

from aiohttp import web
from ua_parser import user_agent_parser

from sxm import (
    DOCS_URL,
    QualitySize,
    SXMClient,
    XMChannel,
    make_apis,
    make_http_dispatcher,
)
from sxm.api.http import proxy_match
from sxm.api.routing import trailing_slash_middleware
from sxm.api.session import METRONOME_INTERVAL
from sxm.player.event_queue import EventMessage, EventTypes
from sxm.player.signals import TerminateInterrupt

from .base import InterruptableWorker

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine

__all__ = ["ServerWorker"]

# live/<stream>/<name>: the channel sits in the second path part
_SEGMENT_PATH_PARTS = 2

# SXM live HLS segments run ~9.75s each (#EXTINF:9.75, target duration 10);
# XTRA stitched playlists run ~10s segments. A streaming client fetches a
# segment every nominal window, so a stream is declared stopped once slightly
# more than one window passes without a fetch
LIVE_SEGMENT_SECONDS = 9.75
XTRA_SEGMENT_SECONDS = 10.0
DISCONNECT_AFTER_SEGMENTS = 1.1

# a streaming client also re-requests its playlist about once per
# target-duration window, and those polls renew an active stream's
# disconnect timer: segment fetches land in bursts (one playlist rotation
# can hand a client several at once) while only the poll cadence is steady,
# so the poll window carries extra headroom for reload jitter
PLAYLIST_POLL_HEADROOM = 1.5
# the poll window for a response that carries no playlist to size it from
PLAYLIST_POLL_DISCONNECT_SECONDS = (
    max(LIVE_SEGMENT_SECONDS, XTRA_SEGMENT_SECONDS) * PLAYLIST_POLL_HEADROOM
)
TARGET_DURATION_RE = re.compile(rb"^#EXT-X-TARGETDURATION:(\d+)", re.MULTILINE)

# how long an xtra segment name fetched with a playlist is remembered for
# attribution; a stitched playlist rotates its segments out well inside this
SEGMENT_CHANNEL_TTL_SECONDS = 60.0

# ffmpeg's HLS client sends `Lavf/<libavformat version>` as its user agent
FFMPEG_USER_AGENT_PREFIX = "Lavf/"


@lru_cache(maxsize=50)
def _describe_user_agent(user_agent: str) -> str:
    """
    Summarizes a client's user agent for the stream logs.

    A user agent always parses to the same description, so results are
    cached; the bound keeps clients cycling garbage user agents from
    growing the cache indefinitely.
    """
    # ua_parser cannot make sense of ffmpeg's `Lavf/...` agent, so recognize

    # it explicitly and report it as the ffmpeg client type with its
    # libavformat version
    prefix_length = len(FFMPEG_USER_AGENT_PREFIX)
    if user_agent[:prefix_length].lower() == FFMPEG_USER_AGENT_PREFIX.lower():
        version = user_agent[prefix_length:]
        return f"ffmpeg {version}" if version else "ffmpeg"

    parsed = user_agent_parser.Parse(user_agent)
    bits = []
    agent = parsed["user_agent"]
    if agent["family"] not in ("", "Other") and agent["major"]:
        bits.append(f"{agent['family']} {agent['major']}")
    os_family = parsed["os"]["family"]
    if os_family and os_family != "Other":
        bits.append(os_family)
    device_family = parsed["device"]["family"]
    if device_family and device_family != "Other":
        bits.append(device_family)

    return ", ".join(bits) or user_agent or "unknown client"


def _channel_from_segment_path(segment_path: str) -> str | None:
    """
    Channel embedded in a live HLS segment path.

    Live segment paths carry their channel as the path element right after
    the live prefix (live/<channel>/...), so attributing a live segment
    fetch needs no per-client state and cannot be fooled by other clients on
    the same IP and user agent.
    """
    if not segment_path.startswith("live/"):
        # xtra segment paths (xtra/<stream>/<name>) do not embed a channel
        return None

    parts = segment_path.split("/")
    if len(parts) > _SEGMENT_PATH_PARTS and parts[1]:
        return parts[1]
    return None


def _poll_disconnect_seconds(response: object) -> float:
    """
    Seconds a stream stays attached after a playlist poll.

    A client waits up to one target duration before it reloads its
    playlist: a client waits out the last listed segment, and a stitched
    XTRA playlist lists the long final segment some clips end on (close
    to 20s). The window therefore follows the target duration of the
    playlist the poll was served, and falls back to the nominal window
    for a response that is not a playlist.
    """
    body = getattr(response, "body", None)

    match = TARGET_DURATION_RE.search(body) if isinstance(body, bytes) else None
    if match is None:
        return PLAYLIST_POLL_DISCONNECT_SECONDS
    return int(match.group(1)) * PLAYLIST_POLL_HEADROOM


class ServerWorker(InterruptableWorker):
    """SXM Client proxy server for `sxm player` to interface with."""

    NAME = "sxm"

    # authenticating and pulling the full channel catalog before the proxy
    # accepts clients takes far longer than the default startup wait; this
    # only bounds a hung startup, readiness itself is the startup event
    STARTUP_TIMEOUT = 60.0

    _ip: str
    _port: int
    _precache: bool
    sxm: SXMClient
    # channel each client most recently tuned, from its playlist requests;
    # a last-resort fallback for segment fetches whose name is not
    # known. Keyed by IP and user agent so clients sharing an IP stay distinct
    _playlist_channels: dict[tuple[str, str], str]
    # segment path -> (channel, monotonic of the playlist that carried it).
    # Most segment paths carry no channel of their own (stitched xtra paths,
    # token-style live paths), so serving a playlist records the channels
    # its segments belong to; live paths that embed their channel are parsed
    # straight from the path instead
    _segment_channels: dict[str, tuple[str, float]]
    # (IP, user agent, channel) -> pending disconnect timer for that stream.
    # Each segment fetch or playlist poll extends the stream's disconnect
    # deadline, so the timer only fires once the client stops fetching
    # entirely
    _active_streams: dict[tuple[str, str, str], asyncio.Task[None]]
    # (IP, user agent, channel) -> monotonic time the stream's disconnect
    # timer fires. Deadlines only ever extend: a playlist poll renews at a
    # longer window than the segment touch that follows it by ~40ms, and
    # rescheduling on the shorter window would let a normal fetch-gap
    # (~12s with upstream latency jitter) fire a bogus disconnect
    _stream_deadlines: dict[tuple[str, str, str], float]
    # lowercased channel key (guid, id, name, number) -> catalog channel
    # id. Live segment paths name their channel by guid while playlists and
    # continuous-stream files use the id, so every channel key is folded
    # onto the catalog id before use: one physical stream gets one key and
    # the logs show the catalog id
    _channel_name_map: dict[str, str]
    # channel -> (radio epoch, monotonic time) of the last anchor broadcast.
    # A segment's air time is only shipped when its implied drift from the
    # last broadcast exceeds a second, so a steady stream does not spam
    # anchors while a genuine discontinuity (re-tune, upstream re-sync)
    # re-anchors the stream file
    _last_anchors: dict[str, tuple[float, float]]

    def __init__(
        self,
        port: int,
        ip: str,
        quality: QualitySize,
        precache: bool,  # noqa: FBT001  # forwarded positionally through Worker
        *args: Any,
        refresh_owner: bool = True,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)

        self._port = port
        self._ip = ip
        self._precache = precache

        self._playlist_channels = {}
        self._segment_channels = {}
        self._active_streams = {}
        self._stream_deadlines = {}
        self._channel_name_map = {}
        self._last_anchors = {}

        self.sxm = SXMClient(
            quality=quality,
            update_handler=self._make_update_handler(),
            channel_cache=True,
            channel_cache_scope="http",
            refresh_owner=refresh_owner,
        )

    def _make_update_handler(self) -> Callable[[dict[str, Any]], None]:
        """
        Return update handler to be called by.

        `SXMClient.get_playlist` when a HLS playlist updates.
        """

        def update_handler(data: dict[str, Any]) -> None:
            self.push_event(EventMessage(self.name, EventTypes.UPDATE_METADATA, data))

        return update_handler

    async def send_channel_list(self) -> None:
        # xtra_channels=True matches what the proxy serves at /api/channels/,
        # so the startup lineup and the status worker's refreshes agree
        """Send the channel list to the client."""
        channels = await self.sxm.async_client.get_channels(xtra_channels=True)
        self._index_channels(channels)

        self.push_event(EventMessage(self.name, EventTypes.UPDATE_CHANNELS, channels))

    def _index_channels(self, channels: list[Any]) -> None:
        """Build the channel-key lookup from the raw SXM catalog."""
        name_map: dict[str, str] = {}
        for raw_channel in channels or []:
            channel = XMChannel.from_dict(raw_channel)
            for name in channel.normalized_names:
                name_map[name] = channel.id
        self._channel_name_map = name_map

    def _canonical_channel(self, channel: str) -> str:
        """
        Catalog id for a channel key, or the key unchanged.

        Live segment paths name their channel by guid while playlist files
        and continuous-stream files use the id, so keys are normalized
        before they identify a stream or reach the logs.
        """
        return self._channel_name_map.get(channel.lower(), channel)

    def _note_playlist_request(
        self, remote: str, user_agent: str, channel_id: str, response: object
    ) -> None:
        # remember which channel a client tuned; playlist requests alone do
        # not mean the client is streaming
        self._playlist_channels[(remote, user_agent)] = channel_id

        # but a client still polling a channel's playlist is attached to that
        # stream, so an active stream's disconnect timer is renewed; polling
        # alone never starts one, since players preload playlists they never
        # play
        stream = (remote, user_agent, channel_id)
        if stream in self._active_streams:
            self._touch_stream(stream, _poll_disconnect_seconds(response))

    def _note_playlist_segments(self, channel_id: str, response: object) -> None:
        # most segment paths carry no channel of their own (stitched xtra
        # paths), so record each segment name the playlist handed to the
        # client; paths that do embed a channel are attributed from the
        # path first
        body = getattr(response, "body", None)
        if not isinstance(body, bytes):
            # a non-playlist response (an error, a test stub) has no segments
            return

        now = monotonic()
        for line in body.decode("utf-8", "ignore").split("\n"):
            segment = line.strip().split("?", 1)[0]
            if segment.endswith(".aac"):
                self._segment_channels[segment] = (channel_id, now)

        # forget segments no playlist has carried recently; they cannot be
        # legitimately requested anymore
        for segment, (_, seen) in list(self._segment_channels.items()):
            if now - seen > SEGMENT_CHANNEL_TTL_SECONDS:
                del self._segment_channels[segment]

    def _segment_channel(self, segment_path: str) -> str | None:
        """Channel whose playlist most recently carried the segment."""
        entry = self._segment_channels.get(segment_path)
        if entry is None:
            return None

        channel, seen = entry
        if monotonic() - seen > SEGMENT_CHANNEL_TTL_SECONDS:
            # the segment aged out of every live playlist; a client fetching
            # it now is replaying something stale, so attribute nothing
            del self._segment_channels[segment_path]
            return None
        return channel

    def _note_segment_request(
        self, remote: str, user_agent: str, segment_path: str
    ) -> None:
        # a segment path that embeds its channel attributes straight from the
        # path; otherwise the channel comes from the playlist body that
        # carried the segment, and the tuned channel is only a fallback for
        # segments the proxy never saw in a playlist body
        channel = self._canonical_channel(
            _channel_from_segment_path(segment_path)
            or self._segment_channel(segment_path)
            or self._playlist_channels.get((remote, user_agent))
            or "unknown channel"
        )
        nominal = (
            XTRA_SEGMENT_SECONDS
            if segment_path.startswith("xtra/")
            else LIVE_SEGMENT_SECONDS
        )

        stream = (remote, user_agent, channel)
        if stream not in self._active_streams:
            self._log.info(
                f"client {remote} started streaming channel {channel} "
                f"({_describe_user_agent(user_agent)})"
            )
        self._touch_stream(stream, nominal * DISCONNECT_AFTER_SEGMENTS)

    def _touch_stream(
        self, stream: tuple[str, str, str], disconnect_after: float
    ) -> None:
        """
        Extend a stream's disconnect deadline, never shortens it.

        Fetch activity lands in bursts (a playlist poll and its segment
        touch ~40ms apart, several segments in one rotation), each with its
        own window. A touch that re-arms an earlier deadline would let one
        burst's short window override a preceding long one, so only a
        deadline further in the future than the current one reschedules
        the timer.
        """
        now = monotonic()

        deadline = self._stream_deadlines.get(stream, 0.0)
        new_deadline = now + disconnect_after
        if stream in self._active_streams and new_deadline <= deadline:
            return

        timer = self._active_streams.get(stream)
        if timer is not None:
            timer.cancel()
        self._stream_deadlines[stream] = new_deadline
        self._active_streams[stream] = asyncio.ensure_future(
            self._stream_disconnect_timer(stream, disconnect_after)
        )

    def _on_segment_air(
        self, segment_path: str, radio_epoch: float, channel_id: str | None = None
    ) -> None:
        """
        Ships a stream-file anchor for a served segment when it moved.

        The segment's wall-clock air time plus the local monotonic read
        imply where the stream file's position 0 sits in radio time. That
        relationship is stable while a stream plays straight through, so
        only an anchor whose implied drift exceeds a second is broadcast;
        that catches a re-tune or upstream resync without flooding the
        state on every served segment.

        The channel comes from the segment path when it embeds one, then
        from the requesting URL channel, then from the playlist-content
        attribution.
        """
        raw = (
            _channel_from_segment_path(segment_path)
            or channel_id
            or self._segment_channel(segment_path)
        )
        if raw is None:
            return

        channel = self._canonical_channel(raw)
        now = monotonic()
        last = self._last_anchors.get(channel)
        if last is not None:
            implied_change = (radio_epoch - last[0]) - (now - last[1])
            if abs(implied_change) <= 1.0:
                return

        self._last_anchors[channel] = (radio_epoch, now)
        self.push_event(
            EventMessage(
                self.name,
                EventTypes.UPDATE_STREAM_ANCHOR,
                (channel, radio_epoch, now),
            )
        )

    def _disconnect_stream(self, stream: tuple[str, str, str]) -> None:
        # a late timer firing after a shutdown teardown must not re-add or
        # re-log the stream
        self._stream_deadlines.pop(stream, None)
        if self._active_streams.pop(stream, None) is None:
            return

        remote, user_agent, channel = stream
        self._log.info(
            f"client {remote} stopped streaming channel {channel} "
            f"({_describe_user_agent(user_agent)})"
        )

    async def _stream_disconnect_timer(
        self, stream: tuple[str, str, str], disconnect_after: float
    ) -> None:
        """Declare a stream stopped once the client goes quiet."""
        await asyncio.sleep(disconnect_after)
        self._disconnect_stream(stream)

    async def _sxm_client_ctx(self, _app: web.Application) -> AsyncIterator[None]:
        """
        Aiohttp cleanup context that authenticates the SXM session, ships.

        the startup channel list, runs the metronome offset poller
        alongside the HTTP server, then releases the SXM client session
        while the event loop is still alive.
        """
        # authenticating here puts every request of the shared HTTP session

        # on this loop: a connection opened on the sync client's loop cannot
        # be awaited here
        #
        # everything before the yield runs during app startup, before the
        # listener accepts requests, so the client is authenticated and the
        # lineup is out by the time any client connects
        try:
            await self.sxm.async_client.authenticate()
        except Exception:
            self._log.exception("SXM authentication failed")
            raise

        await self.send_channel_list()

        self._log.info(f"{self.name} has started on http://{self._ip}:{self._port}")
        self._log.info(f"API docs: http://{self._ip}:{self._port}{DOCS_URL}")

        # the client is ready: authenticated and the lineup shipped. This is
        # the startup event the parent waits on, making readiness event
        # driven instead of a fixed timer
        self.startup_event.set()

        tasks = [asyncio.ensure_future(self._metronome_loop())]
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
                with contextlib.suppress(CancelledError):
                    await task

            # streams still live at shutdown never fire their disconnect log
            timers = list(self._active_streams.values())
            self._active_streams.clear()
            self._stream_deadlines.clear()
            for timer in timers:
                timer.cancel()
                with contextlib.suppress(CancelledError):
                    await timer

            # close inside the still-running loop; the sync `close()` shim
            # would run on the already-closed loop after `run_app` returns
            await self.sxm.async_client.close()

    async def _metronome_loop(self) -> None:
        """
        Periodically measures the server clock offset and ships it to.

        the runner state.

        The sync client's own metronome task is disabled by design, so the
        poller runs here on the aiohttp loop that already serves the proxy.
        """
        while True:
            try:
                offset = await self.sxm.async_client.get_offset()
            except Exception:  # noqa: BLE001
                # transient network/API failures must not kill the poller;
                # cancellation (a BaseException) still propagates
                self._log.warning("Metronome offset refresh failed", exc_info=True)
            else:
                if offset is not None:
                    self.push_event(
                        EventMessage(self.name, EventTypes.UPDATE_OFFSET, offset)
                    )

            await asyncio.sleep(METRONOME_INTERVAL)

    def _wrap_with_stream_tracking(
        self,
        handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    ) -> Callable[[web.Request], Coroutine[Any, Any, web.StreamResponse]]:
        """
        Wrap the proxy handler with streaming-client lifecycle logging.

        Only the unified `/api/channels/` API's stream routes are examined,
        classified through the proxy's own route table (see
        `proxy_match`). Segment fetches attribute to the channel embedded
        in the segment path, the playlist body that carried the segment,
        or the client's tuned channel, in that order. A stream is keyed by
        the client's IP, user agent and channel; each segment fetch and
        playlist poll extends that stream's disconnect deadline. A running
        stream stays quiet in the logs and clients behind one IP stay
        distinct.

        A `live.aac`, `live.m4a` or `live.mp3` request is instead a
        continuous stream: one request spans the whole listen, so its own
        lifetime brackets the start/stop log pair and no inactivity timer
        applies. Redirects, metadata and directory routes do not touch the
        tracker at all.
        """

        async def tracked_handler(request: web.Request) -> web.StreamResponse:
            route = proxy_match(request.path)
            kind = route.kind if route is not None else ""
            channel_id = route.params.get("channel_id", "") if route else ""
            tail = route.params.get("tail", "") if route else ""

            if kind in ("aac", "m4a", "mp3"):
                # continuous streams never renew a timer: the single request
                # is the whole listen, so log around it directly
                remote = request.remote
                user_agent = request.headers.get("User-Agent", "")
                channel = self._canonical_channel(channel_id)
                description = _describe_user_agent(user_agent)
                self._log.info(
                    f"client {remote} started streaming channel {channel} "
                    f"({description})"
                )
                try:
                    return await handler(request)
                finally:
                    self._log.info(
                        f"client {remote} stopped streaming channel {channel} "
                        f"({description})"
                    )

            response = await handler(request)

            if kind == "playlist" and request.remote is not None:
                channel_id = self._canonical_channel(channel_id)
                self._note_playlist_request(
                    request.remote,
                    request.headers.get("User-Agent", ""),
                    channel_id,
                    response,
                )
                self._note_playlist_segments(channel_id, response)
            elif kind == "segment" and request.remote is not None:
                self._note_segment_request(
                    request.remote, request.headers.get("User-Agent", ""), tail
                )

            return response

        return tracked_handler

    @override
    def start(self) -> None:
        # the startup event doubles as the "client ready" signal: it is set
        # by the aiohttp startup context once the SXM session is
        # authenticated and the channel lineup is out, so the parent's
        # spawn returns only once the proxy can actually serve streams
        self.init_signals()
        return self.run()

    @override
    def run(self) -> None:
        """Run SXM proxy server."""
        request_logger = logging.getLogger("sxm.player.server.request")
        request_logger.info = request_logger.debug

        app = web.Application(middlewares=[trailing_slash_middleware])
        app.cleanup_ctx.append(self._sxm_client_ctx)
        app.router.add_get(
            "/{_:.*}",
            self._wrap_with_stream_tracking(
                make_http_dispatcher(
                    make_apis(
                        self.sxm.async_client,
                        precache=self._precache,
                        on_segment=self._on_segment_air,
                    )
                )
            ),
        )
        try:
            with contextlib.suppress(KeyboardInterrupt, TerminateInterrupt):
                web.run_app(
                    app,
                    host=self._ip,
                    port=self._port,
                    access_log=request_logger,
                    print=None,
                )
        except OSError as err:
            # the bind failure (port taken) kills the worker right away;
            # the startup event stays unset, so the parent's startup wait
            # notices the dead process and fails immediately instead of
            # waiting out STARTUP_TIMEOUT
            self._log.error("Could not bind %s:%s: %s", self._ip, self._port, err)
            raise
