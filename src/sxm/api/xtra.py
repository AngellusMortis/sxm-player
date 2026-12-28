"""XTRA (shuffle) channel playback: clips stitched into a live-style playlist."""

from __future__ import annotations

import bisect
import logging
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import httpx

from sxm.models import QualitySize, XMChannel
from sxm.utils import format_time

from .hls import adts_duration, hls_decrypt
from .playback import tune_source

if TYPE_CHECKING:
    from .session import SXMSession

_LOGGER = logging.getLogger(__name__)

# seconds of audio kept buffered past the live edge before more content
# is peeked, seconds exposed ahead of the live edge, and the number of
# segments kept behind it in the sliding window
# xtra/<clip id>/<path>: three parts
_XTRA_PATH_PARTS = 3

BUFFER_SECONDS = 90.0
LOOKAHEAD_SECONDS = 30.0
BACKFILL_SEGMENTS = 3
# per-attempt cap so a broken upstream cannot spin the tune/peek loop
MAX_STREAMS_PER_PLAYLIST = 25
# clips ship 256k/96k/64k/32k variants; the stream qualities map onto them
# (there is no 128k clip rendition)
QUALITY_VARIANTS = {
    QualitySize.LARGE_256k: "256k",
    QualitySize.MEDIUM_128k: "96k",
    QualitySize.SMALL_64k: "64k",
}
KEY_RE = re.compile(r"/playback/key/v1/([0-9a-f-]+)")

# what the client's `update_handler` is, if it has one
UpdateHandler = Callable[[dict[str, Any]], None] | None
# fetches the AES-128 key for a key id, None when SXM has none
KeyGetter = Callable[[str], Awaitable[bytes | None]]


class XtraPlaybackState:
    """
    Rolling tune/peek queue and stitched segment timeline for one XTRA channel.

    XTRA channels are not live streams: each tune/peek response hands back
    short VOD clips (songs and interstitials) that get stitched into a
    live-style sliding window playlist
    """

    def __init__(self) -> None:
        self.pending: deque[Any] = deque()
        self.segments: list[dict[str, Any]] = []
        # end offset (seconds from timeline start) of each segment
        self.ends: list[float] = []
        # base url of the variant playlist each clip's segments live under,
        # keyed by clip stream id
        self.bases: dict[str, str] = {}
        self.target_duration: int = 10
        self.sequence_token: str | None = None
        self.source_context_id: str | None = None
        self.tuned = False
        # monotonic time the stitched timeline starts at
        self.epoch: float | None = None
        # wall-clock epoch matching `epoch`, set with it
        self.epoch_wall: float | None = None
        # per appended clip: id, track item (or None), start offset in the
        # stitched timeline and duration in seconds
        self.clips: list[dict[str, Any]] = []
        # clips already handed to `update_handler` as live channel data
        self.notified_clips: int = 0
        # offset of each segment in the stitched timeline, keyed by path
        self.segment_starts: dict[str, float] = {}

    @property
    def total_duration(self) -> float:
        """Get the total duration of all segments."""
        return self.ends[-1] if self.ends else 0.0

    def invalidate(self) -> None:
        """
        Drop the stored clip urls so the channel's next playlist tunes again.

        The stitched timeline stays intact; its segments resolve to nothing
        until a fresh tune repopulates the clip bases
        """
        self.bases.clear()

        # queued clips carry the lapsed url too, and their ids would
        # otherwise dedupe the fresh versions out of the retune
        self.pending.clear()
        self.tuned = False

    def _active_stream_ids(self) -> set[Any]:
        """
        Ids of clips still queued or whose stitched segment has not played out.

        The SXM XTRA queue is a rotation that repeats clip ids, so an id is
        only deduplicated while a copy of it is actually in flight; once its
        clip has played out it may be queued again
        """
        active = {s.get("id") for s in self.pending if s.get("id") is not None}

        # while the timeline has not started everything appended is in flight
        pos = 0.0 if self.epoch is None else time.monotonic() - self.epoch
        for clip in reversed(self.clips):
            # clip ends are monotonically non-decreasing, so the first
            # fully-played clip means every older one has played out too
            if clip["start"] + clip["duration"] <= pos:
                break
            active.add(clip["id"])
        return active

    def ingest(self, response: dict[str, Any]) -> int:
        """Add a tune/peek response to the queue, returning new stream count."""
        streams = response.get("streams", [])
        active = self._active_stream_ids()
        new_streams = 0
        for stream in streams:
            stream_id = stream.get("id")
            if stream_id is None or stream_id in active:
                continue
            # track ids accepted in this response too, so a response
            # naming the same clip twice only queues it once
            active.add(stream_id)
            self.pending.append(stream)
            new_streams += 1

        # the sequence token rotates on every peek and chains the next one
        if response.get("sequenceToken"):
            self.sequence_token = response["sequenceToken"]

        if self.source_context_id is None and streams:
            xtra = streams[0].get("metadata", {}).get("xtra", {})
            self.source_context_id = xtra.get("sourceContextId")

        return new_streams

    def add_segment(self, duration: float, path: str, key_id: str, iv: int) -> None:
        """Append a segment to the playlist."""
        start = self.total_duration
        self.ends.append(start + duration)
        self.segments.append(
            {"duration": duration, "path": path, "key_id": key_id, "iv": iv}
        )
        self.segment_starts[path] = start
        self.target_duration = max(
            self.target_duration, int(duration) + int(bool(duration % 1))
        )


