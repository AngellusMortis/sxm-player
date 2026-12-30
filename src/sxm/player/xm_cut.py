"""
Embed an XM Cut's metadata into a spliced file.

A spliced song or show carries the `XMCutMarker`/`XMEpisodeMarker` it was
spliced from as a JSON string in a custom tag, so the live-stream metadata
stays recoverable from the file alone — a fallback when better metadata
cannot be located. `.aac` (ADTS) has no tag container, so embedding there
is a no-op.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

from mutagen import MutagenError
from mutagen.id3 import ID3, TXXX, ID3NoHeaderError
from mutagen.mp4 import MP4

if TYPE_CHECKING:
    from pathlib import Path

    from sxm.models import XMCutMarker, XMEpisodeMarker

__all__ = ["embed_xm_cut", "read_xm_cut"]

logger = logging.getLogger(__name__)

# MP4 free-form atom key, and the ID3v2 TXXX description, for the embed.
MP4_KEY = "----:com.sxmplayer:xm-cut"
ID3_KEY = "sxm:xm-cut"


def _payload(cut: XMCutMarker | XMEpisodeMarker) -> str:
    """Serialize the whole marker, nested cut included, as JSON."""
    return cut.model_dump_json()


def embed_xm_cut(path: Path, cut: XMCutMarker | XMEpisodeMarker) -> None:
    """
    Embed `cut` into `path` as a custom tag.

    Swallows tag-write errors: the splice already succeeded, and a bad
    embed must not kill the worker.
    """
    try:
        if path.suffix.lower() == ".m4a":
            _embed_mp4(path, _payload(cut))
        elif path.suffix.lower() == ".mp3":
            _embed_id3(path, _payload(cut))
    except Exception:
        logger.exception("failed to embed XM Cut metadata in %s", path)


def _embed_mp4(path: Path, payload: str) -> None:
    audio = MP4(str(path))
    audio[MP4_KEY] = payload.encode()
    audio.save()


def _embed_id3(path: Path, payload: str) -> None:
    try:
        tags = ID3(str(path))
    except ID3NoHeaderError:
        tags = ID3()
    tags.setall("TXXX", [TXXX(encoding=3, desc=ID3_KEY, text=[payload])])
    tags.save(str(path))


def read_xm_cut(path: Path) -> dict[str, Any] | None:
    """Read the embedded XM Cut JSON from `path`, or `None` on a miss."""
    try:
        if path.suffix.lower() == ".m4a":
            return _read_mp4(path)
        if path.suffix.lower() == ".mp3":
            return _read_id3(path)
    except (MutagenError, OSError, ValueError):
        return None
    return None


def _read_mp4(path: Path) -> dict[str, Any] | None:
    audio = MP4(str(path))
    value = audio.get(MP4_KEY)
    if not value:
        return None
    return json.loads(value[0].decode())


def _read_id3(path: Path) -> dict[str, Any] | None:
    tags = ID3(str(path))
    for frame in tags.getall("TXXX"):
        if frame.desc == ID3_KEY:
            return json.loads(frame.text[0])
    return None
