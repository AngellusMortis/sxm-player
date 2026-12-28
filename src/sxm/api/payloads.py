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

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from sxm.models import XMChannel, XMImage, XMLiveChannel, XMSong
from sxm.utils import parse_timestamp

__all__ = [
    "EpisodePayload",
    "NowPlayingPayload",
    "ShowDetailPayload",
    "ShowPayload",
    "channel_payload",
    "channels_payload",
    "episode_payload",
    "now_playing_payload",
    "show_detail_payload",
    "show_payload",
]


class NowPlayingPayload(BaseModel):
    """Live now-playing snapshot served by the CLI and the HTTP API"""

    # the channel's `id` (its url name, like `octane`), not its guid
    channel_id: str
    title: str
    artist: str | None = None
    album: str | None = None
    show_title: str | None = None
    images: list[XMImage] = []
    # epoch milliseconds at which the cut started airing
    played_at_ms: int


class ShowPayload(BaseModel):
    """On-demand show payload served by the CLI and the HTTP API"""

    guid: str
    title: str
    short_title: str | None = None
    description: str | None = None
    channel: str | None = None
    images: list[XMImage] = []


class EpisodePayload(BaseModel):
    """On-demand episode payload served by the CLI and the HTTP API"""

    guid: str
    title: str
    short_title: str | None = None
    description: str | None = None
    show: str | None = None
    channel: str | None = None
    images: list[XMImage] = []
    duration_ms: int | None = None
    aired_at_ms: int | None = None
    expires_at_ms: int | None = None


class ShowDetailPayload(ShowPayload):
    """A show along with its latest episodes"""

    episodes: list[EpisodePayload] = []


def channels_payload(raw_channels: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Builds the lineup payload out of raw SXM catalog entries

    The entries pass through exactly as SXM sends them, which is the
    shape `XMChannel.from_dict` maps to a pydantic model.
    """

    return raw_channels


def channel_payload(channel: XMChannel) -> dict[str, Any]:
    """Builds the payload for a single channel, an `XMChannel` model"""

    return channel.model_dump()


def now_playing_payload(
    channel: XMChannel, data: dict[str, Any]
) -> dict[str, Any] | None:
    """
    Builds the now-playing payload for a channel's live data

    Returns `None` when the channel has no cut on air yet, and raises
    `KeyError` or `ValueError` when SXM's payload is malformed.
    """

    live = XMLiveChannel.from_dict(data)
    latest = live.get_latest_cut()
    if latest is None:
        return None

    episode = live.get_latest_episode()
    show_title = (episode.episode.show.title or None) if episode is not None else None

    cut = latest.cut
    if isinstance(cut, XMSong) and cut.album is not None:
        album = cut.album.title
        images = cut.album.arts
    else:
        album = None
        images = []

    if not images and episode is not None:
        images = episode.episode.show.arts

    payload = NowPlayingPayload(
        channel_id=channel.id,
        title=cut.title,
        artist=cut.artists[0].name if cut.artists else None,
        album=album,
        show_title=show_title,
        images=images,
        played_at_ms=latest.time_seconds * 1000,
    )
    return payload.model_dump()


def _entity(raw: dict[str, Any]) -> dict[str, Any]:
    """Unwraps an item dict (which nests its entity) or passes an entity on"""

    entity = raw.get("entity")
    return entity if isinstance(entity, dict) else raw


def _text(texts: dict[str, Any], key: str, field: str = "default") -> str | None:
    """Reads one default/short text out of an SXM texts block, if present"""

    block = texts.get(key)
    if not isinstance(block, dict):
        return None
    value = block.get(field)
    return value if isinstance(value, str) else None


def _iso_to_ms(value: object) -> int | None:
    """Converts one of SXM's ISO timestamps into epoch milliseconds"""

    timestamp = parse_timestamp(value)
    return int(timestamp * 1000) if timestamp is not None else None


def _first_not_none(*values: Any) -> Any:  # noqa: ANN401
    """Returns the first value that is not None"""

    for value in values:
        if value is not None:
            return value
    return None


def _show_model(raw: dict[str, Any]) -> ShowPayload:
    entity = _entity(raw)
    texts = entity.get("texts") or {}
    related = texts.get("related") or {}
    channel = related.get("channel") or {}

    return ShowPayload(
        guid=entity.get("id") or "",
        title=_text(texts, "title") or "",
        short_title=_text(texts, "title", "short"),
        description=_text(texts, "description"),
        channel=_text(channel, "title"),
        images=XMImage.from_images(entity.get("images")),
    )


def _episode_model(raw: dict[str, Any]) -> EpisodePayload:
    entity = _entity(raw)
    decorations = raw.get("decorations") or {}
    metadata = raw.get("metadata") or {}
    texts = entity.get("texts") or {}
    related = texts.get("related") or {}
    channel = related.get("channel") or {}
    show = related.get("show") or {}

    title = _first_not_none(metadata.get("name"), _text(texts, "title"))
    description = _first_not_none(
        metadata.get("description"), _text(texts, "description")
    )
    show_name = _first_not_none(metadata.get("showName"), _text(show, "title"))

    duration_ms = _first_not_none(metadata.get("duration"), decorations.get("duration"))
    aired_at_ms = _first_not_none(
        _iso_to_ms(metadata.get("startTimestamp")),
        _iso_to_ms(decorations.get("airDate")),
        _iso_to_ms(decorations.get("originalAirDate")),
    )
    expires_at_ms = _iso_to_ms(metadata.get("expiration"))

    return EpisodePayload(
        guid=entity.get("id") or "",
        title=title or "",
        short_title=_text(texts, "title", "short"),
        description=description,
        show=show_name,
        channel=_text(channel, "title"),
        images=XMImage.from_images(entity.get("images")),
        duration_ms=int(duration_ms) if duration_ms is not None else None,
        aired_at_ms=aired_at_ms,
        expires_at_ms=expires_at_ms,
    )


def show_payload(raw: dict[str, Any]) -> dict[str, Any]:
    """Builds the payload for a show entity or a search/page item wrapping one"""

    return _show_model(raw).model_dump()


def episode_payload(raw: dict[str, Any]) -> dict[str, Any]:
    """
    Builds the payload for an episode entity, catalog item or tuned detail

    Accepts a raw entity, a search/page item (with its `decorations`) and
    the entity/metadata dict the client's episode detail returns; the
    metadata from tuning fills in anything the catalog leaves out.
    """

    return _episode_model(raw).model_dump()


def show_detail_payload(
    entity: dict[str, Any], episodes: list[dict[str, Any]]
) -> dict[str, Any]:
    """Builds a show payload along with its list of episode payloads"""

    show = _show_model(entity)
    payload = ShowDetailPayload(
        **show.model_dump(),
        episodes=[_episode_model(item) for item in episodes],
    )
    return payload.model_dump()
