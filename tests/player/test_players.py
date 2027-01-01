"""Tests for the audio players."""

from __future__ import annotations

from typing import Any

import cyclopts
import pytest

from sxm.player.discord.player import DiscordPlayer
from sxm.player.models import PlayerState
from sxm.player.players import BasePlayer, CLIPlayer
from sxm.player.runner import Runner
from sxm.player.utils import AudioFormat
from sxm.player.workers import BaseWorker, CLIPlayerWorker


def test_base_player_has_no_params() -> None:
    """Test BasePlayer.get_params declaring no params."""
    assert BasePlayer.get_params() == []


def test_base_player_has_no_worker_args() -> None:
    """Test BasePlayer.get_worker_args returning None."""
    runner = Runner(None, debug=False)

    try:
        assert BasePlayer.get_worker_args(runner, PlayerState()) is None
    finally:
        runner.stop_queues()


def test_cli_player_params() -> None:
    """Test CLIPlayer.get_params listing the channel id and filename options."""
    param_names = [param.name for param in CLIPlayer.get_params()]

    assert param_names == ["channel_id", "filename"]


def _discord_player_specs(
    **kwargs: Any,
) -> list[tuple[type[BaseWorker], str, dict[str, Any]]] | None:
    # builds the DiscordPlayer specs for the given parsed option values the
    # way `_supervise` forwards them from `main`'s **player_options
    state = PlayerState()
    runner = Runner(None, debug=False)

    try:
        specs = DiscordPlayer.get_worker_args(runner, state, **kwargs)
    finally:
        runner.stop_queues()

    return specs


def test_discord_player_params() -> None:
    """Test DiscordPlayer.get_params listing the token and bot options."""
    param_names = [param.name for param in DiscordPlayer.get_params()]

    assert param_names == [
        "token",
        "root_command",
        "description",
        "output_channel_id",
    ]


def test_discord_player_worker_args() -> None:
    """Test DiscordPlayer.get_worker_args building the worker spec."""
    from sxm.player.discord.worker import DiscordWorker  # noqa: PLC0415

    specs = _discord_player_specs(
        token="discord-token", description="desc", output_channel_id=123
    )

    assert specs is not None
    assert len(specs) == 1
    assert specs[0][0] is DiscordWorker
    assert specs[0][1] == "discord"
    assert specs[0][2]["token"] == "discord-token"
    assert specs[0][2]["description"] == "desc"
    assert specs[0][2]["output_channel_id"] == 123


def test_discord_player_worker_args_missing_token() -> None:
    """Test DiscordPlayer.get_worker_args failing with a message naming .env."""
    with pytest.raises(cyclopts.CycloptsError, match=r"\.env"):
        _discord_player_specs()


def test_discord_player_worker_args_empty_token() -> None:
    """Test DiscordPlayer.get_worker_args failing on an empty token."""
    with pytest.raises(cyclopts.CycloptsError, match=r"\.env"):
        _discord_player_specs(token="")


def test_discord_player_worker_args_output_folder() -> None:
    """Test DiscordPlayer.get_worker_args deriving the processed folder."""
    specs = _discord_player_specs(token="discord-token", output_folder="/tmp/out")

    assert specs is not None
    assert specs[0][2]["processed_folder"] == "/tmp/out/processed"


def _cli_player_specs(
    channel_id: tuple[str, ...], filename: str | None, **kwargs: Any
) -> tuple[list[tuple[type[BaseWorker], str, dict[str, Any]]] | None, PlayerState]:
    # builds the CLIPlayer specs for the given parsed option values the way
    # `_supervise` forwards them from `main`'s **player_options
    state = PlayerState()
    runner = Runner(None, debug=False)

    try:
        specs = CLIPlayer.get_worker_args(
            runner, state, channel_id=channel_id, filename=filename, **kwargs
        )
    finally:
        runner.stop_queues()

    return specs, state


