"""Provide the base player class."""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, Any

import click

if TYPE_CHECKING:
    from sxm.player.models import PlayerState
    from sxm.player.runner import Runner
    from sxm.player.workers import BaseWorker


class BasePlayer:
    """Define the base class for audio players."""

    @staticmethod
    def get_params() -> list[click.Parameter]:
        """Get the click parameters for the player."""
        return []

    @staticmethod
    def get_worker_args(
        runner: Runner,  # noqa: ARG004
        state: PlayerState,  # noqa: ARG004
        **_kwargs: Any,
    ) -> list[tuple[type[BaseWorker], str, dict[str, Any]]] | None:
        """
        Return one (worker class, worker name, worker kwargs) spec per.

        worker the player wants spawned, or `None` when the player spawns
        its workers itself (the debug player does so via events).
        """
        return None


class Option(click.Option):
    """Extend click's option to support player-specific flags."""

    def __init__(self, *params_decls: Any, **kwargs: Any) -> None:
        if "help" in kwargs:
            kwargs["help"] = inspect.cleandoc(kwargs["help"])

        super().__init__(params_decls, **kwargs)
