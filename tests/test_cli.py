"""Tests for the sxm CLI."""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import pathlib
import threading
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import click
import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from typer.main import get_command
from typer.testing import CliRunner
from typing_extensions import override  # noqa: UP035  # typing.override is 3.12+, floor is 3.11

from sxm import __main__ as sxm_main
from sxm.api import StreamSegment
from sxm.api import shows as shows_api
from sxm.api.payloads import episode_payload, show_detail_payload, show_payload
from sxm.cli import (
    _DownloadProgress,
    _episode_audio_seconds,
    _format_rate,
    _iter_download_audio,
    _parse_ffmpeg_progress_line,
    _write_audio_file,
)
from sxm.cli import app as cli_app
from sxm.models import QualitySize, XMChannel

if TYPE_CHECKING:
    from typer import Typer

runner = CliRunner()

DOCS_DATA_DIR = pathlib.Path(__file__).parent.parent / "docs" / "_data"


@pytest.fixture(name="clean_sxm_env", autouse=True)
def clean_sxm_env_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    # the CLI options read SXM_* env vars; never let the developer's shell
    # leak credentials or config into the tests
    """Remove SXM credentials from the environment."""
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


@pytest.fixture(name="plain_cli_output", autouse=True)
def plain_cli_output_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    # typer force-styles help output when GITHUB_ACTIONS et al. are set and
    # Rich wraps it to the captured 80-column terminal; pin plain unwrapped
    # text so output assertions hold on dev machines and CI alike
    """Force plain, uncolored CLI output."""
    for var in ["GITHUB_ACTIONS", "FORCE_COLOR", "PY_COLORS"]:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("COLUMNS", "200")


@pytest.fixture(name="isolated_channel_cache", autouse=True)
def isolated_channel_cache_fixture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    # the CLI builds its client with channel_cache=True, so its commands
    # read and write the on-disk lineup cache; point the cache at the
    # test's tmp dir so tests start cold and never touch the developer's
    """Isolate the channel cache in a temporary directory."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))


@pytest.fixture(name="app")
def app_fixture() -> Typer:
    """Provide the CLI app for the tests."""
    return cli_app


def _mock_cli_client(monkeypatch: pytest.MonkeyPatch) -> None:
    # the CLI only prints from the client; any printable channel works, with
    # real scalars so the json output path can serialize the mock
    client = MagicMock()
    client.get_channels.return_value = []
    monkeypatch.setattr("sxm.cli.SXMClient", MagicMock(return_value=client))


@pytest.fixture(name="xm_channels")
def xm_channels_fixture(channels_response: list[dict[str, Any]]) -> list[XMChannel]:
    """Build XM channels from the sample response."""
    return [XMChannel.from_dict(channel) for channel in channels_response]


@pytest.fixture(name="octane_channel")
def octane_channel_fixture(xm_channels: list[XMChannel]) -> XMChannel:
    """Provide the Octane channel from the sample lineup."""
    return next(channel for channel in xm_channels if channel.id == "octane")


def test_help(app: Typer) -> None:
    """Test help listing the top-level commands."""
    result = runner.invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "player" in result.output
    assert "server" in result.output
    assert "channels" in result.output
    # the pre-refactor command names are gone
    assert "list-channels" not in result.output
    assert "now-playing" not in result.output


def test_channels_help_lists_now_playing(app: Typer) -> None:
    """Test channels help listing now-playing and the channel id argument."""
    result = runner.invoke(app, ["channels", "--help"])

    assert result.exit_code == 0
    assert "now-playing" in result.output
    assert "[CHANNEL_ID]" in result.output


def test_verbose_flag(app: Typer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test --verbose setting the logging level to DEBUG."""
    # --verbose is the debug switch: it moves the CLI's logging from the
    # default INFO up to DEBUG
    basic_config = MagicMock()
    monkeypatch.setattr("sxm.cli.logging.basicConfig", basic_config)
    _mock_cli_client(monkeypatch)

    result = runner.invoke(app, ["channels", "--verbose", "-U", "u", "-P", "p"])

    assert result.exit_code == 0
    assert basic_config.call_args.kwargs["level"] == logging.DEBUG


