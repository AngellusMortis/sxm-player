"""Linear (live broadcast) channel playback: tuning, playlists and segment urls."""

from __future__ import annotations

import logging
import re
import time
import urllib.parse
from typing import TYPE_CHECKING, Any, cast

import httpx

from sxm.models import QualitySize, XMChannel
from sxm.utils import format_time, parse_expiry, parse_timestamp, redact_url

from .playback import tune_source

if TYPE_CHECKING:
    from collections.abc import Callable

    from .session import SXMSession

_LOGGER = logging.getLogger(__name__)

# stream urls are tuned again this many seconds before they lapse, and a
# failed tune waits this long before the next one
# live/<guid>/<stream>/<path>: four parts, no more, no fewer
_LIVE_PATH_PARTS = 4

RETUNE_MARGIN = 120
RETUNE_COOLDOWN = 30
# SXM's playlists hold a ~5h rewind window; only the newest segments are
# served so playlists stay small and players start near the live edge
WINDOW_SEGMENTS = 30
QUALITY_VARIANTS = {
    QualitySize.LARGE_256k: "256k",
    QualitySize.MEDIUM_128k: "128k",
    QualitySize.SMALL_64k: "64k",
}
KEY_URI_RE = re.compile(r'URI="[^"]*/playback/key/v1/([0-9a-f-]+)"')


class LinearPlaybackState:
    """Tuned stream urls and playlist bookkeeping for one linear channel."""

    def __init__(self) -> None:
        # master playlist urls from the last tune, keyed by stream name,
        # which is either primary or secondary
        self.masters: dict[str, str] = {}
        # variant playlist url resolved for each stream, same keys
        self.variants: dict[str, str] = {}
        # epoch time the tuned urls lapse at
        self.valid_until = 0.0
        # monotonic time of the last tune attempt
        self.last_tune: float | None = None
        # last playlist served, kept so an outage can degrade to it
        self.playlist: str | None = None
        # wall-clock epoch each served segment airs at, keyed by the
        # segment path the proxy hands out (the PDT timestamps of the
        # last trim, carried on for segments SXM dated implicitly)
        self.pdt: dict[str, float] = {}
        # monotonic time live channel data was last refreshed
        self.last_update: float | None = None
        # whether a failover moved this channel off the client's stream
        self.failed_over = False
        # name of the stream the last playlist came from
        self.stream: str | None = None
        # served media sequence and air time of that playlist's newest
        # segment, which the other stream picks up from after a switch
        self.edge: tuple[int, float | None] | None = None
        # what a served playlist's media sequence is ahead of SXM's by
        self.sequence_offset = 0

    @property
    def can_retune(self) -> bool:
        """Whether the last tune attempt is far enough back to tune again."""
        return (
            self.last_tune is None
            or time.monotonic() - self.last_tune >= RETUNE_COOLDOWN
        )

    def invalidate(self) -> None:
        """Lapses the tuned urls so the next playlist tunes the channel again."""
        self.valid_until = 0.0

    def reset_stream(self) -> None:
        """Return the channel to the client's stream with SXM's numbering."""
        self.failed_over = False
        self.stream = None
        self.edge = None
        self.sequence_offset = 0

    def continue_sequence(
        self, name: str, first: int, clocks: list[float | None]
    ) -> int:
        """
        Get what to add to a playlist's media sequence numbers.

        The two streams of a channel number their segments independently.
        After a switch the new stream's segment airing where the last
        served playlist ended takes the number that playlist ended on, so
        a player carries on from where it was.

        Parameters
        ----------
        name : str
            Stream the playlist came from
        first : int
            SXM's media sequence number of the playlist's first segment
        clocks : List[Optional[float]]
            Wall-clock air time of each segment, in playlist order

        Returns
        -------
        int

        """
        if self.edge is not None and self.stream != name:
            edge_sequence, edge_clock = self.edge
            index = len(clocks) - 1
            if edge_clock is not None and None not in clocks:
                index = min(
                    range(len(clocks)),
                    key=lambda i: abs(cast("float", clocks[i]) - edge_clock),
                )
            self.sequence_offset = edge_sequence - (first + index)

        self.stream = name
        self.edge = (first + len(clocks) - 1 + self.sequence_offset, clocks[-1])
        return self.sequence_offset


