"""Top-level package for sxm_player."""

# the root package is the public API surface. It re-exports the documented
# building blocks (players, workers, the supervised runtime, the event
# queue, the shared state and archive metadata models, and the shutdown
# signal); internal machinery (`handlers`, `utils`, the CLI wiring) and the
# dev-only `debug/` classes stay in their subpackages.
from sxm_player.models import DBEpisode, DBSong, Episode, PlayerState, Song
from sxm_player.players import BasePlayer, CLIPlayer, Option
from sxm_player.queue import EventMessage, EventTypes, Queue
from sxm_player.runner import Runner
from sxm_player.signals import TerminateInterrupt
from sxm_player.workers import (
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
__version__ = "0.2.5"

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
    "Option",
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