def test_quiet_flag(app: Typer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test --quiet setting the logging level to ERROR."""
    # --quiet drops the CLI's logging to ERROR only
    basic_config = MagicMock()
    monkeypatch.setattr("sxm.cli.logging.basicConfig", basic_config)
    _mock_cli_client(monkeypatch)

    result = runner.invoke(app, ["channels", "--quiet", "-U", "u", "-P", "p"])

    assert result.exit_code == 0
    assert basic_config.call_args.kwargs["level"] == logging.ERROR


def test_quiet_env_var(app: Typer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test SXM_QUIET setting the logging level to ERROR."""
    basic_config = MagicMock()
    monkeypatch.setattr("sxm.cli.logging.basicConfig", basic_config)
    _mock_cli_client(monkeypatch)
    monkeypatch.setenv("SXM_QUIET", "true")

    result = runner.invoke(app, ["channels", "-U", "u", "-P", "p"])

    assert result.exit_code == 0
    assert basic_config.call_args.kwargs["level"] == logging.ERROR


def test_default_logging_level(app: Typer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test the logging level defaulting to INFO."""
    basic_config = MagicMock()
    monkeypatch.setattr("sxm.cli.logging.basicConfig", basic_config)
    _mock_cli_client(monkeypatch)

    result = runner.invoke(app, ["channels", "-U", "u", "-P", "p"])

    assert result.exit_code == 0
    assert basic_config.call_args.kwargs["level"] == logging.INFO


def test_default_logging_quiets_httpx(
    app: Typer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test the default logging level pinning httpx to WARNING."""
    # httpx logs one line per request at INFO, so the default level pins it
    # to WARNING; --verbose leaves it inheriting the root DEBUG level
    basic_config = MagicMock()
    monkeypatch.setattr("sxm.cli.logging.basicConfig", basic_config)
    _mock_cli_client(monkeypatch)
    httpx_logger = logging.getLogger("httpx")
    original_level = httpx_logger.level

    try:
        result = runner.invoke(app, ["channels", "-U", "u", "-P", "p"])

        assert result.exit_code == 0
        assert httpx_logger.level == logging.WARNING
    finally:
        httpx_logger.setLevel(original_level)


def test_main_entry_point(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test main running the CLI with --help from sys.argv."""
    # importing the module must register the console entry point without
    # executing the server; the `sxm` command dispatches through this wiring
    monkeypatch.setattr("sys.argv", ["sxm", "--help"])

    with pytest.raises(SystemExit) as excinfo:
        sxm_main.main()

    assert excinfo.value.code == 0


@patch.dict(os.environ)
def test_main_working_directory_dotenv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Test main loading the .env file in the working directory."""
    (tmp_path / ".env").write_text("SXM_DOTENV_PROBE=working-directory\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["sxm", "--help"])

    with pytest.raises(SystemExit) as excinfo:
        sxm_main.main()

    assert excinfo.value.code == 0
    assert os.environ["SXM_DOTENV_PROBE"] == "working-directory"


@pytest.mark.parametrize("command_name", ["server", "player"])
def test_docs_cli_defaults(app: Typer, command_name: str) -> None:
    """Test docs/_data/cli.json holding the real defaults of the proxy options."""
    documented = json.loads((DOCS_DATA_DIR / "cli.json").read_text())
    group = get_command(app)
    assert isinstance(group, click.Group)
    command = group.commands[command_name]
    # the quality default is a `str` enum, which equals its documented value
    defaults = {
        param.name: param.default
        for param in command.params
        if param.name in documented
    }

    assert defaults == documented


def test_channels_lineup(
    app: Typer, channels_response: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels lineup as a rich table."""
    # the lineup is the raw catalog pass-through the HTTP API serves too
    client = MagicMock()
    client.get_channels.return_value = channels_response
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app,
        ["channels", "--username", "u", "--password", "p", "--output", "rich"],
    )

    assert result.exit_code == 0
    client_cls.assert_called_once_with(
        "u", "p", quality=QualitySize.LARGE_256k, channel_cache=True
    )
    client.get_channels.assert_called_once_with(
        xtra_channels=True, channel_type=None, sort=None
    )
    assert "ID" in result.output
    assert "octane" in result.output
    assert "37" in result.output


def test_channels_lineup_json(
    app: Typer, channels_response: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels lineup as json."""
    client = MagicMock()
    client.get_channels.return_value = channels_response
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app, ["channels", "--username", "u", "--password", "p", "--output", "json"]
    )

    assert result.exit_code == 0
    client.get_channels.assert_called_once_with(
        xtra_channels=True, channel_type=None, sort=None
    )


def test_channels_lineup_filters(
    app: Typer, channels_response: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels lineup with --channel-type and --sort."""
    client = MagicMock()
    client.get_channels.return_value = channels_response
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app,
        [
            "channels",
            "--channel-type",
            "music--rock",
            "--sort",
            "ALPHABETICAL_ASC",
            "--username",
            "u",
            "--password",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 0
    client.get_channels.assert_called_once_with(
        xtra_channels=True,
        channel_type="music--rock",
        sort="ALPHABETICAL_ASC",
    )
    # byte-identical with what the proxy serves at /api/channels/
    assert json.loads(result.output) == channels_response


def test_channels_lineup_defaults_to_json_when_piped(
    app: Typer, channels_response: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels lineup defaulting to json when piped."""
    # CliRunner is not a terminal, so the auto default falls back to json
    client = MagicMock()
    client.get_channels.return_value = channels_response
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(app, ["channels", "--username", "u", "--password", "p"])

    assert result.exit_code == 0
    assert json.loads(result.output) == channels_response


def test_channels_lineup_csv(
    app: Typer, channels_response: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels lineup as csv."""
    client = MagicMock()
    client.get_channels.return_value = channels_response
    monkeypatch.setattr("sxm.cli.SXMClient", MagicMock(return_value=client))

    result = runner.invoke(
        app, ["channels", "--username", "u", "--password", "p", "--output", "csv"]
    )

    assert result.exit_code == 0
    client.get_channels.assert_called_once_with(
        xtra_channels=True, channel_type=None, sort=None
    )
    assert result.output.splitlines()[0] == "channel_number,name,channel_id,type"
    rows = list(csv.DictReader(io.StringIO(result.output)))
    # one row per channel, in lineup order
    assert [row["channel_id"] for row in rows] == [
        "siriusxm-hits-1",
        "octane",
        "siriusxm-turbo",
        "howard-100",
        "whsq-new-york",
        "octane-top-hits",
        "nitro",
    ]
    assert rows[1] == {
        "channel_number": "37",
        "name": "Octane",
        "channel_id": "octane",
        "type": "satellite",
    }
    types = {row["channel_id"]: row["type"] for row in rows}
    assert types["whsq-new-york"] == "streaming"
    assert types["nitro"] == "xtra"


def test_channels_single_csv(app: Typer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test channels single channel as csv."""
    client_cls = MagicMock()
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app, ["channels", "-U", "u", "-P", "p", "--output", "csv", "octane"]
    )

    assert result.exit_code == 1
    assert "csv output is only available for the channel lineup" in result.output
    # turned down before a client is built
    client_cls.assert_not_called()


@pytest.mark.parametrize(
    "args",
    [
        ["channels", "now-playing", "octane"],
        ["shows", "show-id"],
        ["shows", "search", "howard"],
        ["episodes", "episode-id"],
        ["episodes", "search", "howard"],
        ["episodes", "download", "episode-id"],
    ],
)
def test_csv_output_outside_lineup(
    app: Typer, monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    """Test csv output on commands other than the channels lineup."""
    client_cls = MagicMock()
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(app, [*args, "-U", "u", "-P", "p", "--output", "csv"])

    # click turns the choice down as a usage error before the command runs
    assert result.exit_code == 2
    client_cls.assert_not_called()


def test_channels_single(
    app: Typer, octane_channel: XMChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels single channel as a rich table."""
    client = MagicMock()
    client.get_channel.return_value = octane_channel
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app,
        ["channels", "-U", "u", "-P", "p", "--output", "rich", "octane"],
    )

    assert result.exit_code == 0
    client.get_channel.assert_called_once_with("octane")
    assert "Field" in result.output
    assert "octane" in result.output
    assert "Octane" in result.output


def test_channels_single_json(
    app: Typer, octane_channel: XMChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels single channel as json."""
    client = MagicMock()
    client.get_channel.return_value = octane_channel
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app, ["channels", "-U", "u", "-P", "p", "--output", "json", "octane"]
    )

    assert result.exit_code == 0
    # the same XMChannel payload the proxy serves at /api/channels/octane/
    assert json.loads(result.output) == octane_channel.model_dump()


def test_channels_single_unknown(app: Typer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test channels single channel with an unknown channel."""
    client = MagicMock()
    client.get_channel.return_value = None
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app,
        ["channels", "-U", "u", "-P", "p", "--output", "rich", "bogus"],
    )

    assert result.exit_code == 1
    assert "No channel found for 'bogus'" in result.output


def test_channels_single_unknown_errors_as_json(
    app: Typer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels single channel reporting an unknown channel as json."""
    client = MagicMock()
    client.get_channel.return_value = None
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app, ["channels", "-U", "u", "-P", "p", "--output", "json", "bogus"]
    )

    assert result.exit_code == 1
    assert json.loads(result.output) == {"error": "No channel found for 'bogus'"}


def test_channels_single_options_after_positional(
    app: Typer, octane_channel: XMChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels single channel with options after the channel id."""
    # click stops parsing a group's own options at the first positional,
    # so the group hoists them back to the front; options after the
    # channel id parse the same as before it
    client = MagicMock()
    client.get_channel.return_value = octane_channel
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app, ["channels", "octane", "-U", "u", "-P", "p", "--output", "json"]
    )

    assert result.exit_code == 0
    client.get_channel.assert_called_once_with("octane")
    assert json.loads(result.output) == octane_channel.model_dump()


def test_channels_single_equals_spelling_after_positional(
    app: Typer, octane_channel: XMChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels single channel with --output=json after the channel id."""
    client = MagicMock()
    client.get_channel.return_value = octane_channel
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app, ["channels", "octane", "--output=json", "-U", "u", "-P", "p"]
    )

    assert result.exit_code == 0
    assert json.loads(result.output) == octane_channel.model_dump()


def test_channels_single_envvars_only(
    app: Typer, octane_channel: XMChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels single channel with credentials from the environment."""
    # credentials from the environment let the bare invocation resolve
    # without prompting
    monkeypatch.setenv("SXM_USERNAME", "u")
    monkeypatch.setenv("SXM_PASSWORD", "p")
    client = MagicMock()
    client.get_channel.return_value = octane_channel
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(app, ["channels", "--output", "json", "octane"])

    assert result.exit_code == 0
    assert json.loads(result.output) == octane_channel.model_dump()


def test_player_help_registers_default_cli_player(app: Typer) -> None:
    """Test player help listing the options of the default CLIPlayer."""
    # the player command registers CLIPlayer by default, so its options
    # appear without passing a player class
    result = runner.invoke(app, ["player", "--help"])

    assert result.exit_code == 0
    assert "--channel-id" in result.output


def test_server_invokes_supervisor(app: Typer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test server calling _supervise without a player or archiver."""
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


def test_server_options(app: Typer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test server passing its options on to _supervise."""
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


def test_now_playing(
    app: Typer, live_update_response: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels now-playing as rich text."""
    channel = MagicMock(id="octane", is_xtra=False)
    client = MagicMock()
    client.get_channel.return_value = channel
    client.get_now_playing.return_value = live_update_response
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app,
        [
            "channels",
            "now-playing",
            "octane",
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "rich",
        ],
    )

    assert result.exit_code == 0
    client.get_channel.assert_called_once_with("octane")
    assert "Currently playing on octane" in result.output
    assert "Title: Beautiful" in result.output
    assert "Artist: Chad Gray" in result.output
    assert "Album: Beautiful" in result.output


def test_now_playing_json(
    app: Typer, live_update_response: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels now-playing as json."""
    channel = MagicMock(id="octane", is_xtra=False)
    client = MagicMock()
    client.get_channel.return_value = channel
    client.get_now_playing.return_value = live_update_response
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app,
        [
            "channels",
            "now-playing",
            "octane",
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 0
    # the same payload the proxy serves at /api/channels/octane/now-playing/
    assert json.loads(result.output) == {
        "channel_id": "octane",
        "title": "Beautiful",
        "artist": "Chad Gray",
        "album": "Beautiful",
        "show_title": "Octane with Jose Mangin",
        "images": [
            {
                "name": "tile_aspect_1x1",
                "url": "https://imgsrv-sxm-prod-device.streaming.siriusxm.com/eyJrZXkiOiJsaXZlLzg5Lzg5M2M1YTEyYjBkYzRlN2E3YjNkODZmNjBmMmZiOTU0XzE3OTc0NjcwOTQuanBlZyIsImVkaXRzIjpbeyJyZXNpemUiOnsid2lkdGgiOjQ1MCwiaGVpZ2h0Ijo0NTB9fSx7ImZvcm1hdCI6eyJ0eXBlIjoianBlZyJ9fV19",
                "width": 450,
                "height": 450,
            }
        ],
        "played_at_ms": 1797468238000,
    }


def test_now_playing_after_group_options(
    app: Typer, live_update_response: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels now-playing after the group's own options."""
    # `channels -U … now-playing …` still dispatches to the subcommand even
    # though the group's own options sit in front of it; click swallows the
    # leading credentials, so the subcommand carries its own
    channel = MagicMock(id="octane", is_xtra=False)
    client = MagicMock()
    client.get_channel.return_value = channel
    client.get_now_playing.return_value = live_update_response
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app,
        [
            "channels",
            "-U",
            "u",
            "-P",
            "p",
            "now-playing",
            "octane",
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "rich",
        ],
    )

    assert result.exit_code == 0
    client.get_channel.assert_called_once_with("octane")
    assert "Currently playing on octane" in result.output


def test_now_playing_unknown_channel(
    app: Typer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels now-playing with an unknown channel."""
    client = MagicMock()
    client.get_channel.return_value = None
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app,
        [
            "channels",
            "now-playing",
            "bogus",
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "rich",
        ],
    )

    assert result.exit_code == 1
    assert "No channel found for 'bogus'" in result.output


def test_now_playing_errors_as_json(
    app: Typer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels now-playing reporting an unknown channel as json."""
    client = MagicMock()
    client.get_channel.return_value = None
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app,
        [
            "channels",
            "now-playing",
            "bogus",
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 1
    assert json.loads(result.output) == {"error": "No channel found for 'bogus'"}


def test_now_playing_no_data(app: Typer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test channels now-playing without live channel data."""
    channel = MagicMock(id="octane", is_xtra=False)
    client = MagicMock()
    client.get_channel.return_value = channel
    client.get_now_playing.return_value = None
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app, ["channels", "now-playing", "octane", "-U", "u", "-P", "p"]
    )

    assert result.exit_code == 1
    assert "Could not get live channel data for 'octane'" in result.output


def test_now_playing_xtra_channel(app: Typer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test channels now-playing with an XTRA channel."""
    # XTRA channels stream curated clips on demand and never have live data
    channel = MagicMock(id="octane-just-music", is_xtra=True)
    client = MagicMock()
    client.get_channel.return_value = channel
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app,
        [
            "channels",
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


def test_now_playing_xtra_channel_as_json(
    app: Typer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels now-playing reporting an XTRA channel as json."""
    channel = MagicMock(id="octane-just-music", is_xtra=True)
    client = MagicMock()
    client.get_channel.return_value = channel
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)

    result = runner.invoke(
        app,
        [
            "channels",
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


def test_quality_env_var(app: Typer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test SXM_QUALITY setting the client's quality."""
    # SXM_QUALITY flows through the group's client construction
    client = MagicMock()
    client.get_channels.return_value = []
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)
    monkeypatch.setenv("SXM_QUALITY", "SMALL")

    result = runner.invoke(app, ["channels", "-U", "u", "-P", "p"])

    assert result.exit_code == 0
    client_cls.assert_called_once_with(
        "u", "p", quality=QualitySize.SMALL_64k, channel_cache=True
    )


SAMPLE_DIR = pathlib.Path(__file__).parent / "sample_data"


def sample_json(name: str) -> dict[str, Any]:
    """Load a sample JSON fixture by name."""
    return json.loads((SAMPLE_DIR / name).read_text())


def _install_client(monkeypatch: pytest.MonkeyPatch, client: MagicMock) -> None:
    monkeypatch.setattr("sxm.cli.SXMClient", MagicMock(return_value=client))


def test_shows_search_json(app: Typer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test shows search as json."""
    client = MagicMock()
    items = shows_api.search_entities(sample_json("shows_search.json"), "show")
    client.search_shows.return_value = items
    _install_client(monkeypatch, client)

    result = runner.invoke(
        app,
        [
            "shows",
            "search",
            "howard",
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 0
    assert json.loads(result.output) == [show_payload(item) for item in items]
    client.search_shows.assert_called_once_with("howard")


def test_shows_search_rich(app: Typer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test shows search as a rich table."""
    client = MagicMock()
    items = shows_api.search_entities(sample_json("shows_search.json"), "show")
    client.search_shows.return_value = items
    _install_client(monkeypatch, client)

    result = runner.invoke(
        app,
        ["shows", "search", "howard", "-U", "u", "-P", "p", "--output", "rich"],
    )

    assert result.exit_code == 0
    assert show_payload(items[0])["title"] in result.output


def test_shows_search_failure(app: Typer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test shows search when SXM cannot be searched."""
    client = MagicMock()
    client.search_shows.return_value = None
    _install_client(monkeypatch, client)

    result = runner.invoke(
        app,
        [
            "shows",
            "search",
            "howard",
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 1
    assert json.loads(result.output) == {"error": "Could not search SXM for shows"}


def test_shows_search_filters_by_channel(
    app: Typer, monkeypatch: pytest.MonkeyPatch, octane_channel: XMChannel
) -> None:
    """Test shows search with a channel filter."""
    client = MagicMock()
    items = shows_api.search_entities(sample_json("shows_search.json"), "show")
    client.search_shows.return_value = items
    client.get_channel.return_value = octane_channel
    _install_client(monkeypatch, client)

    result = runner.invoke(
        app,
        [
            "shows",
            "search",
            "howard",
            "--channel-id",
            "37",
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 0
    assert json.loads(result.output) == [show_payload(item) for item in items]
    client.get_channel.assert_called_once_with("37")


def test_shows_search_channel_filter_excludes_other_channels(
    app: Typer, monkeypatch: pytest.MonkeyPatch, xm_channels: list[XMChannel]
) -> None:
    """Test shows search leaving out shows of other channels."""
    client = MagicMock()
    items = shows_api.search_entities(sample_json("shows_search.json"), "show")
    client.search_shows.return_value = items
    client.get_channel.return_value = next(
        channel for channel in xm_channels if channel.channel_number == 41
    )
    _install_client(monkeypatch, client)

    result = runner.invoke(
        app,
        [
            "shows",
            "search",
            "howard",
            "--channel-id",
            "turbo",
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 0
    assert json.loads(result.output) == []


def test_shows_search_unknown_channel_filter(
    app: Typer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test shows search with an unknown channel filter."""
    client = MagicMock()
    client.get_channel.return_value = None
    _install_client(monkeypatch, client)

    result = runner.invoke(
        app,
        [
            "shows",
            "search",
            "howard",
            "--channel-id",
            "bogus",
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 1
    assert json.loads(result.output) == {"error": "No channel found for 'bogus'"}
    client.search_shows.assert_not_called()


def test_shows_detail_json(app: Typer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test shows single show as json."""
    client = MagicMock()
    page = sample_json("show_page.json")
    entity = page["page"]["entity"]
    episodes = shows_api.page_entities(page, "episode-audio")
    client.get_show.return_value = entity
    client.get_show_episodes.return_value = episodes
    _install_client(monkeypatch, client)

    result = runner.invoke(
        app,
        [
            "shows",
            entity["id"],
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 0
    assert json.loads(result.output) == show_detail_payload(entity, episodes)
    client.get_show.assert_called_once_with(entity["id"])


def test_shows_requires_id(app: Typer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test shows without a show id or channel."""
    client = MagicMock()
    _install_client(monkeypatch, client)

    result = runner.invoke(
        app,
        ["shows", "-U", "u", "-P", "p", "--output", "json"],
    )

    assert result.exit_code == 1
    assert "error" in json.loads(result.output)
    client.get_show.assert_not_called()


def test_shows_by_channel_json(
    app: Typer, monkeypatch: pytest.MonkeyPatch, octane_channel: XMChannel
) -> None:
    """Test shows by channel as json."""
    client = MagicMock()
    items = shows_api.search_entities(sample_json("shows_search.json"), "show")
    client.get_channel.return_value = octane_channel
    client.get_channel_shows.return_value = items
    _install_client(monkeypatch, client)

    result = runner.invoke(
        app,
        [
            "shows",
            "--channel-id",
            "octane",
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 0
    assert json.loads(result.output) == [show_payload(item) for item in items]
    client.get_channel.assert_called_once_with("octane")
    client.get_channel_shows.assert_called_once_with(octane_channel)
    client.search_shows.assert_not_called()


def test_shows_by_channel_failure(
    app: Typer, monkeypatch: pytest.MonkeyPatch, octane_channel: XMChannel
) -> None:
    """Test shows by channel when the shows cannot be fetched."""
    client = MagicMock()
    client.get_channel.return_value = octane_channel
    client.get_channel_shows.return_value = None
    _install_client(monkeypatch, client)

    result = runner.invoke(
        app,
        [
            "shows",
            "--channel-id",
            "octane",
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
        "error": "Could not get shows for channel 'octane'"
    }


def test_shows_by_channel_unknown_channel(
    app: Typer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test shows by channel with an unknown channel."""
    client = MagicMock()
    client.get_channel.return_value = None
    _install_client(monkeypatch, client)

    result = runner.invoke(
        app,
        [
            "shows",
            "--channel-id",
            "bogus",
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 1
    assert json.loads(result.output) == {"error": "No channel found for 'bogus'"}
    client.get_channel_shows.assert_not_called()


def test_shows_detail_unknown(app: Typer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test shows single show with an unknown show."""
    client = MagicMock()
    client.get_show.return_value = None
    _install_client(monkeypatch, client)

    result = runner.invoke(
        app,
        [
            "shows",
            "bogus",
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 1
    assert json.loads(result.output) == {"error": "No show found for 'bogus'"}


def test_episodes_search_json(app: Typer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test episodes search as json."""
    client = MagicMock()
    items = shows_api.search_entities(sample_json("shows_search.json"), "episode-audio")
    client.search_episodes.return_value = items
    _install_client(monkeypatch, client)

    result = runner.invoke(
        app,
        [
            "episodes",
            "search",
            "howard",
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 0
    assert json.loads(result.output) == [episode_payload(item) for item in items]
    client.search_episodes.assert_called_once_with("howard")


def test_episodes_search_filters_by_channel(
    app: Typer, monkeypatch: pytest.MonkeyPatch, octane_channel: XMChannel
) -> None:
    """Test episodes search with a channel filter."""
    client = MagicMock()
    items = shows_api.search_entities(sample_json("shows_search.json"), "episode-audio")
    client.search_episodes.return_value = items
    client.get_channel.return_value = octane_channel
    _install_client(monkeypatch, client)

    result = runner.invoke(
        app,
        [
            "episodes",
            "search",
            "howard",
            "--channel-id",
            "octane",
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 0
    assert json.loads(result.output) == [episode_payload(item) for item in items]
    client.get_channel.assert_called_once_with("octane")


def test_episodes_search_unknown_channel_filter(
    app: Typer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test episodes search with an unknown channel filter."""
    client = MagicMock()
    client.get_channel.return_value = None
    _install_client(monkeypatch, client)

    result = runner.invoke(
        app,
        [
            "episodes",
            "search",
            "howard",
            "--channel-id",
            "bogus",
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 1
    assert json.loads(result.output) == {"error": "No channel found for 'bogus'"}
    client.search_episodes.assert_not_called()


def test_episodes_by_show_json(app: Typer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test episodes by show as json."""
    client = MagicMock()
    items = shows_api.page_entities(sample_json("show_page.json"), "episode-audio")
    client.get_show_episodes.return_value = items
    _install_client(monkeypatch, client)

    result = runner.invoke(
        app,
        [
            "episodes",
            "--show",
            "show-guid",
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 0
    assert json.loads(result.output) == [episode_payload(item) for item in items]
    client.get_show_episodes.assert_called_once_with("show-guid")


def test_episodes_by_show_filters_by_channel(
    app: Typer, monkeypatch: pytest.MonkeyPatch, octane_channel: XMChannel
) -> None:
    """Test episodes by show with a channel filter."""
    client = MagicMock()
    items = shows_api.page_entities(sample_json("show_page.json"), "episode-audio")
    client.get_show_episodes.return_value = items
    client.get_channel.return_value = octane_channel
    _install_client(monkeypatch, client)

    result = runner.invoke(
        app,
        [
            "episodes",
            "--show",
            "show-guid",
            "--channel-id",
            "octane",
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 0
    assert json.loads(result.output) == [episode_payload(item) for item in items]
    client.get_channel.assert_called_once_with("octane")


def test_episodes_detail_json(app: Typer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test episodes single episode as json."""
    client = MagicMock()
    page = sample_json("episode_page.json")
    entity = page["page"]["entity"]
    data = {"entity": entity}
    client.get_episode.return_value = data
    _install_client(monkeypatch, client)

    result = runner.invoke(
        app,
        [
            "episodes",
            entity["id"],
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 0
    assert json.loads(result.output) == episode_payload(data)
    client.get_episode.assert_called_once_with(entity["id"])


def test_episodes_requires_id_or_show(
    app: Typer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test episodes without an episode id, show or channel."""
    client = MagicMock()
    _install_client(monkeypatch, client)

    result = runner.invoke(
        app,
        ["episodes", "-U", "u", "-P", "p", "--output", "json"],
    )

    assert result.exit_code == 1
    assert "error" in json.loads(result.output)
    client.get_episode.assert_not_called()


def test_episodes_by_channel_json(
    app: Typer, monkeypatch: pytest.MonkeyPatch, octane_channel: XMChannel
) -> None:
    """Test episodes by channel as json."""
    client = MagicMock()
    items = shows_api.search_entities(sample_json("shows_search.json"), "episode-audio")
    client.get_channel.return_value = octane_channel
    client.get_channel_episodes.return_value = items
    _install_client(monkeypatch, client)

    result = runner.invoke(
        app,
        [
            "episodes",
            "--channel-id",
            "octane",
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 0
    assert json.loads(result.output) == [episode_payload(item) for item in items]
    client.get_channel.assert_called_once_with("octane")
    client.get_channel_episodes.assert_called_once_with(octane_channel)
    client.get_show_episodes.assert_not_called()


def test_episodes_by_channel_failure(
    app: Typer, monkeypatch: pytest.MonkeyPatch, octane_channel: XMChannel
) -> None:
    """Test episodes by channel when the episodes cannot be fetched."""
    client = MagicMock()
    client.get_channel.return_value = octane_channel
    client.get_channel_episodes.return_value = None
    _install_client(monkeypatch, client)

    result = runner.invoke(
        app,
        [
            "episodes",
            "--channel-id",
            "octane",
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
        "error": "Could not get episodes for channel 'octane'"
    }


def test_episodes_by_channel_unknown_channel(
    app: Typer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test episodes by channel with an unknown channel."""
    client = MagicMock()
    client.get_channel.return_value = None
    _install_client(monkeypatch, client)

    result = runner.invoke(
        app,
        [
            "episodes",
            "--channel-id",
            "bogus",
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 1
    assert json.loads(result.output) == {"error": "No channel found for 'bogus'"}
    client.get_channel_episodes.assert_not_called()


def test_episodes_detail_unknown(app: Typer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test episodes single episode with an unknown episode."""
    client = MagicMock()
    client.get_episode.return_value = None
    _install_client(monkeypatch, client)

    result = runner.invoke(
        app,
        [
            "episodes",
            "bogus",
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 1
    assert json.loads(result.output) == {"error": "No episode found for 'bogus'"}


STREAM_KEY = bytes(range(16))


def _adts_frames(count: int, frame_len: int = 400) -> bytes:
    header = bytearray([0xFF, 0xF1, 0x50, 0x80, 0x00, 0x1F, 0xFC])
    header[3] = (header[3] & 0xFC) | ((frame_len >> 11) & 0x03)
    header[4] = (frame_len >> 3) & 0xFF
    header[5] = (header[5] & 0x1F) | ((frame_len & 0x07) << 5)
    return (bytes(header) + b"\x00" * (frame_len - 7)) * count


def _encrypt_segment(payload: bytes, iv: bytes) -> bytes:
    pad = 16 - len(payload) % 16
    encryptor = Cipher(algorithms.AES(STREAM_KEY), modes.CBC(iv)).encryptor()
    return encryptor.update(payload + bytes([pad]) * pad) + encryptor.finalize()


def _wire_episode_download(client: MagicMock, payloads: list[bytes]) -> bytes:
    page = sample_json("episode_page.json")
    client.get_episode.return_value = {"entity": page["page"]["entity"]}
    uris = [f"episode-{i}.aac" for i in range(len(payloads))]
    encrypted = {
        uri: _encrypt_segment(payload, i.to_bytes(16, "big"))
        for i, (uri, payload) in enumerate(zip(uris, payloads, strict=False))
    }
    client.get_episode_playlist.return_value = (
        '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="/key/k"\n' + "\n".join(uris) + "\n"
    )
    client.get_episode_segment.side_effect = lambda _episode_id, name: encrypted.get(
        name
    )
    client.get_playback_key.return_value = STREAM_KEY
    return b"".join(payloads)


class FakePopen:
    # stands in for the ffmpeg process an episode download spawns
    """Fake subprocess returning canned output."""

    last: FakePopen | None = None

    def __init__(
        self,
        args: list[str],
        stdin: int | None = None,
        stderr: int | None = None,
        stdout: int | None = None,
    ) -> None:
        self.args = list(args)
        self.target = pathlib.Path(self.args[-1])
        self.written = bytearray()
        self.stdin = self
        self.stderr = io.BytesIO(b"")
        self.stdout = io.BytesIO(b"")
        self.returncode = 0
        self.killed = False
        self.closed = False
        FakePopen.last = self

    def write(self, data: bytes) -> None:
        """Record written bytes."""
        self.written.extend(data)

    def close(self) -> None:
        """Mark the process closed."""
        self.closed = True
        # emulate ffmpeg finishing the target file when its stdin closes
        self.target.write_bytes(bytes(self.written))

    def read(self, *_args: object) -> bytes:
        """Return no remaining output."""
        return b""

    def poll(self) -> int | None:
        """Return the exit code once closed, else none."""
        return self.returncode if self.closed else None

    def wait(self, _timeout: float | None = None) -> int:
        """Return the recorded exit code."""
        return self.returncode

    def kill(self) -> None:
        """Mark the process killed."""
        self.killed = True
        self.returncode = -9


class FailingPopen(FakePopen):
    # an ffmpeg that exits non-zero without writing its target
    """Fake subprocess that fails with an exit code."""

    def __init__(
        self,
        args: list[str],
        stdin: int | None = None,
        stderr: int | None = None,
        stdout: int | None = None,
    ) -> None:
        super().__init__(args, stdin=stdin, stderr=stderr, stdout=stdout)
        self.returncode = 1
        self.stderr = io.BytesIO(b"boom")

    @override
    def close(self) -> None:
        self.closed = True


def test_episodes_download_m4a_json(
    app: Typer, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Test episodes download as m4a, remuxed by ffmpeg through a part file."""
    client = MagicMock()
    audio = _wire_episode_download(client, [_adts_frames(1), _adts_frames(2)])
    _install_client(monkeypatch, client)
    monkeypatch.setattr("sxm.cli.shutil.which", lambda _cmd: "/usr/bin/ffmpeg")
    monkeypatch.setattr("sxm.cli.subprocess.Popen", FakePopen)
    out = tmp_path / "episode.m4a"

    result = runner.invoke(
        app,
        [
            "episodes",
            "download",
            "ep1",
            "--output-file",
            str(out),
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {
        "path": str(out),
        "format": "m4a",
        "bytes": len(audio),
    }
    part = tmp_path / f".{out.name}.part"
    assert out.read_bytes() == audio
    assert not part.exists()
    proc = FakePopen.last
    assert proc is not None
    assert proc.target == part
    args = proc.args
    assert "-nostdin" in args
    assert args[args.index("-c:a") + 1] == "copy"
    assert args[args.index("-bsf:a") + 1] == "aac_adtstoasc"
    assert args[-1] == str(part)


def test_episodes_download_mp3_transcodes(
    app: Typer, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Test episodes download as mp3, transcoded by ffmpeg."""
    client = MagicMock()
    audio = _wire_episode_download(client, [_adts_frames(1)])
    _install_client(monkeypatch, client)
    monkeypatch.setattr("sxm.cli.shutil.which", lambda _cmd: "/usr/bin/ffmpeg")
    monkeypatch.setattr("sxm.cli.subprocess.Popen", FakePopen)
    out = tmp_path / "episode.mp3"

    result = runner.invoke(
        app,
        [
            "episodes",
            "download",
            "ep1",
            "--format",
            "mp3",
            "--output-file",
            str(out),
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {
        "path": str(out),
        "format": "mp3",
        "bytes": len(audio),
    }
    proc = FakePopen.last
    assert proc is not None
    args = proc.args
    assert args[args.index("-c:a") + 1] == "libmp3lame"
    assert args[args.index("-b:a") + 1] == "256k"


def test_episodes_download_defaults_to_episode_filename(
    app: Typer, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Test episodes download naming the file after the episode by default."""
    client = MagicMock()
    audio = _wire_episode_download(client, [_adts_frames(1)])
    _install_client(monkeypatch, client)
    monkeypatch.setattr("sxm.cli.shutil.which", lambda _cmd: "/usr/bin/ffmpeg")
    monkeypatch.setattr("sxm.cli.subprocess.Popen", FakePopen)
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(
        app,
        ["episodes", "download", "ep1", "-U", "u", "-P", "p", "--output", "json"],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    saved = pathlib.Path(payload["path"])
    assert saved.parent == pathlib.Path()
    assert saved.suffix == ".m4a"
    assert saved.read_bytes() == audio


def test_episodes_download_m4a_without_ffmpeg_fails(
    app: Typer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test episodes download as m4a without ffmpeg."""
    client = MagicMock()
    _install_client(monkeypatch, client)
    monkeypatch.setattr("sxm.cli.shutil.which", lambda _cmd: None)

    result = runner.invoke(
        app,
        [
            "episodes",
            "download",
            "ep1",
            "--format",
            "m4a",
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
        "error": "M4A download requires ffmpeg, which is not installed"
    }
    client.get_episode.assert_not_called()


def test_episodes_download_defaults_to_aac_without_ffmpeg(
    app: Typer, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Test episodes download defaulting to aac without ffmpeg."""
    client = MagicMock()
    audio = _wire_episode_download(client, [_adts_frames(1)])
    _install_client(monkeypatch, client)
    monkeypatch.setattr("sxm.cli.shutil.which", lambda _cmd: None)
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(
        app,
        ["episodes", "download", "ep1", "-U", "u", "-P", "p", "--output", "json"],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    saved = pathlib.Path(payload["path"])
    assert payload["format"] == "aac"
    assert saved.suffix == ".aac"
    assert saved.read_bytes() == audio


def test_episodes_download_aac_without_ffmpeg_succeeds(
    app: Typer, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Test episodes download as aac without ffmpeg."""
    client = MagicMock()
    audio = _wire_episode_download(client, [_adts_frames(1)])
    _install_client(monkeypatch, client)
    monkeypatch.setattr("sxm.cli.shutil.which", lambda _cmd: None)
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(
        app,
        [
            "episodes",
            "download",
            "ep1",
            "--format",
            "aac",
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    saved = pathlib.Path(payload["path"])
    assert payload["format"] == "aac"
    assert saved.suffix == ".aac"
    assert saved.read_bytes() == audio


def test_episodes_download_mp3_without_ffmpeg_fails(
    app: Typer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test episodes download as mp3 without ffmpeg."""
    client = MagicMock()
    _install_client(monkeypatch, client)
    monkeypatch.setattr("sxm.cli.shutil.which", lambda _cmd: None)

    result = runner.invoke(
        app,
        [
            "episodes",
            "download",
            "ep1",
            "--format",
            "mp3",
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
        "error": "MP3 download requires ffmpeg, which is not installed"
    }
    client.get_episode.assert_not_called()


def test_episodes_download_warns_on_extension_mismatch(
    app: Typer, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Test episodes download warning on an --output-file extension mismatch."""
    client = MagicMock()
    audio = _wire_episode_download(client, [_adts_frames(1)])
    _install_client(monkeypatch, client)
    monkeypatch.setattr("sxm.cli.shutil.which", lambda _cmd: "/usr/bin/ffmpeg")
    monkeypatch.setattr("sxm.cli.subprocess.Popen", FakePopen)
    out = tmp_path / "episode.mp3"

    result = CliRunner().invoke(
        app,
        [
            "episodes",
            "download",
            "ep1",
            "--output-file",
            str(out),
            "-U",
            "u",
            "-P",
            "p",
        ],
    )

    assert result.exit_code == 0, result.output
    warning = result.stderr.replace("!! ", "")
    assert "--output-file" in warning
    assert "ends in" in warning
    assert '".mp3"' in warning
    assert '"m4a"' in warning
    assert out.read_bytes() == audio


def test_episodes_download_removes_partial_file_on_failure(
    app: Typer, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Test episodes download removing the part file when a segment fails."""
    client = MagicMock()
    _wire_episode_download(client, [_adts_frames(1), _adts_frames(2)])
    original = client.get_episode_segment.side_effect
    calls = {"count": 0}
    calls_lock = threading.Lock()

    def flaky(_episode_id: str, name: str) -> bytes | None:
        # the download prefetches segments on worker threads, so the call
        # counter has to be updated atomically
        with calls_lock:
            calls["count"] += 1
            count = calls["count"]
        if count == 2:
            return None
        return original(_episode_id, name)  # type: ignore[ty:unsound-return]  # side_effect original is Any

    client.get_episode_segment.side_effect = flaky
    _install_client(monkeypatch, client)
    monkeypatch.setattr("sxm.cli.shutil.which", lambda _cmd: "/usr/bin/ffmpeg")
    monkeypatch.setattr("sxm.cli.subprocess.Popen", FakePopen)
    out = tmp_path / "episode.m4a"

    result = runner.invoke(
        app,
        [
            "episodes",
            "download",
            "ep1",
            "--output-file",
            str(out),
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 1
    assert "could not fetch segment" in result.output
    part = tmp_path / f".{out.name}.part"
    assert not out.exists()
    assert not part.exists()


def test_episodes_download_ffmpeg_failure_reports_stderr(
    app: Typer, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Test episodes download reporting ffmpeg's stderr when ffmpeg fails."""
    client = MagicMock()
    _wire_episode_download(client, [_adts_frames(1)])
    _install_client(monkeypatch, client)
    monkeypatch.setattr("sxm.cli.shutil.which", lambda _cmd: "/usr/bin/ffmpeg")
    monkeypatch.setattr("sxm.cli.subprocess.Popen", FailingPopen)
    out = tmp_path / "episode.m4a"

    result = runner.invoke(
        app,
        [
            "episodes",
            "download",
            "ep1",
            "--output-file",
            str(out),
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "json",
        ],
    )

    assert result.exit_code == 1
    error = json.loads(result.output)["error"]
    assert "ffmpeg could not write" in error
    assert "boom" in error
    assert not out.exists()


def test_episodes_download_unknown_episode(
    app: Typer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test episodes download with an unknown episode."""
    client = MagicMock()
    client.get_episode.return_value = None
    _install_client(monkeypatch, client)

    result = runner.invoke(
        app,
        ["episodes", "download", "bogus", "-U", "u", "-P", "p", "--output", "json"],
    )

    assert result.exit_code == 1
    assert json.loads(result.output) == {"error": "No episode found for 'bogus'"}


def test_episode_audio_seconds_sums_extinf() -> None:
    """Test _episode_audio_seconds summing the EXTINF durations."""
    segments = [
        StreamSegment(0, "a.aac", "k", None, 9.5),
        StreamSegment(1, "b.aac", "k", None, 10.5),
    ]

    assert _episode_audio_seconds(segments, 999_999) == 20.0


def test_episode_audio_seconds_falls_back_to_payload_duration() -> None:
    """Test _episode_audio_seconds falling back to the payload duration."""
    segments = [
        StreamSegment(0, "a.aac", "k", None),
        StreamSegment(1, "b.aac", "k", None),
    ]

    assert _episode_audio_seconds(segments, 42_000) == 42.0


def test_episode_audio_seconds_unknown() -> None:
    """Test _episode_audio_seconds returning None without any duration."""
    segments = [StreamSegment(0, "a.aac", "k", None)]

    assert _episode_audio_seconds(segments, None) is None


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("out_time_us=60023583", 60.023583),
        ("out_time_ms=60023583", 60.023583),
        ("out_time=01:02:03.500000", 3723.5),
        ("out_time_us=N/A", None),
        ("progress=continue", None),
    ],
)
def test_parse_ffmpeg_progress_line(line: str, expected: float | None) -> None:
    """Test _parse_ffmpeg_progress_line."""
    result = _parse_ffmpeg_progress_line(line)

    if expected is None:
        assert result is None
    else:
        assert result == pytest.approx(expected)


def test_download_progress_clamps_to_total_and_is_monotonic() -> None:
    """Test _DownloadProgress clamping to its total and never moving backwards."""
    progress = _DownloadProgress(
        enabled=True, total=10.0, description="Downloading episode.m4a"
    )

    progress.set_completed(4.0)
    progress.set_completed(2.0)
    assert progress._completed == 4.0
    progress.set_completed(99.0)
    assert progress._completed == 10.0
    progress.finish()
    assert progress._completed == 10.0


def test_download_progress_disabled_is_noop() -> None:
    """Test _DownloadProgress doing nothing when disabled."""
    progress = _DownloadProgress(
        enabled=False, total=10.0, description="Downloading episode.m4a"
    )

    with progress:
        progress.advance(5.0)
        progress.add_bytes(1024)
        progress.finish()

    assert progress._completed == 0.0
    assert progress._bytes == 0
    assert progress.speed_text() == "-- B/s"


@pytest.mark.parametrize(
    ("rate", "expected"),
    [
        (-10.0, "0 B/s"),
        (0.0, "0 B/s"),
        (512.0, "512 B/s"),
        (1024.0, "1.0 KiB/s"),
        (1536.0, "1.5 KiB/s"),
        (1024.0**2, "1.0 MiB/s"),
        (5 * 1024.0**3, "5.0 GiB/s"),
        (1024.0**4, "1.0 TiB/s"),
        (1024.0**5, "1024.0 TiB/s"),
    ],
)
def test_format_rate(rate: float, expected: str) -> None:
    """Test _format_rate."""
    assert _format_rate(rate) == expected


def test_download_progress_reports_average_speed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test _DownloadProgress.speed_text reporting the average speed."""
    now = {"value": 100.0}
    monkeypatch.setattr("sxm.cli.time.monotonic", lambda: now["value"])
    progress = _DownloadProgress(
        enabled=True, total=10.0, description="Downloading episode.aac"
    )

    with progress:
        assert progress.speed_text() == "-- B/s"
        progress.add_bytes(2 * 1024 * 1024)
        now["value"] = 101.0
        assert progress.speed_text() == "2.0 MiB/s"
        now["value"] = 105.0
        assert progress.speed_text() == "409.6 KiB/s"


def test_write_audio_file_advances_progress_per_aac_segment(
    tmp_path: pathlib.Path,
) -> None:
    """Test _write_audio_file advancing progress per aac segment."""
    out = tmp_path / "episode.aac"
    progress = _DownloadProgress(
        enabled=True, total=4.0, description="Downloading episode.aac"
    )
    segments = [(b"aa", 1.0), (b"bb", 3.0)]

    with progress:
        _write_audio_file(out, None, iter(segments), progress)

    assert out.read_bytes() == b"aabb"
    assert progress._completed == 4.0
    assert progress._bytes == 4


class ProgressPopen(FakePopen):
    # an ffmpeg that reports its progress on stdout as -progress lines
    """Fake subprocess reporting progress output."""

    def __init__(
        self,
        args: list[str],
        stdin: int | None = None,
        stderr: int | None = None,
        stdout: int | None = None,
    ) -> None:
        super().__init__(args, stdin=stdin, stderr=stderr, stdout=stdout)
        self.stdout = io.BytesIO(
            b"out_time_us=1500000\nprogress=continue\nout_time_us=3000000\n"
        )


def test_write_audio_file_tracks_ffmpeg_progress(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Test _write_audio_file following ffmpeg's progress output."""
    monkeypatch.setattr("sxm.cli.subprocess.Popen", ProgressPopen)
    out = tmp_path / "episode.m4a"
    progress = _DownloadProgress(
        enabled=True, total=3.0, description="Downloading episode.m4a"
    )
    segments = [(b"first", 1.5), (b"second", 1.5)]

    with progress:
        _write_audio_file(out, ["ffmpeg", str(out)], iter(segments), progress)

    assert out.read_bytes() == b"firstsecond"
    assert progress._completed == 3.0
    assert progress._bytes == 11


def test_iter_download_audio_prefetches_in_parallel_and_keeps_order() -> None:
    """Test _iter_download_audio prefetching in parallel and keeping order."""
    payloads = [_adts_frames(1), _adts_frames(2)]
    uris = ["a.aac", "b.aac"]
    encrypted = {
        uri: _encrypt_segment(payload, i.to_bytes(16, "big"))
        for i, (uri, payload) in enumerate(zip(uris, payloads, strict=False))
    }
    segments = [StreamSegment(i, uri, "k", None, 1.0) for i, uri in enumerate(uris)]
    first_started = threading.Event()
    release_first = threading.Event()
    completed = []
    completed_lock = threading.Lock()

    def get_segment(_episode_id: str, name: str) -> bytes:
        if name == "a.aac":
            first_started.set()
            release_first.wait(timeout=5)
        else:
            assert first_started.wait(timeout=5)
            release_first.set()
        with completed_lock:
            completed.append(name)
        return encrypted[name]

    client = MagicMock()
    client.get_episode_segment.side_effect = get_segment
    client.get_playback_key.return_value = STREAM_KEY

    results = list(_iter_download_audio(client, "ep1", segments, 2.0))

    assert [audio for audio, _seconds in results] == payloads
    assert [seconds for _audio, seconds in results] == [1.0, 1.0]
    # the second segment finished first, proving both were in flight at once
    assert completed == ["b.aac", "a.aac"]


def test_episodes_download_rich_renders_progress(
    app: Typer, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Test episodes download with rich output asking ffmpeg for progress."""
    client = MagicMock()
    audio = _wire_episode_download(client, [_adts_frames(1), _adts_frames(2)])
    _install_client(monkeypatch, client)
    monkeypatch.setattr("sxm.cli.shutil.which", lambda _cmd: "/usr/bin/ffmpeg")
    monkeypatch.setattr("sxm.cli.subprocess.Popen", FakePopen)
    out = tmp_path / "episode.m4a"

    result = runner.invoke(
        app,
        [
            "episodes",
            "download",
            "ep1",
            "--output-file",
            str(out),
            "-U",
            "u",
            "-P",
            "p",
            "--output",
            "rich",
        ],
    )

    assert result.exit_code == 0, result.output
    assert out.read_bytes() == audio
    part = tmp_path / f".{out.name}.part"
    assert not part.exists()
    proc = FakePopen.last
    assert proc is not None
    args = proc.args
    assert args[args.index("-progress") + 1] == "pipe:1"
    assert args[-1] == str(part)