def segment_url(
    states: dict[str, LinearPlaybackState], path: str
) -> tuple[LinearPlaybackState | None, str | None]:
    """
    Resolve a `live/` segment path from a playlist to the state of the.

    channel it belongs to and the url SXM serves it at.
    """
    # live/<channel guid>/<stream name>/<path under its variant playlist>

    parts = path.split("/", 3)
    state = states.get(parts[1]) if len(parts) == _LIVE_PATH_PARTS else None
    variant = state.variants.get(parts[2]) if state is not None else None
    if variant is None:
        return state, None

    # segments sit next to the variant playlist
    directory = variant.split("?", 1)[0].rsplit("/", 1)[0]
    return state, f"{directory}/{parts[3]}"


async def get_playlist(
    session: SXMSession,
    state: LinearPlaybackState,
    channel: XMChannel,
    *,
    quality: QualitySize,
    use_primary: bool,
    use_cache: bool,
) -> tuple[str | None, dict[str, Any] | None, bool]:
    """
    Fetch a linear channel's live-edge playlist, tuning the channel first.

    when its stream urls are missing or lapsing.

    returns the playlist (None when SXM served none), the live metadata of
    a tune this call made (None when it made none) and whether the primary
    stream is the one that answered, which differs from `use_primary` when
    the fetch failed over to the other stream
    """
    live: dict[str, Any] | None = None

    lapsing = time.time() >= state.valid_until - RETUNE_MARGIN
    if not use_cache or not state.masters or (lapsing and state.can_retune):
        live = await _tune(session, state, channel)

    playlist, use_primary = await _fetch_playlist(
        session, state, channel, quality, use_primary=use_primary
    )
    if playlist is None and live is None and state.masters and state.can_retune:
        # SXM can pull stream urls ahead of their expiry
        live = await _tune(session, state, channel)
        if live is not None:
            playlist, use_primary = await _fetch_playlist(
                session, state, channel, quality, use_primary=use_primary
            )

    return playlist, live, use_primary


async def _tune(
    session: SXMSession, state: LinearPlaybackState, channel: XMChannel
) -> dict[str, Any] | None:
    """
    Tunes a linear channel and stores its stream urls.

    returns the live metadata that rides along with the tune, or None
    when the tune failed
    """
    state.last_tune = time.monotonic()

    data = await tune_source(session, channel)
    if data is None:
        return None

    try:
        stream = data["streams"][0]
        entries = stream["urls"]
    except (KeyError, IndexError, TypeError):
        stream = {}
        entries = []

    masters: dict[str, str] = {}
    expiries: list[float] = []
    for entry in entries or []:
        if not entry.get("url"):
            continue
        name = "primary" if entry.get("isPrimary") else "secondary"
        masters.setdefault(name, entry["url"])
        expiries.append(parse_expiry(entry.get("validUntil")))

    if not masters:
        _LOGGER.warning(
            "Tune response for channel %s has no stream urls", channel.pretty_name
        )
        return None

    state.masters = masters
    state.variants = {}
    state.valid_until = min(expiries)

    return (stream.get("metadata") or {}).get("live") or {}


async def _fetch_playlist(
    session: SXMSession,
    state: LinearPlaybackState,
    channel: XMChannel,
    quality: QualitySize,
    *,
    use_primary: bool,
) -> tuple[str | None, bool]:
    """
    Fetch the selected stream's playlist, failing over to the other.

    returns the playlist and whether the primary stream served it
    """
    selected = "primary" if use_primary else "secondary"

    other = "secondary" if use_primary else "primary"

    playlist = await _fetch_stream(session, state, channel, selected, quality)
    if playlist is None and other in state.masters:
        # bad CDN edge or a poisoned variant: try the other stream
        _LOGGER.warning(
            "Playlist fetch failed on %s stream for channel %s, trying the %s stream",
            selected,
            channel.pretty_name,
            other,
        )
        playlist = await _fetch_stream(session, state, channel, other, quality)
        if playlist is not None:
            use_primary = not use_primary

    return playlist, use_primary


