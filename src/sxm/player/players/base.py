import inspect
from typing import List, Optional, Tuple, Type

import click

from sxm.player.models import PlayerState
from sxm.player.runner import Runner
from sxm.player.workers import BaseWorker


class BasePlayer:
    @staticmethod
    def get_params() -> List[click.Parameter]:
        return []

    @staticmethod
    def get_worker_args(
        runner: Runner, state: PlayerState, **kwargs
    ) -> Optional[List[Tuple[Type[BaseWorker], str, dict]]]:
        """
        Returns one (worker class, worker name, worker kwargs) spec per
        worker the player wants spawned, or `None` when the player spawns
        its workers itself (the debug player does so via events).
        """

        return None


class Option(click.Option):
    def __init__(self, *params_decls, **kwargs):
        if "help" in kwargs:
            kwargs["help"] = inspect.cleandoc(kwargs["help"])

        super().__init__(params_decls, **kwargs)
