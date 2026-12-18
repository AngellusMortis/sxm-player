import click
import pytest

from sxm.player.models import PlayerState
from sxm.player.players import BasePlayer, CLIPlayer
from sxm.player.runner import Runner
from sxm.player.workers import CLIPlayerWorker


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


def _cli_player_specs(channel_id, filename, **kwargs):
    # builds the CLIPlayer specs for the given meta values the way the
    # command's `map_extra_args` would have stashed them
    state = PlayerState()
    runner = Runner(None, False)
    command = click.Command("sxm player")

    with click.Context(command) as ctx:
        ctx.meta["filename"] = filename
        ctx.meta["channel_id"] = channel_id

        try:
            specs = CLIPlayer.get_worker_args(runner, state, **kwargs)
        finally:
            runner.stop_queues()

    return specs, state


def test_cli_player_worker_args():
    # the runner hands `context.meta` values in when the player was selected
    # on the command line; `get_worker_args` turns them into worker kwargs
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


def test_cli_player_worker_args_default_filename():
    # a single channel without --filename records into the default file,
    # which keeps the source AAC audio in an m4a container
    specs, _state = _cli_player_specs(("octane",), None)

    assert specs is not None
    assert len(specs) == 1
    assert specs[0][1] == "cli_player"
    assert specs[0][2]["filename"] == "player.m4a"


def test_cli_player_worker_args_multiple_channels():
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


def test_cli_player_worker_args_dedupes_channels():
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


def test_cli_player_filename_requires_single_channel():
    # --filename selects the output for the one channel being recorded;
    # with several channels the per-channel files are derived instead
    with pytest.raises(click.UsageError, match="single --channel-id"):
        _cli_player_specs(("octane", "nitro"), "out.m4a")


def test_cli_player_normalizes_config_file_string():
    # click iterates a bare string feeding a multiple option, so a config
    # file's `channel_id = "octane"` arrives one character per item and is
    # rejoined into the original channel id
    specs, _state = _cli_player_specs(tuple("octane"), None)

    assert specs is not None
    assert len(specs) == 1
    assert specs[0][2]["channel_id"] == "octane"


def test_cli_player_output_folder_defers_to_archive_pipeline():
    # with an output folder and no --filename, the channels feed the
    # per-channel archiving pipeline: no player worker spawns and the
    # archive channel list carries them instead
    specs, state = _cli_player_specs(
        ("octane", "nitro"), None, output_folder="/tmp/output"
    )

    assert specs == []
    assert state.archive_channels == ["octane", "nitro"]


def test_cli_player_output_folder_with_filename_records_alongside():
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


def test_cli_player_output_folder_filename_still_requires_single_channel():
    # --filename alongside several channels is a usage error whether or
    # not an output folder is in play
    with pytest.raises(click.UsageError, match="single --channel-id"):
        _cli_player_specs(("octane", "nitro"), "out.m4a", output_folder="/tmp/output")


BORDER = "!" * 78


def test_cli_player_export_mp3_swaps_default_extensions():
    # --export-mp3 trades the bit-exact m4a default for an MP3 transcode,
    # including the per-channel files derived from the default filename
    specs, _state = _cli_player_specs(("octane",), None, export_mp3=True)

    assert specs is not None
    assert specs[0][2]["filename"] == "player.mp3"

    specs, _state = _cli_player_specs(("octane", "nitro"), None, export_mp3=True)

    assert specs is not None
    assert [(spec[1], spec[2]["filename"]) for spec in specs] == [
        ("cli_player_octane", "player.octane.mp3"),
        ("cli_player_nitro", "player.nitro.mp3"),
    ]


def test_cli_player_warns_on_mp3_filename_without_export(capsys):
    # the extension decides what ffmpeg writes, so a .mp3 filename without
    # --export-mp3 silently forces a lossy re-encode; the warning banner
    # makes that consequence unmissable
    _cli_player_specs(("octane",), "out.mp3")

    captured = capsys.readouterr()
    assert captured.out == ""
    assert BORDER in captured.err
    # textwrap may split hyphenated words across lines, so the assertions
    # stick to unbreakable fragments
    assert 'out.mp3"' in captured.err
    assert "lossy" in captured.err
    assert "320k" in captured.err


def test_cli_player_warns_on_aac_filename_with_export(capsys):
    # --export-mp3 cannot reach a .m4a/.aac filename: the extension keeps
    # the source AAC audio, contradicting the requested export
    _cli_player_specs(("octane",), "out.m4a", export_mp3=True)

    captured = capsys.readouterr()
    assert BORDER in captured.err
    assert "keeps the source AAC" in captured.err


def test_cli_player_silent_when_filename_matches_export(capsys):
    # the extension and the flag agree: nothing to warn about
    _cli_player_specs(("octane",), "out.mp3", export_mp3=True)
    _cli_player_specs(("octane",), "out.m4a")

    captured = capsys.readouterr()
    assert captured.err == ""


def test_cli_player_silent_for_unknown_extension(capsys):
    # an extension ffmpeg handles by inference (or a typo) is not one of
    # the known containers, so there is no codec consequence to warn about
    _cli_player_specs(("octane",), "out.wav")

    captured = capsys.readouterr()
    assert captured.err == ""
