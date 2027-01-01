"""
Provide the Discord audio player implementation.

Filled in by later phases of the discord-merge plan: this module is the
Phase 1 scaffold; the worker, audio, views, embeds and state modules are
minimal stubs until their phases land.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, override

from sxm.player.players.base import BasePlayer, PlayerParam
from sxm.player.workers import BaseWorker

if TYPE_CHECKING:
    from sxm.player.models import PlayerState
    from sxm.player.runner import Runner

WorkerSpec = tuple[type[BaseWorker], str, dict[str, Any]]


class DiscordPlayer(BasePlayer):
    """Play SXM radio in a Discord voice channel."""

    params: ClassVar[list[PlayerParam]] = [
        PlayerParam(
            "token",
            str,
            required=True,
            help="Discord bot token",
            env_var="SXM_DISCORD_TOKEN",
        ),
        PlayerParam(
            "root_command",
            str,
            default="music",
            help="Root slash command",
            env_var="SXM_DISCORD_ROOT_COMMAND",
        ),
        PlayerParam(
            "description",
            str,
            default="SXM radio bot for Discord",
            help="Bot description inside of Discord",
        ),
        PlayerParam(
            "output_channel_id",
            int | None,
            default=None,
            help="Discord channel ID for various bot status updates",
            env_var="SXM_DISCORD_OUTPUT_CHANNEL",
        ),
    ]

    @override
    @staticmethod
    def get_params() -> list[PlayerParam]:
        return DiscordPlayer.params

    @override
    @staticmethod
    def get_worker_args(
        runner: Runner,
        state: PlayerState,
        **kwargs: Any,
    ) -> list[WorkerSpec] | None:
        # discord.py is an optional dependency: the worker (and with it the
        # whole bot) is only importable when the `discord` extra is installed
        from sxm.player.discord.worker import (  # noqa: PLC0415
            DiscordWorker,  # type: ignore[ty:missing-module-member]  # Phase 2 fills in the worker stub
        )

        params = {
            "token": kwargs.get("token"),
            "description": kwargs.get("description"),
            "output_channel_id": kwargs.get("output_channel_id"),
            "sxm_status": state.sxm_running,
            "stream_data": state.stream_data,
            "raw_live_data": state.get_raw_live(),
        }

        output_folder = kwargs.get("output_folder")
        if output_folder is not None:
            params["processed_folder"] = str(Path(output_folder) / "processed")

        return [(DiscordWorker, "discord", params)]
