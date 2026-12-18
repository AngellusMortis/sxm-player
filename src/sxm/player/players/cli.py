import os
import textwrap
from pathlib import Path
from typing import ClassVar, Iterable, List, Optional, Tuple, Type, Union

import click
import typer

from sxm.player.models import PlayerState
from sxm.player.players.base import BasePlayer, Option
from sxm.player.runner import Runner
from sxm.player.utils import MP3_BITRATE
from sxm.player.workers import BaseWorker, CLIPlayerWorker

DEFAULT_FILENAME = "player.m4a"
EXPORT_FILENAME = "player.mp3"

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
        Builds the worker specs for the requested channels.

        Without an output folder, each channel records its own audio file
        straight from the SXM proxy playlist. With an output folder, the
        channels feed the per-channel archiving pipeline instead, and a
        recording worker is only spawned when `--filename` names a file.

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

        export_mp3 = bool(kwargs.get("export_mp3"))
        default_filename = EXPORT_FILENAME if export_mp3 else DEFAULT_FILENAME
        if filename is not None:
            CLIPlayer._warn_filename_codec(filename, export_mp3)

        output_folder = kwargs.get("output_folder")
        if output_folder is not None:
            # the main loop spawns the per-channel HLS recorders (and their
            # archiver/processor) once the SXM catalog resolves these
            state.archive_channels = channels

            if filename is None:
                return []

            return [
                (
                    CLIPlayerWorker,
                    "cli_player",
                    {
                        "filename": filename,
                        "channel_id": channels[0],
                        "stream_url": f"http://{host}:{port}/api/channels/{channels[0]}/live.m3u8",
                        "sxm_status": state.sxm_running,
                        "stream_data": (channels[0], None),
                        "raw_live_data": state.get_raw_live(),
                    },
                )
            ]

        specs: List[WorkerSpec] = []
        for channel in channels:
            if len(channels) == 1:
                name = "cli_player"
                out_filename = filename or default_filename
            else:
                name = f"cli_player_{channel}"
                out_filename = CLIPlayer._channel_filename(channel, default_filename)

            params = {
                "filename": out_filename,
                "channel_id": channel,
                "stream_url": f"http://{host}:{port}/api/channels/{channel}/live.m3u8",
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
    def _channel_filename(channel: str, base_filename: str) -> str:
        """
        Inserts a channel id between the base filename's stem and suffix.

        `player.m4a` + `octane` becomes `player.octane.m4a`.
        """

        path = Path(base_filename)
        return str(path.with_name(f"{path.stem}.{channel}{path.suffix}"))

    @staticmethod
    def _warn_filename_codec(filename: str, export_mp3: bool) -> None:
        """
        Warns when an explicit `--filename` names a container that fights
        the requested codec. The extension decides what ffmpeg writes (it
        must, or the file would not be playable), so the warning spells
        out the consequence instead of overriding either side.
        """

        ext = os.path.splitext(filename)[1].lower()
        if ext not in (".mp3", ".m4a", ".aac") or (ext == ".mp3") == export_mp3:
            return

        if ext == ".mp3":
            message = (
                f'--filename "{filename}" ends in ".mp3", which forces a '
                f"lossy {MP3_BITRATE} MP3 re-encode of the source AAC audio. "
                "Pass --export-mp3 to make the MP3 export explicit, or "
                "use an .m4a filename to keep the source audio untouched."
            )
        else:
            message = (
                f'--export-mp3 was passed, but --filename "{filename}" '
                f'names an AAC file ("{ext}"); the recording keeps the '
                "source AAC audio. Name the file .mp3 to export MP3, or "
                "drop --export-mp3."
            )

        border = "!" * 78
        body = "\n".join(f"!! {line}" for line in textwrap.wrap(message, 74))
        typer.secho(
            f"\n{border}\n{body}\n{border}",
            fg=typer.colors.BRIGHT_RED,
            bold=True,
            err=True,
        )
