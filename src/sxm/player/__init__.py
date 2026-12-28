"""Top-level package for sxm.player."""

from __future__ import annotations

from sxm.player.event_queue import EventMessage, EventTypes, Queue

# the root package is the public API surface. It re-exports the documented
# building blocks (players, workers, the supervised runtime, the event
# queue, the shared state and archive metadata models, and the shutdown
# signal); internal machinery (`handlers`, `utils`, the CLI wiring) and the
# dev-only `debug/` classes stay in their subpackages.
from sxm.player.models import DBEpisode, DBSong, Episode, PlayerState, Song
from sxm.player.players import BasePlayer, CLIPlayer, PlayerParam
from sxm.player.runner import Runner
from sxm.player.signals import TerminateInterrupt
from sxm.player.workers import (
    ArchiveWorker,
    BaseWorker,
    CLIPlayerWorker,
    ComboLoopedWorker,
    EventedWorker,
    HLSLoopedWorker,
    HLSStatusSubscriber,
    HLSWorker,
    InterruptableWorker,
    LoopedWorker,
    ProcessorWorker,
    ServerWorker,
    StatusWorker,
    SXMLoopedWorker,
    SXMStatusSubscriber,
)

__author__ = """Christopher Bailey"""
__email__ = "cbailey@mort.is"

__all__ = [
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