def segment_url(
    states: dict[str, XtraPlaybackState],
    path: str,
    channel: str | None = None,
) -> tuple[XtraPlaybackState | None, str | None]:
    """
    Resolve an `xtra/` segment path from a playlist to the state of the.

    channel it belongs to and the url SXM serves it at.

    `channel` is the requesting channel's guid. Clip paths are shared
    across channels, so that state is tried first when given; without it
    the first state holding the clip's base url wins.
    """
    # xtra/<clip id>/<path under the clip's variant playlist>

    parts = path.split("/", 2)
    if len(parts) != _XTRA_PATH_PARTS:
        return None, None

    preferred = states.get(channel) if channel is not None else None
    if preferred is not None:
        base = preferred.bases.get(parts[1])
        if base is not None:
            return preferred, f"{base}/{parts[2]}"

    for state in states.values():
        if state is preferred:
            continue
        base = state.bases.get(parts[1])
        if base is not None:
            return state, f"{base}/{parts[2]}"
    return None, None


def _track_item(stream: dict[str, Any]) -> dict[str, Any] | None:
    """Return a clip's first whole-track item, if it has one."""
    xtra = stream.get("metadata") or {}
    items = (xtra.get("xtra") or {}).get("items") or []
    for item in items:
        if (
            isinstance(item, dict)
            and item.get("type") == "xtra-channel-track"
            and item.get("id")
            and item.get("name")
        ):
            return item
    return None


def _live_payload(
    channel: XMChannel, state: XtraPlaybackState, first: int
) -> dict[str, Any] | None:
    """
    Build a live channel data payload for the clips appended since `first`.

    Clip offsets on the stitched timeline convert to wall-clock timestamps
    through the epoch pair, giving the payload the same cut-marker shape
    linear channels' live data has: timestamped, SONG-flagged cuts an update
    handler can consume without knowing the channel is stitched from clips.
    Clips without a whole-track item (interstitials) contribute nothing, and
    a payload with no cuts is None.
    """
    if state.epoch_wall is None:
        return None

    items = []
    for clip in state.clips[first:]:
        item = clip["item"]
        if item is None:
            continue
        items.append(
            {
                "id": item["id"],
                "timestamp": format_time(state.epoch_wall + clip["start"]),
                # durations are milliseconds, like SXM's own cut markers
                "duration": int(clip["duration"] * 1000),
                "cutFlags": ["SONG"],
                "name": item["name"],
                "artistName": item.get("artistName"),
                "images": item.get("images"),
            }
        )

    if not items:
        return None
    return {"id": channel.guid, "type": "channel-xtra", "episodes": [], "items": items}


