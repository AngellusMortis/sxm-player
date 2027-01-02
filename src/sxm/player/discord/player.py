"""Provide the Discord audio player implementation."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, override

from cyclopts import exceptions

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
        from sxm.player.discord.worker import DiscordWorker  # noqa: PLC0415

        token = kwargs.get("token")
        if not token:
            msg = (
                "Discord bot token is not set. Pass --token or set "
                "SXM_DISCORD_TOKEN in the environment or the repo's .env "
                "file."
            )
            raise exceptions.CycloptsError(msg)

        params = {
            "token": token,
            "description": kwargs.get("description"),
            "output_channel_id": kwargs.get("output_channel_id"),
            "sxm_status": state.sxm_running,
            "stream_data": state.stream_data,
            "channels": state.get_raw_channels(),
            "raw_live_data": state.get_raw_live(),
        }

        output_folder = kwargs.get("output_folder")
        if output_folder is not None:
            params["processed_folder"] = str(Path(output_folder) / "processed")

        return [(DiscordWorker, "discord", params)]
