import click
import pytest

from sxm_player.models import PlayerState
from sxm_player.players import BasePlayer, CLIPlayer
from sxm_player.runner import Runner
from sxm_player.workers import CLIPlayerWorker


def test_base_player_has_no_params():
    assert BasePlayer.get_params() == []


def test_base_player_has_no_worker_args():
    runner = Runner(None, False)

    try:
        assert BasePlayer.get_worker_args(runner, PlayerState()) is None
    finally:
        runner.stop_queues()


def test_cli_player_params():
    param_names = [param.name for param in CLIPlayer.get_params()]

    assert param_names == ["channel_id", "filename"]


def _cli_player_specs(channel_id, filename):
    # builds the CLIPlayer specs for the given meta values the way the
    # command's `map_extra_args` would have stashed them
    state = PlayerState()
    runner = Runner(None, False)
    command = click.Command("sxm-player")

    with click.Context(command) as ctx:
        ctx.meta["filename"] = filename
        ctx.meta["channel_id"] = channel_id

        try:
            specs = CLIPlayer.get_worker_args(runner, state)
        finally:
            runner.stop_queues()

    return specs


def test_cli_player_worker_args():
    # the runner hands `context.meta` values in when the player was selected
    # on the command line; `get_worker_args` turns them into worker kwargs
    specs = _cli_player_specs(("octane",), "out.mp3")

    assert specs == [
        (
            CLIPlayerWorker,
            "cli_player",
            {
                "filename": "out.mp3",
                "channel_id": "octane",
                "stream_url": "http://127.0.0.1:9999/octane.m3u8",
                "sxm_status": False,
                "stream_data": ("octane", None),
                "raw_live_data": (None, None, None, None),
            },
        )
    ]


def test_cli_player_worker_args_default_filename():
    # a single channel without --filename records into the default file
    specs = _cli_player_specs(("octane",), None)

    assert specs is not None
    assert len(specs) == 1
    assert specs[0][1] == "cli_player"
    assert specs[0][2]["filename"] == "player.mp3"


def test_cli_player_worker_args_multiple_channels():
    # each channel gets its own worker, proxy playlist, and per-channel
    # output file derived from the default filename
    specs = _cli_player_specs(("octane", "nitro"), None)

    assert specs is not None
    assert [(spec[1], spec[2]["filename"]) for spec in specs] == [
        ("cli_player_octane", "player.octane.mp3"),
        ("cli_player_nitro", "player.nitro.mp3"),
    ]
    assert specs[0][2]["stream_url"] == "http://127.0.0.1:9999/octane.m3u8"
    assert specs[1][2]["stream_url"] == "http://127.0.0.1:9999/nitro.m3u8"
    assert specs[0][2]["channel_id"] == "octane"
    assert specs[1][2]["channel_id"] == "nitro"


def test_cli_player_worker_args_dedupes_channels():
    # a duplicated channel would collide with the worker-name registry,
    # so repeats collapse into a single single-channel spec
    specs = _cli_player_specs(("octane", "octane"), None)

    assert specs == [
        (
            CLIPlayerWorker,
            "cli_player",
            {
                "filename": "player.mp3",
                "channel_id": "octane",
                "stream_url": "http://127.0.0.1:9999/octane.m3u8",
                "sxm_status": False,
                "stream_data": ("octane", None),
                "raw_live_data": (None, None, None, None),
            },
        )
    ]


def test_cli_player_filename_requires_single_channel():
    # --filename selects the output for the one channel being recorded;
    # with several channels the per-channel files are derived instead
    with pytest.raises(click.UsageError, match="single --channel-id"):
        _cli_player_specs(("octane", "nitro"), "out.mp3")


def test_cli_player_normalizes_config_file_string():
    # click iterates a bare string feeding a multiple option, so a config
    # file's `channel_id = "octane"` arrives one character per item and is
    # rejoined into the original channel id
    specs = _cli_player_specs(tuple("octane"), None)

    assert specs is not None
    assert len(specs) == 1
    assert specs[0][2]["channel_id"] == "octane"
