import json
import logging
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from sxm import __main__ as sxm_main
from sxm.cli import app as cli_app
from sxm.models import QualitySize, XMChannel

runner = CliRunner()


@pytest.fixture(autouse=True)
def clean_sxm_env(monkeypatch):
    # the CLI options read SXM_* env vars; never let the developer's shell
    # leak credentials or config into the tests
    for var in [
        "SXM_USERNAME",
        "SXM_PASSWORD",
        "SXM_PORT",
        "SXM_HOST",
        "SXM_DEBUG",
        "SXM_QUIET",
        "SXM_QUALITY",
        "SXM_PRECACHE",
        "SXM_OUTPUT",
        "SXM_PLAYER_CLASS",
        "SXM_OUTPUT_FOLDER",
        "SXM_CLI_CHANNEL_ID",
        "SXM_CLI_FILENAME",
    ]:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def plain_cli_output(monkeypatch):
    # typer force-styles help output when GITHUB_ACTIONS et al. are set and
    # Rich wraps it to the captured 80-column terminal; pin plain unwrapped
    # text so output assertions hold on dev machines and CI alike
    for var in ["GITHUB_ACTIONS", "FORCE_COLOR", "PY_COLORS"]:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("COLUMNS", "200")


@pytest.fixture
def app():
    return cli_app


def _mock_cli_client(monkeypatch):
    # the CLI only prints from the client; any printable channel works, with
    # real scalars so the json output path can serialize the mock
    channel = MagicMock(id="octane", channel_number=37, guid="guid-octane")
    # name is special in the mock constructor (it names the mock itself), so
    # it has to be assigned as an attribute for the output paths to see it
    channel.name = "Octane"
    client = MagicMock(return_value=MagicMock(channels={channel.guid: channel}))
    monkeypatch.setattr("sxm.cli.SXMClient", client)


@pytest.fixture
def xm_channels(channels_response):
    return [XMChannel.from_dict(channel) for channel in channels_response]


def test_help(app):
    result = runner.invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "player" in result.output
    assert "server" in result.output
    assert "list-channels" in result.output
    assert "now-playing" in result.output


def test_verbose_flag(app, monkeypatch):
    # --verbose is the debug switch: it moves the CLI's logging from the
    # default INFO up to DEBUG
    basic_config = MagicMock()
    monkeypatch.setattr("sxm.cli.logging.basicConfig", basic_config)
    _mock_cli_client(monkeypatch)

    result = runner.invoke(app, ["list-channels", "--verbose", "-U", "u", "-P", "p"])

    assert result.exit_code == 0
    assert basic_config.call_args.kwargs["level"] == logging.DEBUG


def test_quiet_flag(app, monkeypatch):
    # --quiet drops the CLI's logging to ERROR only
    basic_config = MagicMock()
    monkeypatch.setattr("sxm.cli.logging.basicConfig", basic_config)
    _mock_cli_client(monkeypatch)

    result = runner.invoke(app, ["list-channels", "--quiet", "-U", "u", "-P", "p"])

    assert result.exit_code == 0
    assert basic_config.call_args.kwargs["level"] == logging.ERROR


def test_quiet_env_var(app, monkeypatch):
    basic_config = MagicMock()
    monkeypatch.setattr("sxm.cli.logging.basicConfig", basic_config)
    _mock_cli_client(monkeypatch)
    monkeypatch.setenv("SXM_QUIET", "true")

    result = runner.invoke(app, ["list-channels", "-U", "u", "-P", "p"])

    assert result.exit_code == 0
    assert basic_config.call_args.kwargs["level"] == logging.ERROR


def test_default_logging_level(app, monkeypatch):
    basic_config = MagicMock()
    monkeypatch.setattr("sxm.cli.logging.basicConfig", basic_config)
    _mock_cli_client(monkeypatch)

    result = runner.invoke(app, ["list-channels", "-U", "u", "-P", "p"])

    assert result.exit_code == 0
    assert basic_config.call_args.kwargs["level"] == logging.INFO


