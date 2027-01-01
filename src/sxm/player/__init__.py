"""Top-level package for sxm.player."""

from __future__ import annotations

from importlib import import_module as _import_module
from typing import Any as _Any

from sxm.player.event_queue import EventMessage, EventTypes, Queue


# the root package is the public API surface. It re-exports the documented
# building blocks (players, workers, the supervised runtime, the event
# queue, the shared state and archive metadata models, and the shutdown
# signal); internal machinery (`handlers`, `utils`, the CLI wiring) and the
# dev-only `debug/` classes stay in their subpackages.
def __getattr__(name: str) -> _Any:  # noqa: ANN401  # type: ignore[valid-type]
    # the player extra (mutagen/psutil/sqlalchemy) ships these; without it
    # the base install still runs `sxm server`, so resolve lazily and let
    # the `sxm` CLI's player/db stubs explain

    modules = {
        "DBEpisode": "sxm.player.models",
        "DBSong": "sxm.player.models",
        "Episode": "sxm.player.models",
        "PlayerState": "sxm.player.models",
        "Song": "sxm.player.models",
        "BasePlayer": "sxm.player.players",
        "CLIPlayer": "sxm.player.players",
        "PlayerParam": "sxm.player.players",
        "Runner": "sxm.player.runner",
        "TerminateInterrupt": "sxm.player.signals",
        "ArchiveWorker": "sxm.player.workers",
        "BaseWorker": "sxm.player.workers",
        "CLIPlayerWorker": "sxm.player.workers",
        "ComboLoopedWorker": "sxm.player.workers",
        "EventedWorker": "sxm.player.workers",
        "HLSLoopedWorker": "sxm.player.workers",
        "HLSStatusSubscriber": "sxm.player.workers",
        "HLSWorker": "sxm.player.workers",
        "InterruptableWorker": "sxm.player.workers",
        "LoopedWorker": "sxm.player.workers",
        "ProcessorWorker": "sxm.player.workers",
        "ServerWorker": "sxm.player.workers",
        "StatusWorker": "sxm.player.workers",
        "SXMLoopedWorker": "sxm.player.workers",
        "SXMStatusSubscriber": "sxm.player.workers",
    }
    if name in modules:
        return getattr(_import_module(modules[name]), name)
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


__author__ = """Christopher Bailey"""
__email__ = "cbailey@mort.is"

__all__ = [  # noqa: F822
    "ArchiveWorker",
    "BasePlayer",
    "BaseWorker",
    "CLIPlayer",
    "CLIPlayerWorker",
    "ComboLoopedWorker",
    "DBEpisode",
    "DBSong",
    "Episode",
    "EventMessage",
    "EventTypes",
    "EventedWorker",
    "HLSLoopedWorker",
    "HLSStatusSubscriber",
    "HLSWorker",
    "InterruptableWorker",
    "LoopedWorker",
    "PlayerParam",
    "PlayerState",
    "ProcessorWorker",
    "Queue",
    "Runner",
    "SXMLoopedWorker",
    "SXMStatusSubscriber",
    "ServerWorker",
    "Song",
    "StatusWorker",
    "TerminateInterrupt",
]