async def _fetch_stream(
    session: SXMSession,
    state: LinearPlaybackState,
    channel: XMChannel,
    name: str,
    quality: QualitySize,
) -> str | None:
    """Fetch one stream's live playlist and rewrites it for the proxy."""
    url = state.variants.get(name)
    if url is None:
        master = state.masters.get(name)
        if master is None:
            return None

        url = await _get_variant_url(session, master, quality)
        if url is None:
            return None
        state.variants[name] = url

    try:
        res = await session.get(url)
    except httpx.RequestError:
        _LOGGER.exception(
            "Error getting playlist for channel %s from %s",
            channel.pretty_name,
            redact_url(url),
        )
        return None

    if res.is_error:
        _LOGGER.warning(
            "Received status code %s on playlist for channel %s from %s",
            res.status_code,
            channel.pretty_name,
            redact_url(url),
        )
        return None

    try:
        playlist, pdt = _trim_playlist(
            res.text,
            f"live/{channel.guid}/{name}",
            lambda first, clocks: state.continue_sequence(name, first, clocks),
        )
    except ValueError:
        playlist, pdt = None, {}
    if playlist is None:
        _LOGGER.warning(
            "Unusable playlist for channel %s from %s",
            channel.pretty_name,
            redact_url(url),
        )
    else:
        # consecutive fetches overlap almost entirely, so replacing the
        # map each fetch keeps it current; a rare miss only delays air-time
        # answers by one playlist fetch
        state.pdt = pdt

    return playlist


async def _get_variant_url(
    session: SXMSession, url: str, quality: QualitySize
) -> str | None:
    """Pick the variant playlist for the stream quality out of a master."""
    try:
        res = await session.get(url)
    except httpx.RequestError:
        _LOGGER.exception(
            "Error retrieving playlist variant url from %s", redact_url(url)
        )
        return None

    if res.is_error:
        _LOGGER.warning(
            "Received status code %s on playlist variant retrieval from %s",
            res.status_code,
            redact_url(url),
        )
        _LOGGER.warning("Variant response body: %s", res.text[:500])
        return None

    wanted = re.compile(rf"(?<![0-9A-Za-z]){QUALITY_VARIANTS[quality]}(?![0-9A-Za-z])")
    variant: str | None = None
    for raw_line in res.text.split("\n"):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        if line.split("?", 1)[0].endswith(".m3u8"):
            if wanted.search(line):
                variant = line
                break
            if variant is None:
                # a master without the wanted quality still plays
                variant = line

    if variant is None:
        _LOGGER.warning(
            "No variant playlist (.m3u8) found in response from %s", redact_url(url)
        )
        _LOGGER.warning("Variant response body: %s", res.text[:500])
        return None

    if variant.startswith("http"):
        return variant
    # resolve against the master playlist's directory, built through
    # urljoin so that any query string on `url` is dropped
    return urllib.parse.urljoin(urllib.parse.urljoin(url, "./"), variant)


def _implicit_iv(key: str) -> bool:
    """Whether a key line leaves the IV to the segment's media sequence."""
    return "METHOD=NONE" not in key and "IV=" not in key


