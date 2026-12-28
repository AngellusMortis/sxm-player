"""Provide the CLI audio player implementation."""

from __future__ import annotations

import sys
import textwrap
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

import cyclopts
from typing_extensions import override  # noqa: UP035  # typing.override is 3.12+, floor is 3.11

from sxm.player.players.base import BasePlayer, PlayerParam
from sxm.player.utils import MP3_BITRATE, AudioFormat
from sxm.player.workers import BaseWorker, CLIPlayerWorker

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sxm.player.models import PlayerState
    from sxm.player.runner import Runner

WorkerSpec = tuple[type[BaseWorker], str, dict[str, Any]]


class CLIPlayer(BasePlayer):
    """Records one or more channels directly from the SXM proxy."""

    params: ClassVar[list[PlayerParam]] = [
        PlayerParam(
            "channel_id",
            list[str],
            required=True,
            help="SXM Channels to record",
            env_var="SXM_CLI_CHANNEL_ID",
            env_var_split=lambda _hint, value: value.split(","),
        ),
        PlayerParam(
            "filename",
            str | None,
            default=None,
            help="Path for output file (single --channel-id only)",
            env_var="SXM_CLI_FILENAME",
        ),
    ]

    @override
    @staticmethod
    def get_params() -> list[PlayerParam]:
        return CLIPlayer.params

    @override
    @staticmethod
    def get_worker_args(
        runner: Runner,
        state: PlayerState,
        host: str = "127.0.0.1",
        port: int = 9999,
        **kwargs: Any,
    ) -> list[WorkerSpec] | None:
        """
        Build the worker specs for the requested channels.

        Without an output folder, each channel records its own audio file
        straight from the SXM proxy playlist. With an output folder, the
        channels feed the per-channel archiving pipeline instead, and a
        recording worker is only spawned when `--filename` names a file.

        Raises
        ------
        cyclopts.CycloptsError
            When `--filename` is set alongside more than one channel.

        """
        channels = CLIPlayer._normalize_channels(kwargs.get("channel_id"))
        filename = kwargs.get("filename")

        if len(channels) > 1 and filename is not None:
            msg = "--filename can only be used with a single --channel-id"
            raise cyclopts.CycloptsError(msg)

        audio_format = AudioFormat(kwargs.get("audio_format") or AudioFormat.M4A)
        default_filename = f"player.{audio_format.value}"
        if filename is not None:
            CLIPlayer._warn_filename_codec(filename, audio_format)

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

        specs: list[WorkerSpec] = []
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
    def _normalize_channels(value: str | Iterable[str] | None) -> list[str]:
        """
        Flattens the `--channel-id` value into a deduplicated channel list.

        A bare string from a config file arrives one character per item;
        single-character items are rejoined into one channel id.
        """
        if value is None:
            return []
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
        Insert a channel id between the base filename's stem and suffix.

        `player.m4a` + `octane` becomes `player.octane.m4a`.
        """
        path = Path(base_filename)

        return str(path.with_name(f"{path.stem}.{channel}{path.suffix}"))

    @staticmethod
    def _warn_filename_codec(filename: str, audio_format: AudioFormat) -> None:
        """
        Warns when an explicit `--filename` names a container that fights.

        the requested `--format`. The extension decides what ffmpeg writes
        (it must, or the file would not be playable), so the warning spells
        out the consequence instead of overriding either side.
        """
        ext = Path(filename).suffix.lower()

        expected = f".{audio_format.value}"
        if ext not in (".mp3", ".m4a", ".aac") or ext == expected:
            return

        if ext == ".mp3":
            target = f"a lossy {MP3_BITRATE} MP3 re-encode of the source AAC audio"
        elif ext == ".aac":
            target = "raw ADTS AAC audio"
        else:
            target = "the source AAC audio in an M4A container"

        message = (
            f'--filename "{filename}" ends in "{ext}", but --format is '
            f'"{audio_format.value}". The filename extension decides what '
            f"ffmpeg writes, so the recording will contain {target}. "
            f'Name the file "{expected}" to keep the selected format, or pass '
            f"--format {ext.lstrip('.')}."
        )

        border = "!" * 78
        body = "\n".join(f"!! {line}" for line in textwrap.wrap(message, 74))
        print(f"\n{border}\n{body}\n{border}", file=sys.stderr)  # noqa: T201
