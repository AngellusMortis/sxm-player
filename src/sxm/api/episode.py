"""On-demand episode playback: tuning, playlists, segments and decryption."""

from __future__ import annotations

import logging
import re
import time
import urllib.parse
from typing import TYPE_CHECKING, Any

import httpx

from sxm.models import QualitySize
from sxm.utils import parse_expiry, redact_url

from .shows import tune_episode

if TYPE_CHECKING:
    from .session import SXMSession

# HTTP 200: the whole body is there, so its length is the total
_HTTP_OK = 200

_LOGGER = logging.getLogger(__name__)

# stream urls are tuned again this many seconds before they lapse, and a
# failed tune waits this long before the next one
RETUNE_MARGIN = 120
RETUNE_COOLDOWN = 30
# episodes ship 256k/96k/64k/32k variants; the stream qualities map onto them
QUALITY_VARIANTS = {
    QualitySize.LARGE_256k: "256k",
    QualitySize.MEDIUM_128k: "96k",
    QualitySize.SMALL_64k: "64k",
}
# the key id in an episode playlist is a real uuid, so match whatever the
# path component after `/playback/key/v1/` is rather than a fixed shape
KEY_URI_RE = re.compile(r'URI="[^"]*/playback/key/v1/([^"]+)"')


class EpisodePlaybackState:
    """Tuned stream urls and playlist bookkeeping for one on-demand episode"""

    def __init__(self) -> None:
        # master playlist url from the last tune
        self.master_url: str | None = None
        # variant playlist url resolved for the stream quality
        self.variant_url: str | None = None
        # directory the variant playlist's segments live under
        self.directory: str | None = None
        # epoch time the tuned urls lapse at
        self.valid_until: float = 0.0
        # monotonic time of the last tune attempt
        self.last_tune: float | None = None
        # last rewritten playlist served, kept so an outage can degrade to it
        self.playlist: str | None = None
        # the episode metadata that rides along with the tune
        self.metadata: dict[str, Any] | None = None

    @property
    def can_retune(self) -> bool:
        """Whether the last tune attempt is far enough back to tune again"""

        return (
            self.last_tune is None
            or time.monotonic() - self.last_tune >= RETUNE_COOLDOWN
        )


async def ensure_tuned(
    session: SXMSession, state: EpisodePlaybackState, episode_id: str
) -> dict[str, Any] | None:
    """
    Tunes an episode when its stream urls are missing or lapsing

    Returns the episode metadata from the tune (or the last known one).
    """

    lapsing = time.time() >= state.valid_until - RETUNE_MARGIN
    if (state.master_url is None or lapsing) and state.can_retune:
        await _tune(session, state, episode_id)
    return state.metadata


async def _tune(
    session: SXMSession, state: EpisodePlaybackState, episode_id: str
) -> None:
    """Tunes an episode and stores its stream url, expiry and metadata"""

    state.last_tune = time.monotonic()
    data = await tune_episode(session, episode_id)
    if data is None:
        return

    try:
        stream = data["streams"][0]
        entries = stream["urls"]
    except (KeyError, IndexError, TypeError):
        stream = {}
        entries = []

    primary: dict[str, Any] | None = None
    for entry in entries or []:
        if not entry.get("url"):
            continue
        if entry.get("isPrimary"):
            primary = entry
            break
        if primary is None:
            primary = entry

    if primary is None:
        _LOGGER.warning("Tune response for episode %s has no stream urls", episode_id)
        return

    state.master_url = primary["url"]
    state.variant_url = None
    state.directory = state.master_url.rsplit("/", 1)[0]
    state.valid_until = parse_expiry(primary.get("validUntil"))
    state.metadata = ((stream.get("metadata") or {}).get("aod") or {}).get("episode")
    state.playlist = None


async def _fetch_text(session: SXMSession, url: str) -> str | None:
    """Fetches a playlist url as text, logging failures"""

    try:
        res = await session.get(url)
    except httpx.RequestError:
        _LOGGER.exception("Error getting playlist from %s", redact_url(url))
        return None

    if res.is_error:
        _LOGGER.warning(
            "Received status code %s on playlist from %s",
            res.status_code,
            redact_url(url),
        )
        return None
    return res.text


