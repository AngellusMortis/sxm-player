"""A player class whose worker logs whether SXM is up."""

from __future__ import annotations

from typing import Any, ClassVar

from typing_extensions import override  # noqa: UP035  # typing.override is 3.12+, floor is 3.11

from sxm.player import BasePlayer, BaseWorker, PlayerParam, PlayerState, Runner
from sxm.player.workers import SXMLoopedWorker


class MyWorker(SXMLoopedWorker):
    """A worker that logs the SXM status and the --my-option value."""

    NAME = "my_player"

    def __init__(self, my_option: str, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.my_option = my_option

    def loop(self) -> None:
        self._log.info(f"SXM is up: {self._state.sxm_running} ({self.my_option})")


class MyPlayer(BasePlayer):
    """A player that runs a MyWorker with a --my-option."""

    params: ClassVar[list[PlayerParam]] = [
        PlayerParam(
            "my_option",
            str,
            default="hello",
            help="An extra option",
        ),
    ]

    @override
    @staticmethod
    def get_params() -> list[PlayerParam]:
        return MyPlayer.params

    @override
    @staticmethod
    def get_worker_args(
        runner: Runner, state: PlayerState, **kwargs: Any
    ) -> list[tuple[type[BaseWorker], str, dict[str, Any]]] | None:
        params = {
            "my_option": kwargs.get("my_option", "hello"),
            "sxm_status": state.sxm_running,
        }
        return [(MyWorker, "my_player", params)]
