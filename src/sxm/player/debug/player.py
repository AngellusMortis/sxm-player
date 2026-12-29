"""Provide the debug player implementation."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, override

from sxm.player.players.base import BasePlayer
from sxm.player.workers import BaseWorker, DebugWorker

if TYPE_CHECKING:
    from sxm.player.models import PlayerState
    from sxm.player.runner import Runner


class DebugPlayer(BasePlayer):
    """Implement the debug player used for development."""

    @override
    @staticmethod
    def get_worker_args(
        runner: Runner,
        state: PlayerState,
        **kwargs: Any,
    ) -> list[tuple[type[BaseWorker], str, dict[str, Any]]] | None:
        # DebugWorker is only None when the debug module failed to import,
        # in which case DebugPlayer is never reached
        return [(DebugWorker, "debug", {})]  # type: ignore[ty:invalid-explicit-return]