def _select_variant(master: str, quality: QualitySize) -> str | None:
    """Picks the variant playlist for the stream quality out of a master"""

    token = f"_{QUALITY_VARIANTS[quality]}_"
    variant: str | None = None
    for raw_line in master.split("\n"):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if not line.split("?", 1)[0].endswith(".m3u8"):
            continue
        if token in line:
            return line
        if variant is None:
            # a master without the wanted quality still plays
            variant = line
    return variant


async def get_playlist(
    session: SXMSession,
    state: EpisodePlaybackState,
    episode_id: str,
    quality: QualitySize,
) -> str | None:
    """
    Fetches an episode's variant playlist, rewritten for the proxy

    Tunes the episode first when its stream urls are missing or lapsing,
    picks the variant matching `quality` and rewrites its key uris to the
    proxy's `/key/<id>` route. Returns the playlist (None when SXM served
    none).
    """

    await ensure_tuned(session, state, episode_id)
    if state.master_url is None:
        return state.playlist
    if state.playlist is not None and state.variant_url is not None:
        return state.playlist

    master = await _fetch_text(session, state.master_url)
    if master is None:
        return state.playlist

    variant = _select_variant(master, quality)
    if variant is None:
        _LOGGER.warning("No variant playlist found for episode %s", episode_id)
        return state.playlist

    if variant.startswith("http"):
        variant_url = variant
    else:
        variant_url = urllib.parse.urljoin(
            urllib.parse.urljoin(state.master_url, "./"), variant
        )

    text = await _fetch_text(session, variant_url)
    if text is None:
        return state.playlist

    state.variant_url = variant_url
    state.directory = variant_url.split("?", 1)[0].rsplit("/", 1)[0]
    playlist = KEY_URI_RE.sub(r'URI="/key/\1"', text)
    state.playlist = playlist
    return playlist


async def get_segment(
    session: SXMSession, state: EpisodePlaybackState, name: str
) -> bytes | None:
    """Fetches one episode segment from the variant playlist's directory"""

    if state.directory is None:
        return None
    if "://" in name or name.startswith("/") or ".." in name.split("/"):
        return None

    url = f"{state.directory}/{name}"
    try:
        res = await session.get(url)
    except httpx.RequestError:
        _LOGGER.exception("Error getting episode segment from %s", redact_url(url))
        return None

    if res.is_error:
        _LOGGER.warning(
            "Received status code %s on episode segment from %s",
            res.status_code,
            redact_url(url),
        )
        return None
    return res.content


def _total_size(response: httpx.Response) -> int | None:
    """Reads a segment's full ciphertext size off a ranged response"""

    content_range = response.headers.get("Content-Range")
    if content_range:
        try:
            total = content_range.rsplit("/", 1)[1]
            if total != "*":
                return int(total)
        except (IndexError, ValueError):
            pass
    if response.status_code == _HTTP_OK:
        return len(response.content)
    return None


async def get_segment_range(
    session: SXMSession,
    state: EpisodePlaybackState,
    name: str,
    range_header: str,
) -> tuple[bytes, int] | None:
    """
    Fetches part of one episode segment and its full ciphertext size

    Returns `(bytes, total_size)`, where `bytes` is the requested span and
    `total_size` is the whole encrypted segment's size. `None` on failure.
    """

    if state.directory is None:
        return None
    if "://" in name or name.startswith("/") or ".." in name.split("/"):
        return None

    url = f"{state.directory}/{name}"
    try:
        res = await session.get(url, headers={"Range": range_header})
    except httpx.RequestError:
        _LOGGER.exception("Error getting episode segment from %s", redact_url(url))
        return None

    if res.is_error:
        _LOGGER.warning(
            "Received status code %s on episode segment from %s",
            res.status_code,
            redact_url(url),
        )
        return None

    total = _total_size(res)
    if total is None:
        return None
    return res.content, total
