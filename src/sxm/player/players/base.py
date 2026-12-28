from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, Any

import click

if TYPE_CHECKING:
    from sxm.player.models import PlayerState
    from sxm.player.runner import Runner
    from sxm.player.workers import BaseWorker


class BasePlayer:
    @staticmethod
    def get_params() -> list[click.Parameter]:
        return []

    @staticmethod
    def get_worker_args(
        runner: Runner,  # noqa: ARG004
        state: PlayerState,  # noqa: ARG004
        **_kwargs: Any,
    ) -> list[tuple[type[BaseWorker], str, dict[str, Any]]] | None:
        """
        Returns one (worker class, worker name, worker kwargs) spec per
        worker the player wants spawned, or `None` when the player spawns
        its workers itself (the debug player does so via events).
        """

        return None


class Option(click.Option):
    def __init__(self, *params_decls: Any, **kwargs: Any) -> None:
        if "help" in kwargs:
            kwargs["help"] = inspect.cleandoc(kwargs["help"])

        super().__init__(params_decls, **kwargs)
