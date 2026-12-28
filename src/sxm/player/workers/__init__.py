"""Export the worker implementations."""

from __future__ import annotations

from sxm.player.workers.cli import CLIPlayerWorker
from sxm.player.workers.hls import HLSWorker
from sxm.player.workers.processor import ProcessorWorker
from sxm.player.workers.server import ServerWorker
from sxm.player.workers.status import StatusWorker

from .archiver import ArchiveWorker
from .base import (
    BaseWorker,
    ComboLoopedWorker,
    EventedWorker,
    HLSLoopedWorker,
    HLSStatusSubscriber,
    InterruptableWorker,
    LoopedWorker,
    SXMLoopedWorker,
    SXMStatusSubscriber,
)

# debug.py is not included in published package
try:
    from sxm.player.debug.worker import DebugWorker
except ImportError:
    DebugWorker = None

__all__ = [
    "ArchiveWorker",
    "BaseWorker",
    "CLIPlayerWorker",
    "ComboLoopedWorker",
    "DebugWorker",
    "EventedWorker",
    "HLSLoopedWorker",
    "HLSStatusSubscriber",
    "HLSWorker",
    "InterruptableWorker",
    "LoopedWorker",
    "ProcessorWorker",
    "SXMLoopedWorker",
    "SXMStatusSubscriber",
    "ServerWorker",
    "StatusWorker",
]