async def get_playlist(
    session: SXMSession,
    state: XtraPlaybackState,
    channel: XMChannel,
    *,
    quality: QualitySize,
    update_handler: UpdateHandler,
    get_key: KeyGetter | None = None,
) -> str | None:
    """
    Build a live-style sliding-window playlist for an XTRA channel.

    `update_handler` receives every raw tune and peek response, plus
    synthesized live channel data as stitched clips become playable.
    `get_key` lets each clip's audio be measured, so the timeline runs at
    the pace of the audio; without it the playlists' `#EXTINF` is trusted.
    """
    if not state.tuned and await _tune(session, state, channel, update_handler) == 0:
        _LOGGER.warning(
            "XTRA playlist unavailable for %s (tune failed)", channel.pretty_name
        )
        return None

    if not await _ensure_buffer(
        session, state, channel, quality, update_handler, get_key
    ):
        _LOGGER.warning(
            "XTRA playlist unavailable for %s (buffering failed)", channel.pretty_name
        )
        return None

    if state.epoch is None:
        # the stitched timeline starts now, and the playlist clock only
        # moves while somebody keeps asking for the playlist
        state.epoch = time.monotonic()
        state.epoch_wall = time.time()

    if update_handler is not None and len(state.clips) > state.notified_clips:
        payload = _live_payload(channel, state, state.notified_clips)
        state.notified_clips = len(state.clips)
        if payload is not None:
            update_handler(payload)

    if state.total_duration <= 0:
        return None

    pos = time.monotonic() - state.epoch
    if pos < 0:
        pos = 0.0
    elif pos >= state.total_duration:
        pos = state.total_duration - 0.001

    # sliding window around the play position: a few segments of
    # backfill behind, `LOOKAHEAD_SECONDS` ahead
    playing = bisect.bisect_right(state.ends, pos)
    first = max(0, playing - BACKFILL_SEGMENTS)
    last = bisect.bisect_right(state.ends, pos + LOOKAHEAD_SECONDS) - 1
    last = min(last, len(state.segments) - 1)
    last = max(last, min(playing, len(state.segments) - 1))

    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        f"#EXT-X-TARGETDURATION:{state.target_duration}",
        f"#EXT-X-MEDIA-SEQUENCE:{first}",
    ]
    for idx in range(first, last + 1):
        seg = state.segments[idx]
        # restitched key lines: the clip playlists have one implicit-IV
        # key line, but the segments here come from different clips, so
        # each segment carries its own explicit key line and IV
        lines.append(
            f'#EXT-X-KEY:METHOD=AES-128,URI="/key/{seg["key_id"]}",'
            f"IV=0x{seg['iv']:032x}"
        )
        lines.append(f"#EXTINF:{seg['duration']:.3f},")
        lines.append(seg["path"])

    return "\n".join(lines)


async def _tune(
    session: SXMSession,
    state: XtraPlaybackState,
    channel: XMChannel,
    update_handler: UpdateHandler,
) -> int:
    """
    Tunes an XTRA channel, seeding the playback queue.

    returns the number of new clips queued
    """
    data = await tune_source(session, channel)

    if data is None:
        return 0

    state.tuned = True
    new_streams = state.ingest(data)

    if update_handler is not None:
        # raw tune/peek responses, a different shape from the live channel
        # data the linear path delivers
        update_handler(data)

    return new_streams


