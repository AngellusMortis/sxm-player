"""
Shared JSON payload builders for the CLI and the HTTP API.

The `sxm channels` CLI commands and the `/api/channels/` HTTP routes
serve the same JSON objects: both build their payloads through the
builders in this module, never by hand. Every payload maps to a pydantic
model — a lineup entry and a single channel to `XMChannel`, a
now-playing snapshot to `NowPlayingPayload`. Keep the two interfaces in
sync by routing any payload change through here.

The one exception is the HTTP-only `/key/{id}/` route: it serves the
raw AES-128 decryption key a playlist's `#EXT-X-KEY` line names, which
has no JSON shape and no CLI counterpart.
"""

from typing import List, Optional

from pydantic import BaseModel

from sxm.models import XMChannel, XMLiveChannel, XMSong

__all__ = [
    "NowPlayingPayload",
    "channel_payload",
    "channels_payload",
    "now_playing_payload",
]


class NowPlayingPayload(BaseModel):
    """Live now-playing snapshot served by the CLI and the HTTP API"""

    # the channel's `id` (its url name, like `octane`), not its guid
    channel_id: str
    title: str
    artist: Optional[str] = None
    album: Optional[str] = None
    # epoch milliseconds at which the cut started airing
    played_at_ms: int


def channels_payload(raw_channels: List[dict]) -> List[dict]:
    """
    Builds the lineup payload out of raw SXM catalog entries

    The entries pass through exactly as SXM sends them, which is the
    shape `XMChannel.from_dict` maps to a pydantic model.
    """

    return raw_channels


def channel_payload(channel: XMChannel) -> dict:
    """Builds the payload for a single channel, an `XMChannel` model"""

    return channel.model_dump()


def now_playing_payload(channel: XMChannel, data: dict) -> Optional[dict]:
    """
    Builds the now-playing payload for a channel's live data

    Returns `None` when the channel has no cut on air yet, and raises
    `KeyError` or `ValueError` when SXM's payload is malformed.
    """

    live = XMLiveChannel.from_dict(data)
    latest = live.get_latest_cut()
    if latest is None:
        return None

    cut = latest.cut
    if isinstance(cut, XMSong) and cut.album is not None:
        album = cut.album.title
    else:
        album = None

    payload = NowPlayingPayload(
        channel_id=channel.id,
        title=cut.title,
        artist=cut.artists[0].name if cut.artists else None,
        album=album,
        played_at_ms=latest.time_seconds * 1000,
    )
    return payload.model_dump()
