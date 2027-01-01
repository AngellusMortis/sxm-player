"""Provide the Discord player's queued-item models."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from sxm.models import XMChannel
    from sxm.player.models import Episode, Song

__all__ = ["QueuedItem"]


class QueuedItem(BaseModel):
    """Model one item in the Discord play queue."""

    audio_file: Song | Episode | None = None
    stream_data: tuple[XMChannel, str] | None = None

    # the discord.py audio source playing this item; set by the audio player
    source: Any | None = None

    model_config = ConfigDict(arbitrary_types_allowed=True)
