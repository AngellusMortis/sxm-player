from pathlib import Path
from typing import ClassVar, Iterable, List, Optional, Tuple, Type, Union

import click

from sxm_player.models import PlayerState
from sxm_player.players.base import BasePlayer, Option
from sxm_player.runner import Runner
from sxm_player.workers import BaseWorker, CLIPlayerWorker

DEFAULT_FILENAME = "player.mp3"

WorkerSpec = Tuple[Type[BaseWorker], str, dict]


class CLIPlayer(BasePlayer):
    """Records one or more channels directly from the SXM proxy."""

    params: ClassVar[List[click.Parameter]] = [
        Option(
            "--channel-id",
            required=True,
            multiple=True,
            type=str,
            help="SXM Channels to record",
            envvar="SXM_CLI_CHANNEL_ID",
        ),
        Option(
            "--filename",
            type=click.Path(dir_okay=False, writable=True, resolve_path=True),
            help="Path for output file (single --channel-id only)",
            envvar="SXM_CLI_FILENAME",
        ),
    ]

    @staticmethod
    def get_params() -> List[click.Parameter]:
        return CLIPlayer.params

    @staticmethod
    def get_worker_args(
        runner: Runner,
        state: PlayerState,
        host: str = "127.0.0.1",
        port: int = 9999,
        **kwargs,
    ) -> Optional[List[WorkerSpec]]:
        """
        Builds one `CLIPlayerWorker` spec per requested channel.

        Each worker records its own channel straight from the SXM proxy
        playlist at `http://{host}:{port}/{channel_id}.m3u8`.

        Raises
        ------
        click.UsageError
            When `--filename` is set alongside more than one channel.

        """

        context = click.get_current_context()

        channels = CLIPlayer._normalize_channels(context.meta["channel_id"])
        filename: Optional[str] = context.meta["filename"]

        if len(channels) > 1 and filename is not None:
            raise click.UsageError(
                "--filename can only be used with a single --channel-id"
            )

        specs: List[WorkerSpec] = []
        for channel in channels:
            if len(channels) == 1:
                name = "cli_player"
                out_filename = filename or DEFAULT_FILENAME
            else:
                name = f"cli_player_{channel}"
                out_filename = CLIPlayer._channel_filename(channel)

            params = {
                "filename": out_filename,
                "channel_id": channel,
                "stream_url": f"http://{host}:{port}/{channel}.m3u8",
                "sxm_status": state.sxm_running,
                "stream_data": (channel, None),
                "raw_live_data": state.get_raw_live(),
            }
            specs.append((CLIPlayerWorker, name, params))

        return specs

    @staticmethod
    def _normalize_channels(value: Union[str, Iterable[str]]) -> List[str]:
        """
        Flattens the `--channel-id` value into a deduplicated channel list.

        Click iterates any non-list value feeding a multiple option, so a
        bare string from a config file arrives one character per item;
        single-character items are rejoined into one channel id.
        """

        if isinstance(value, str):
            channels = [value]
        else:
            channels = list(value)
            if channels and all(len(channel) == 1 for channel in channels):
                channels = ["".join(channels)]

        return list(dict.fromkeys(channel for channel in channels if channel))

    @staticmethod
    def _channel_filename(channel: str) -> str:
        """
        Inserts a channel id between the default filename's stem and suffix.

        `player.mp3` + `octane` becomes `player.octane.mp3`.
        """

        path = Path(DEFAULT_FILENAME)
        return str(path.with_name(f"{path.stem}.{channel}{path.suffix}"))