def test_default_logging_quiets_httpx(app, monkeypatch):
    # httpx logs one line per request at INFO, so the default level pins it
    # to WARNING; --verbose leaves it inheriting the root DEBUG level
    basic_config = MagicMock()
    monkeypatch.setattr("sxm.cli.logging.basicConfig", basic_config)
    _mock_cli_client(monkeypatch)
    httpx_logger = logging.getLogger("httpx")
    original_level = httpx_logger.level

    try:
        result = runner.invoke(app, ["list-channels", "-U", "u", "-P", "p"])

        assert result.exit_code == 0
        assert httpx_logger.level == logging.WARNING
    finally:
        httpx_logger.setLevel(original_level)


def test_main_entry_point(monkeypatch):
    # importing the module must register the console entry point without
    # executing the server; the `sxm` command dispatches through this wiring
    monkeypatch.setattr("sys.argv", ["sxm", "--help"])

    with pytest.raises(SystemExit) as excinfo:
        sxm_main.main()

    assert excinfo.value.code == 0


def test_list_channels(app, xm_channels, monkeypatch):
    client = MagicMock()
    client.channels = {
        channel.guid: channel
        for channel in sorted(xm_channels, key=lambda x: x.channel_number)
    }
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app,
        ["list-channels", "--username", "u", "--password", "p", "--output", "rich"],
    )

    assert result.exit_code == 0
    client_cls.assert_called_once_with("u", "p", quality=QualitySize.LARGE_256k)
    assert "ID" in result.output
    assert "octane" in result.output
    assert "37" in result.output


def test_list_channels_json(app, xm_channels, monkeypatch):
    client = MagicMock()
    client.channels = {
        channel.guid: channel
        for channel in sorted(xm_channels, key=lambda x: x.channel_number)
    }
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app, ["list-channels", "--username", "u", "--password", "p", "--output", "json"]
    )

    assert result.exit_code == 0
    lineup = json.loads(result.output)
    assert {"id", "number", "name"} == set(lineup[0].keys())
    assert any(channel["id"] == "octane" for channel in lineup)


def test_list_channels_defaults_to_json_when_piped(app, xm_channels, monkeypatch):
    # CliRunner is not a terminal, so the auto default falls back to json
    client = MagicMock()
    client.channels = {
        channel.guid: channel
        for channel in sorted(xm_channels, key=lambda x: x.channel_number)
    }
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(app, ["list-channels", "--username", "u", "--password", "p"])

    assert result.exit_code == 0
    lineup = json.loads(result.output)
    assert {"id", "number", "name"} == set(lineup[0].keys())


def test_player_help_registers_default_cli_player(app):
    # the player command registers CLIPlayer by default, so its options
    # appear without passing a player class
    result = runner.invoke(app, ["player", "--help"])

    assert result.exit_code == 0
    assert "--channel-id" in result.output


def test_server_invokes_supervisor(app, monkeypatch):
    # `sxm server` delegates to the player app's supervision entrypoint
    # with no player or archiver configured
    supervise = MagicMock(return_value=0)
    monkeypatch.setattr("sxm.player.cli._supervise", supervise)

    result = runner.invoke(
        app,
        [
            "server",
            "--username",
            "u",
            "--password",
            "p",
            "--port",
            "1234",
            "--host",
            "10.0.0.1",
        ],
    )

    assert result.exit_code == 0
    kwargs = supervise.call_args.kwargs
    assert kwargs["port"] == 1234
    assert kwargs["host"] == "10.0.0.1"
    assert kwargs["username"] == "u"
    assert kwargs["password"] == "p"
    assert kwargs["quality"] == QualitySize.LARGE_256k
    assert kwargs["precache"] is True
    # no player, no archiver: the supervision defaults stay unset
    assert "klass" not in kwargs
    assert "output_folder" not in kwargs


def test_server_options(app, monkeypatch):
    supervise = MagicMock(return_value=0)
    monkeypatch.setattr("sxm.player.cli._supervise", supervise)

    result = runner.invoke(
        app,
        [
            "server",
            "-U",
            "user",
            "-P",
            "pass",
            "-p",
            "9998",
            "-h",
            "0.0.0.0",
            "--quality",
            "SMALL",
            "--no-precache",
        ],
    )

    assert result.exit_code == 0
    kwargs = supervise.call_args.kwargs
    assert kwargs["port"] == 9998
    assert kwargs["host"] == "0.0.0.0"
    assert kwargs["quality"] == QualitySize.SMALL_64k
    assert kwargs["precache"] is False


