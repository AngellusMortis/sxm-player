from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sxm.player.players.base import BasePlayer
from sxm.player.workers import BaseWorker, DebugWorker

if TYPE_CHECKING:
    from sxm.player.models import PlayerState
    from sxm.player.runner import Runner


class DebugPlayer(BasePlayer):
    @staticmethod
    def get_worker_args(
        runner: Runner,  # noqa: ARG004
        state: PlayerState,  # noqa: ARG004
        **kwargs: Any,  # noqa: ARG004
    ) -> list[tuple[type[BaseWorker], str, dict]] | None:
        # DebugWorker is only None when the debug module failed to import,
        # in which case DebugPlayer is never reached
        return [(DebugWorker, "debug", {})]  # type: ignore[ty:invalid-explicit-return]
