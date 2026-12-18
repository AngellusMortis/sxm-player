from typing import List, Optional, Tuple, Type

from sxm.player.models import PlayerState
from sxm.player.players.base import BasePlayer
from sxm.player.runner import Runner
from sxm.player.workers import BaseWorker, DebugWorker


class DebugPlayer(BasePlayer):
    @staticmethod
    def get_worker_args(
        runner: Runner, state: PlayerState, **kwargs
    ) -> Optional[List[Tuple[Type[BaseWorker], str, dict]]]:
        # DebugWorker is only None when the debug module failed to import,
        # in which case DebugPlayer is never reached
        return [(DebugWorker, "debug", {})]  # type: ignore[ty:invalid-explicit-return]
