import click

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


def test_cli_player_worker_args():
    # the runner hands `context.meta` values in when the player was selected
    # on the command line; `get_worker_args` turns them into worker kwargs
    state = PlayerState()
    runner = Runner(None, False)
    command = click.Command("sxm-player")

    with click.Context(command) as ctx:
        ctx.meta["filename"] = "out.mp3"
        ctx.meta["channel_id"] = "octane"

        try:
            worker_args = CLIPlayer.get_worker_args(runner, state)
        finally:
            runner.stop_queues()

    assert worker_args is not None
    worker_class, name, params = worker_args

    assert worker_class is CLIPlayerWorker
    assert name == "cli_player"
    assert params["filename"] == "out.mp3"
    assert params["stream_protocol"] == "udp"
    assert params["sxm_status"] is False
    assert params["stream_data"] == ("octane", None)
    assert params["channels"] is None
    assert params["raw_live_data"] == (None, None, None)