def test_cli_player_worker_args() -> None:
    """Test CLIPlayer.get_worker_args building the worker spec for one channel."""
    # the runner hands the parsed option values in when the player was
    # selected on the command line; `get_worker_args` turns them into worker kwargs
    specs, state = _cli_player_specs(("octane",), "out.m4a")

    assert specs == [
        (
            CLIPlayerWorker,
            "cli_player",
            {
                "filename": "out.m4a",
                "channel_id": "octane",
                "stream_url": "http://127.0.0.1:9999/api/channels/octane/live.m3u8",
                "sxm_status": False,
                "stream_data": ("octane", None),
                "raw_live_data": (None, None, None, None),
            },
        )
    ]
    assert state.archive_channels == []


def test_cli_player_worker_args_default_filename() -> None:
    """Test CLIPlayer.get_worker_args using the default filename."""
    # a single channel without --filename records into the default file,
    # which keeps the source AAC audio in an m4a container
    specs, _state = _cli_player_specs(("octane",), None)

    assert specs is not None
    assert len(specs) == 1
    assert specs[0][1] == "cli_player"
    assert specs[0][2]["filename"] == "player.m4a"


def test_cli_player_worker_args_multiple_channels() -> None:
    """Test CLIPlayer.get_worker_args building one worker spec per channel."""
    # each channel gets its own worker, proxy playlist, and per-channel
    # output file derived from the default filename
    specs, _state = _cli_player_specs(("octane", "nitro"), None)

    assert specs is not None
    assert [(spec[1], spec[2]["filename"]) for spec in specs] == [
        ("cli_player_octane", "player.octane.m4a"),
        ("cli_player_nitro", "player.nitro.m4a"),
    ]
    assert (
        specs[0][2]["stream_url"]
        == "http://127.0.0.1:9999/api/channels/octane/live.m3u8"
    )
    assert (
        specs[1][2]["stream_url"]
        == "http://127.0.0.1:9999/api/channels/nitro/live.m3u8"
    )
    assert specs[0][2]["channel_id"] == "octane"
    assert specs[1][2]["channel_id"] == "nitro"


def test_cli_player_worker_args_dedupes_channels() -> None:
    """Test CLIPlayer.get_worker_args collapsing a repeated channel."""
    # a duplicated channel would collide with the worker-name registry,
    # so repeats collapse into a single single-channel spec
    specs, _state = _cli_player_specs(("octane", "octane"), None)

    assert specs == [
        (
            CLIPlayerWorker,
            "cli_player",
            {
                "filename": "player.m4a",
                "channel_id": "octane",
                "stream_url": "http://127.0.0.1:9999/api/channels/octane/live.m3u8",
                "sxm_status": False,
                "stream_data": ("octane", None),
                "raw_live_data": (None, None, None, None),
            },
        )
    ]


def test_cli_player_filename_requires_single_channel() -> None:
    """Test CLIPlayer.get_worker_args rejecting a filename for several channels."""
    # --filename selects the output for the one channel being recorded;
    # with several channels the per-channel files are derived instead
    with pytest.raises(cyclopts.CycloptsError, match="single --channel-id"):
        _cli_player_specs(("octane", "nitro"), "out.m4a")


def test_cli_player_normalizes_config_file_string() -> None:
    """Test CLIPlayer.get_worker_args rejoining a channel id split into characters."""
    # a bare string feeding a multiple option arrives one character per
    # item, so a config file's `channel_id = "octane"` is rejoined into the
    # original channel id
    specs, _state = _cli_player_specs(tuple("octane"), None)

    assert specs is not None
    assert len(specs) == 1
    assert specs[0][2]["channel_id"] == "octane"


def test_cli_player_output_folder_defers_to_archive_pipeline() -> None:
    """Test CLIPlayer.get_worker_args deferring to the archive pipeline."""
    # with an output folder and no --filename, the channels feed the
    # per-channel archiving pipeline: no player worker spawns and the
    # archive channel list carries them instead
    specs, state = _cli_player_specs(
        ("octane", "nitro"), None, output_folder="/tmp/output"
    )

    assert specs == []
    assert state.archive_channels == ["octane", "nitro"]


