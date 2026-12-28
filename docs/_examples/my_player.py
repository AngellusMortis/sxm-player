"""A player class whose worker logs whether SXM is up."""

from typing import ClassVar, List, Optional, Tuple, Type

import click

from sxm.player import (
    BasePlayer,
    BaseWorker,
    Option,
    PlayerState,
    Runner,
    SXMLoopedWorker,
)


class MyWorker(SXMLoopedWorker):
    NAME = "my_player"

    def __init__(self, my_option: str, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.my_option = my_option

    def loop(self) -> None:
        self._log.info(f"SXM is up: {self._state.sxm_running} ({self.my_option})")


class MyPlayer(BasePlayer):
    params: ClassVar[List[click.Parameter]] = [
        Option("--my-option", type=str, default="hello", help="An extra option"),
    ]

    @staticmethod
    def get_params() -> List[click.Parameter]:
        return MyPlayer.params

    @staticmethod
    def get_worker_args(
        runner: Runner, state: PlayerState, **kwargs
    ) -> Optional[List[Tuple[Type[BaseWorker], str, dict]]]:
        context = click.get_current_context()
        params = {
            "my_option": context.meta["my_option"],
            "sxm_status": state.sxm_running,
        }
        return [(MyWorker, MyWorker.NAME, params)]
