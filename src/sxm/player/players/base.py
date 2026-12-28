"""Provide the base player class."""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, Annotated, Any

from cyclopts import Parameter

if TYPE_CHECKING:
    from sxm.player.models import PlayerState
    from sxm.player.runner import Runner
    from sxm.player.workers import BaseWorker


class PlayerParam:
    """One Cyclopts option a player class contributes to `sxm player`."""

    def __init__(
        self,
        name: str,
        annotation: Any,  # noqa: ANN401
        default: Any = None,  # noqa: ANN401
        *,
        required: bool = False,
        help: str = "",  # noqa: A002
        env_var: str | None = None,
        env_var_split: Any = None,  # noqa: ANN401
    ) -> None:
        self.name = name
        self.annotation = annotation
        self.default = default
        self.required = required
        self.help = help
        self.env_var = env_var
        self.env_var_split = env_var_split

    def as_annotated(self) -> Any:  # noqa: ANN401
        """Return the `Annotated[...]` type for the parameter."""
        kwargs: dict[str, Any] = {}
        if self.help:
            kwargs["help"] = inspect.cleandoc(self.help)
        if self.env_var is not None:
            kwargs["env_var"] = self.env_var
        if self.env_var_split is not None:
            kwargs["env_var_split"] = self.env_var_split
        if self.required:
            kwargs["required"] = True
        return Annotated[self.annotation, Parameter(**kwargs)]


class BasePlayer:
    """Define the base class for audio players."""

    @staticmethod
    def get_params() -> list[PlayerParam]:
        """Get the parameters for the player."""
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