def test_cli_player_output_folder_with_filename_records_alongside() -> None:
    """Test CLIPlayer.get_worker_args recording a file alongside the archive."""
    # --output-folder plus --filename archives the channel and also
    # records the named player file next to the archive
    specs, state = _cli_player_specs(
        ("octane",), "out.m4a", output_folder="/tmp/output"
    )

    assert specs == [
        (
            CLIPlayerWorker,
            "cli_player",
            {
                "filename": "out.m4a",
                "channel_id": "octane",
                "stream_url": "http://127.0.0.1:9999/api/channels/octane/live.m3u8",
                "sxm_status": False,
                "stream_data": ("octane", None),
                "raw_live_data": (None, None, None, None),
            },
        )
    ]
    assert state.archive_channels == ["octane"]


def test_cli_player_output_folder_filename_still_requires_single_channel() -> None:
    """Test CLIPlayer.get_worker_args rejecting a filename for archived channels."""
    # --filename alongside several channels is a usage error whether or
    # not an output folder is in play
    with pytest.raises(cyclopts.CycloptsError, match="single --channel-id"):
        _cli_player_specs(("octane", "nitro"), "out.m4a", output_folder="/tmp/output")


BORDER = "!" * 78


def test_cli_player_format_swaps_default_extensions() -> None:
    """Test CLIPlayer.get_worker_args naming default files after audio_format."""
    # --format selects the recording container, including the per-channel
    # files derived from the default filename
    specs, _state = _cli_player_specs(("octane",), None, audio_format=AudioFormat.MP3)

    assert specs is not None
    assert specs[0][2]["filename"] == "player.mp3"

    specs, _state = _cli_player_specs(("octane",), None, audio_format=AudioFormat.AAC)

    assert specs is not None
    assert specs[0][2]["filename"] == "player.aac"

    specs, _state = _cli_player_specs(
        ("octane", "nitro"), None, audio_format=AudioFormat.MP3
    )

    assert specs is not None
    assert [(spec[1], spec[2]["filename"]) for spec in specs] == [
        ("cli_player_octane", "player.octane.mp3"),
        ("cli_player_nitro", "player.nitro.mp3"),
    ]


def test_cli_player_warns_on_mp3_filename_with_m4a_format(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test CLIPlayer.get_worker_args warning on an mp3 filename with m4a format."""
    # the extension decides what ffmpeg writes, so a .mp3 filename with the
    # default m4a format silently forces a lossy re-encode; the warning
    # banner makes that consequence unmissable
    _cli_player_specs(("octane",), "out.mp3")

    captured = capsys.readouterr()
    assert captured.out == ""
    assert BORDER in captured.err
    # textwrap may split hyphenated words across lines, so the assertions
    # stick to unbreakable fragments
    assert "lossy" in captured.err
    assert "320k" in captured.err
    assert ".mp3" in captured.err
    assert "m4a" in captured.err


def test_cli_player_warns_on_m4a_filename_with_mp3_format(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test CLIPlayer.get_worker_args warning on an m4a filename with mp3 format."""
    # --format mp3 cannot reach an .m4a filename: the extension keeps the
    # source AAC audio, contradicting the requested format
    _cli_player_specs(("octane",), "out.m4a", audio_format=AudioFormat.MP3)

    captured = capsys.readouterr()
    assert BORDER in captured.err
    assert "M4A container" in captured.err
    assert "mp3" in captured.err


def test_cli_player_silent_when_filename_matches_format(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test CLIPlayer.get_worker_args staying silent when filename matches format."""
    # the extension and the format agree: nothing to warn about
    _cli_player_specs(("octane",), "out.mp3", audio_format=AudioFormat.MP3)
    _cli_player_specs(("octane",), "out.m4a")
    _cli_player_specs(("octane",), "out.aac", audio_format=AudioFormat.AAC)

    captured = capsys.readouterr()
    assert captured.err == ""


def test_cli_player_silent_for_unknown_extension(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test CLIPlayer.get_worker_args staying silent for an unknown extension."""
    # an extension ffmpeg handles by inference (or a typo) is not one of
    # the known containers, so there is no codec consequence to warn about
    _cli_player_specs(("octane",), "out.wav")

    captured = capsys.readouterr()
    assert captured.err == ""
