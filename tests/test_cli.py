import logging
from unittest.mock import MagicMock

import pytest
import typer
from typer.testing import CliRunner

from sxm import __main__ as sxm_main
from sxm.cli import main as cli_main
from sxm.models import QualitySize, RegionChoice, XMChannel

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
        "SXM_REGION",
        "SXM_QUALITY",
        "SXM_PRECACHE",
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
    # mirrors what `typer.run` builds inside `sxm.__main__.main`
    typer_app = typer.Typer()
    typer_app.command()(cli_main)
    return typer_app


def _mock_cli_client(monkeypatch):
    # the CLI only prints from the client; any printable channel works
    channel = MagicMock(
        id="octane", channel_number=37, name="Octane", guid="guid-octane"
    )
    client = MagicMock(return_value=MagicMock(channels={channel.guid: channel}))
    monkeypatch.setattr("sxm.cli.SXMClient", client)


@pytest.fixture
def xm_channels(xm_channels_response):
    return [XMChannel.from_dict(channel) for channel in xm_channels_response]


def test_help(app):
    result = runner.invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "--list-channels" in result.output
    assert "--port" in result.output


def test_verbose_flag(app, monkeypatch):
    # --verbose is the debug switch: it moves the CLI's logging from the
    # default INFO up to DEBUG
    basic_config = MagicMock()
    monkeypatch.setattr("sxm.cli.logging.basicConfig", basic_config)
    _mock_cli_client(monkeypatch)

    result = runner.invoke(app, ["--verbose", "-U", "u", "-P", "p", "--list-channels"])

    assert result.exit_code == 0
    assert basic_config.call_args.kwargs["level"] == logging.DEBUG


def test_default_logging_level(app, monkeypatch):
    basic_config = MagicMock()
    monkeypatch.setattr("sxm.cli.logging.basicConfig", basic_config)
    _mock_cli_client(monkeypatch)

    result = runner.invoke(app, ["-U", "u", "-P", "p", "--list-channels"])

    assert result.exit_code == 0
    assert basic_config.call_args.kwargs["level"] == logging.INFO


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
        app, ["--username", "u", "--password", "p", "--list-channels"]
    )

    assert result.exit_code == 0
    client_cls.assert_called_once_with(
        "u", "p", region=RegionChoice.US, quality=QualitySize.LARGE_256k
    )
    assert "ID" in result.output
    assert "octane" in result.output
    assert "37" in result.output


def test_run_server(app, monkeypatch):
    client_cls = MagicMock()
    run_server = MagicMock()
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)
    monkeypatch.setattr("sxm.cli.run_http_server", run_server)

    result = runner.invoke(
        app,
        [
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
    run_server.assert_called_once_with(
        client_cls.return_value, 1234, ip="10.0.0.1", precache=True
    )


def test_run_server_options(app, monkeypatch):
    client_cls = MagicMock()
    run_server = MagicMock()
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)
    monkeypatch.setattr("sxm.cli.run_http_server", run_server)

    result = runner.invoke(
        app,
        [
            "-U",
            "user",
            "-P",
            "pass",
            "-p",
            "9998",
            "-h",
            "0.0.0.0",
            "-r",
            "CA",
            "-q",
            "SMALL",
            "--no-precache",
        ],
    )

    assert result.exit_code == 0
    client_cls.assert_called_once_with(
        "user", "pass", region=RegionChoice.CA, quality=QualitySize.SMALL_64k
    )
    run_server.assert_called_once_with(
        client_cls.return_value, 9998, ip="0.0.0.0", precache=False
    )


def test_quality_env_var(app, monkeypatch):
    channel = MagicMock(
        id="octane", channel_number=37, name="Octane", guid="guid-octane"
    )
    client = MagicMock(channels={channel.guid: channel})
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)
    monkeypatch.setenv("SXM_QUALITY", "SMALL")

    result = runner.invoke(app, ["-U", "u", "-P", "p", "--list-channels"])

    assert result.exit_code == 0
    client_cls.assert_called_once_with(
        "u", "p", region=RegionChoice.US, quality=QualitySize.SMALL_64k
    )


def test_region_env_var_only_feeds_region(app, monkeypatch):
    # SXM_REGION used to leak into --quality as well, so any region value
    # aborted CLI startup with a validation error
    channel = MagicMock(
        id="octane", channel_number=37, name="Octane", guid="guid-octane"
    )
    client = MagicMock(channels={channel.guid: channel})
    client_cls = MagicMock(return_value=client)
    monkeypatch.setattr("sxm.cli.SXMClient", client_cls)
    monkeypatch.setenv("SXM_REGION", "CA")

    result = runner.invoke(app, ["-U", "u", "-P", "p", "--list-channels"])

    assert result.exit_code == 0
    client_cls.assert_called_once_with(
        "u", "p", region=RegionChoice.CA, quality=QualitySize.LARGE_256k
    )