async def _peek(
    session: SXMSession,
    state: XtraPlaybackState,
    channel: XMChannel,
    update_handler: UpdateHandler,
) -> int | None:
    """
    Request the next clip in the queue, which rotates the sequence token.

    that chains the peek after it.

    returns the number of new clips queued, or None when there is no
    sequence token yet or the request failed
    """
    if state.sequence_token is None:
        return None

    response = await session.request(
        "POST",
        "/playback/play/v1/peek",
        json_body={
            "id": channel.guid,
            "type": "channel-xtra",
            "sequenceToken": state.sequence_token,
            "sourceContextId": state.source_context_id,
        },
    )
    if response is None or response.is_error:
        status = "no response" if response is None else response.status_code
        body = "" if response is None else f", body: {response.text[:500]}"
        _LOGGER.warning(
            "Unable to peek XTRA channel %s (%s%s)", channel.pretty_name, status, body
        )
        return None

    data = response.json()
    new_streams = state.ingest(data)

    if update_handler is not None:
        update_handler(data)

    return new_streams


async def _held_seconds(
    session: SXMSession, url: str, key: bytes, index: int
) -> float | None:
    """Fetch one clip segment and measures the audio it holds."""
    try:
        res = await session.get(url)
    except httpx.RequestError as exc:
        _LOGGER.warning("Clip segment %s request failed: %r", url, exc)
        return None
    if res.is_error:
        _LOGGER.warning("Clip segment %s returned HTTP %s", url, res.status_code)
        return None

    try:
        # a clip playlist carries no IV, so it is the segment's index
        plain = hls_decrypt(res.content, key, index.to_bytes(16, "big"))
    except ValueError as exc:
        _LOGGER.warning("Clip segment %s failed to decrypt: %r", url, exc)
        return None
    held = adts_duration(plain)
    if held == 0.0:
        _LOGGER.warning("Clip segment %s holds no ADTS audio", url)
        return None
    return held


async def _measure_clip(
    session: SXMSession,
    base: str,
    key_id: str,
    segments: list[tuple[float, str]],
    get_key: KeyGetter,
) -> list[float] | None:
    """
    Works out how much audio each segment of a clip holds.

    A clip's playlist can declare more `#EXTINF` time than its segments
    hold. Every segment but the last holds the same amount, so the first
    one gives the ratio for those and the last one is measured by itself.
    Returns None when the audio cannot be measured.
    """
    key = await get_key(key_id)

    if key is None:
        return None

    last = len(segments) - 1
    first_held = await _held_seconds(session, f"{base}/{segments[0][1]}", key, 0)
    if first_held is None:
        return None
    if last == 0:
        return [first_held]

    last_held = await _held_seconds(session, f"{base}/{segments[last][1]}", key, last)
    if last_held is None:
        return None

    ratio = first_held / segments[0][0] if segments[0][0] > 0 else 1.0
    return [declared * ratio for declared, _name in segments[:last]] + [last_held]