def test_now_playing(app, live_update_response, monkeypatch):
    channel = MagicMock(id="octane", is_xtra=False)
    client = MagicMock()
    client.get_channel.return_value = channel
    client.get_now_playing.return_value = live_update_response
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app,
        ["now-playing", "octane", "-U", "u", "-P", "p", "--output", "rich"],
    )

    assert result.exit_code == 0
    client.get_channel.assert_called_once_with("octane")
    assert "Currently playing on octane" in result.output
    assert "Title: Beautiful" in result.output
    assert "Artist: Chad Gray" in result.output
    assert "Album: Beautiful" in result.output


def test_now_playing_json(app, live_update_response, monkeypatch):
    channel = MagicMock(id="octane", is_xtra=False)
    client = MagicMock()
    client.get_channel.return_value = channel
    client.get_now_playing.return_value = live_update_response
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app, ["now-playing", "octane", "-U", "u", "-P", "p", "--output", "json"]
    )

    assert result.exit_code == 0
    playing = json.loads(result.output)
    assert playing == {
        "channel": "octane",
        "title": "Beautiful",
        "artist": "Chad Gray",
        "album": "Beautiful",
    }


def test_now_playing_unknown_channel(app, monkeypatch):
    client = MagicMock()
    client.get_channel.return_value = None
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app, ["now-playing", "bogus", "-U", "u", "-P", "p", "--output", "rich"]
    )

    assert result.exit_code == 1
    assert "No channel found for 'bogus'" in result.output


def test_now_playing_errors_as_json(app, monkeypatch):
    client = MagicMock()
    client.get_channel.return_value = None
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app, ["now-playing", "bogus", "-U", "u", "-P", "p", "--output", "json"]
    )

    assert result.exit_code == 1
    assert json.loads(result.output) == {"error": "No channel found for 'bogus'"}


def test_now_playing_no_data(app, monkeypatch):
    channel = MagicMock(id="octane", is_xtra=False)
    client = MagicMock()
    client.get_channel.return_value = channel
    client.get_now_playing.return_value = None
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(app, ["now-playing", "octane", "-U", "u", "-P", "p"])

    assert result.exit_code == 1
    assert "Could not get live channel data for 'octane'" in result.output


def test_now_playing_xtra_channel(app, monkeypatch):
    # XTRA channels stream curated clips on demand and never have live data
    channel = MagicMock(id="octane-just-music", is_xtra=True)
    client = MagicMock()
    client.get_channel.return_value = channel
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app,
        [
            "now-playing",
            "octane-just-music",
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "rich",
        ],
    )

    assert result.exit_code == 1
    assert (
        "'octane-just-music' is an XTRA channel (curated clips streamed "
        "on demand), so it has no live now-playing data" in result.output
    )
    client.get_now_playing.assert_not_called()


def test_now_playing_xtra_channel_as_json(app, monkeypatch):
    channel = MagicMock(id="octane-just-music", is_xtra=True)
    client = MagicMock()
    client.get_channel.return_value = channel
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app,
        [
            "now-playing",
            "octane-just-music",
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 1
    assert json.loads(result.output) == {
        "error": (
            "'octane-just-music' is an XTRA channel (curated clips streamed "
            "on demand), so it has no live now-playing data"
        )
    }
    client.get_now_playing.assert_not_called()


def test_quality_env_var(app, monkeypatch):
    channel = MagicMock(id="octane", channel_number=37, guid="guid-octane")
    channel.name = "Octane"
    client = MagicMock(channels={channel.guid: channel})
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)
    monkeypatch.setenv("SXM_QUALITY", "SMALL")

    result = runner.invoke(app, ["list-channels", "-U", "u", "-P", "p"])

    assert result.exit_code == 0
    client_cls.assert_called_once_with("u", "p", quality=QualitySize.SMALL_64k)