def _trim_playlist(  # noqa: C901, PLR0912, PLR0915
    text: str,
    prefix: str,
    sequence_offset: Callable[[int, list[float | None]], int] | None = None,
) -> tuple[str | None, dict[str, float]]:
    """
    Cuts a linear playlist down to its live edge and points it at the proxy.

    only the newest `WINDOW_SEGMENTS` are kept, with segment paths moved
    under `prefix` and key uris rewritten to the `/key/<id>` route; returns
    the playlist (None when the text is not a playlist with segments) and
    the wall-clock air time of each kept segment keyed by its proxied path

    `sequence_offset` is given the first kept segment's media sequence
    number and every kept segment's air time, and returns what to add to
    the numbers served

    Raises
    ------
    ValueError
        If a sequence number or segment duration is malformed

    """
    header: list[str] = []

    segments: list[dict[str, Any]] = []
    media_sequence = 0
    discontinuity_sequence: int | None = None
    key: str | None = None
    # wall-clock time of the upcoming segment, tracked so the first segment
    # served still carries a date-time once the one SXM tagged is trimmed
    clock: float | None = None
    tags: list[str] = []
    duration = 0.0

    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if not line:
            continue

        name, _, value = line.partition(":")
        if name == "#EXT-X-MEDIA-SEQUENCE":
            media_sequence = int(value)
        elif name == "#EXT-X-DISCONTINUITY-SEQUENCE":
            discontinuity_sequence = int(value)
        elif name == "#EXT-X-KEY":
            # the key applies to every segment up to the next key line
            key = KEY_URI_RE.sub(r'URI="/key/\1"', line)
        elif not line.startswith("#"):
            segments.append({"tags": tags, "uri": line, "key": key, "clock": clock})
            if clock is not None:
                clock += duration
            tags = []
            duration = 0.0
        elif (
            segments
            or tags
            or name in {"#EXTINF", "#EXT-X-DISCONTINUITY", "#EXT-X-PROGRAM-DATE-TIME"}
        ):
            if name == "#EXTINF":
                duration = float(value.split(",")[0])
            elif name == "#EXT-X-PROGRAM-DATE-TIME":
                clock = parse_timestamp(value)
            tags.append(line)
        else:
            header.append(line)

    if header[:1] != ["#EXTM3U"] or not segments:
        return None, {}

    dropped = segments[:-WINDOW_SEGMENTS]
    kept = segments[-WINDOW_SEGMENTS:]

    first_sequence = media_sequence + len(dropped)
    offset = 0
    if sequence_offset is not None:
        offset = sequence_offset(first_sequence, [s["clock"] for s in kept])

    lines = [*header, f"#EXT-X-MEDIA-SEQUENCE:{first_sequence + offset}"]
    # each discontinuity trimmed off the top moves the sequence along
    gone = sum("#EXT-X-DISCONTINUITY" in segment["tags"] for segment in dropped)
    if discontinuity_sequence is not None or gone:
        lines.append(
            f"#EXT-X-DISCONTINUITY-SEQUENCE:{(discontinuity_sequence or 0) + gone}"
        )

    first = kept[0]
    dated = any(tag.startswith("#EXT-X-PROGRAM-DATE-TIME") for tag in first["tags"])
    if first["clock"] is not None and not dated:
        first["tags"].insert(
            0, f"#EXT-X-PROGRAM-DATE-TIME:{format_time(first['clock'])}"
        )

    key: str | None = None
    pdt: dict[str, float] = {}
    for sequence, segment in enumerate(kept, first_sequence):
        segment_key = str(segment["key"]) if segment["key"] is not None else None
        if offset and segment_key is not None and _implicit_iv(segment_key):
            # a player derives a missing IV from the media sequence number,
            # and the one served is no longer the one SXM encrypted with
            segment_key = f"{segment_key},IV=0x{sequence:032x}"
        if segment_key != key:
            key = segment_key
            if key is not None:
                lines.append(key)
        lines.extend(segment["tags"])
        uri = segment["uri"]
        if "://" in uri:
            # upstream passthrough urls (ads) are not the proxy's segments
            lines.append(uri)
        else:
            path = f"{prefix}/{uri}"
            lines.append(path)
            if segment["clock"] is not None:
                pdt[path] = segment["clock"]
    # anything after the last segment, such as an end-of-stream tag
    lines.extend(tags)

    return "\n".join(lines), pdt