async def _append_stream(  # noqa: C901, PLR0912, PLR0915
    session: SXMSession,
    state: XtraPlaybackState,
    stream: dict[str, Any],
    quality: QualitySize,
    get_key: KeyGetter | None = None,
) -> bool:
    """
    Fetch one clip's manifests and appends its segments to the stitched.

    timeline.
    """
    stream_id = stream.get("id")

    urls = stream.get("urls") or []
    primary = next((u["url"] for u in urls if u.get("isPrimary")), None)
    if primary is None and urls:
        primary = urls[0].get("url")
    if stream_id is None or primary is None:
        _LOGGER.warning("XTRA clip is missing an id or stream urls")
        return False

    res = await session.get(primary)
    if res.is_error:
        _LOGGER.warning(
            "Received status code %s on XTRA clip master for clip %s",
            res.status_code,
            stream_id,
        )
        _LOGGER.warning("Clip master response body: %s", res.text[:500])
        return False

    # pick the variant matching the configured quality
    variant_token = QUALITY_VARIANTS[quality]
    master_lines = res.text.split("\n")
    variant_uri = None
    fallback_uri = None
    for i, line in enumerate(master_lines):
        if line.startswith("#EXT-X-STREAM-INF") and i + 1 < len(master_lines):
            uri = master_lines[i + 1].strip()
            if fallback_uri is None:
                fallback_uri = uri
            if f"_{variant_token}_" in uri:
                variant_uri = uri
                break
    variant_uri = variant_uri or fallback_uri
    if variant_uri is None:
        _LOGGER.warning(
            "No variants in XTRA clip master playlist for clip %s", stream_id
        )
        _LOGGER.warning("Clip master response body: %s", res.text[:500])
        return False

    # record where the clip's segments live for `segment_url`
    base = primary.rsplit("/", 1)[0]
    state.bases[stream_id] = f"{base}/{variant_uri}".rsplit("/", 1)[0]

    res = await session.get(f"{base}/{variant_uri}")
    if res.is_error:
        _LOGGER.warning(
            "Received status code %s on XTRA clip playlist for clip %s",
            res.status_code,
            stream_id,
        )
        _LOGGER.warning("Clip playlist response body: %s", res.text[:500])
        return False

    # every segment of a clip is encrypted with the same key; the
    # original playlists omit the IV attribute, which per the HLS spec
    # means the segment's media sequence number (its index in the
    # variant playlist) is the IV
    key_match = KEY_RE.search(res.text)
    key_id = key_match.group(1) if key_match else stream_id

    lines = res.text.split("\n")
    segments: list[tuple[float, str]] = []
    for i, line in enumerate(lines):
        if not line.startswith("#EXTINF:") or i + 1 >= len(lines):
            continue
        name = lines[i + 1].strip()
        if not name or name.startswith("#") or not name.endswith(".aac"):
            continue

        try:
            duration = float(line.split(":", 1)[1].split(",")[0])
        except ValueError:
            continue

        segments.append((duration, name))

    added = bool(segments)
    durations = [duration for duration, _name in segments]
    if added and get_key is not None:
        # the timeline is played at wall-clock pace, so a segment counted
        # longer than its audio leaves a recording behind the clock
        held = await _measure_clip(
            session, state.bases[stream_id], key_id, segments, get_key
        )
        if held is None:
            _LOGGER.warning(
                "Unable to measure the audio of XTRA clip %s, trusting its playlist",
                stream_id,
            )
        else:
            durations = held

    started_at = state.total_duration
    for clip_index, (duration, (_declared, name)) in enumerate(
        zip(durations, segments, strict=False)
    ):
        state.add_segment(duration, f"xtra/{stream_id}/{name}", key_id, clip_index)

    if added:
        state.clips.append(
            {
                "id": stream_id,
                "item": _track_item(stream),
                "start": started_at,
                "duration": state.total_duration - started_at,
            }
        )

    return added


async def _ensure_buffer(
    session: SXMSession,
    state: XtraPlaybackState,
    channel: XMChannel,
    quality: QualitySize,
    update_handler: UpdateHandler,
    get_key: KeyGetter | None = None,
) -> bool:
    """
    Extend the stitched timeline out to the buffering horizon, pulling.

    queued clips forward and peeking more when the queue empties.
    """
    if state.epoch is None:
        needed = BUFFER_SECONDS
    else:
        needed = (time.monotonic() - state.epoch) + BUFFER_SECONDS

    appended = 0
    while state.total_duration < needed:
        if not state.pending:
            got = await _peek(session, state, channel, update_handler)
            if got is None:
                # no sequence token yet or a failed peek; retuning restarts
                # the queue. `ingest` only deduplicates clips still queued
                # or playing, so a retune that repeats a played-out clip
                # queues it again
                got = await _tune(session, state, channel, update_handler)
            if got == 0:
                # a peek that only returned clips already queued keeps the
                # rotated sequence token, so the next poll moves the cursor
                # further instead of starting over
                _LOGGER.warning(
                    "Unable to buffer more clips for %s", channel.pretty_name
                )
                break

        stream = state.pending.popleft()
        if await _append_stream(session, state, stream, quality, get_key):
            appended += 1

        if appended >= MAX_STREAMS_PER_PLAYLIST:
            break

    return bool(state.segments)
