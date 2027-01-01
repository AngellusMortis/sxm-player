"""Shared fixtures for the player tests."""

from __future__ import annotations

import json
import pathlib
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from cyclopts import App
from sxm.cli.player import main
from sxm.cli.server import server, server_app
from sxm.player.command import PlayerApp

BASE_DIR = pathlib.Path(__file__).parent.absolute()
SAMPLE_DIR = BASE_DIR / "sample_data"


@pytest.fixture(name="clean_sxm_env", autouse=True)
def clean_sxm_env_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    # the CLI options read SXM_* env vars; never let the developer's shell
    # leak credentials or config into the tests
    """Remove SXM credentials from the environment."""
    for var in [
        "SXM_PORT",
        "SXM_HOST",
        "SXM_DEBUG",
        "SXM_QUALITY",
        "SXM_PRECACHE",
        "SXM_OUTPUT_FOLDER",
        "SXM_LOG_HANDLER",
        "SXM_QUIET",
        "SXM_LOG_FILE_HANDLER",
        "SXM_LOG_FILE_VERBOSE",
        "SXM_PLAYER_CLASS",
        "SXM_CLI_CHANNEL_ID",
        "SXM_CLI_FILENAME",
        "SXM_ARCHIVE_SONGS",
        "SXM_ARCHIVE_SHOWS",
        "SXM_ARCHIVE_SHOW_ALLOWLIST",
        "SXM_ARCHIVE_SHOW_DENYLIST",
        "SXM_CACHE_DIR",
    ]:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(name="xm_channels_response")
def xm_channels_response_fixture() -> list[dict[str, Any]]:
    """Load the sample XM channels response fixture."""
    with (SAMPLE_DIR / "xm_channels.json").open() as json_file:
        return json.load(json_file)


@pytest.fixture(name="xm_live_channel_response")
def xm_live_channel_response_fixture() -> dict[str, Any]:
    """Load the sample XM live channel response fixture."""
    with (SAMPLE_DIR / "xm_live_channel.json").open() as json_file:
        return json.load(json_file)


@pytest.fixture(name="xm_live_channel")
def xm_live_channel_fixture(xm_live_channel_response: dict[str, Any]) -> dict[str, Any]:
    # the edge live update is a flat timeline, fed to update_live whole
    """Build an XM live channel from the sample response."""
    return xm_live_channel_response


@pytest.fixture(name="app")
def app_fixture(monkeypatch: pytest.MonkeyPatch) -> tuple[App, App]:
    # cyclopts renders help and error panels at the detected console
    # width; under pytest capture that is 80 columns, which truncates long
    # option names with an ellipsis (e.g. `--log-file-han…`) and wraps panel
    # text mid-token, breaking the CLI tests' substring assertions. Pin a
    # wide width so panels render without wrapping.
    """Build the player CLI app with a wide terminal."""
    monkeypatch.setenv("COLUMNS", "200")

    # PlayerApp mutates its default command as it registers player params,
    # so each test gets a fresh pair of apps rather than the module-level
    # singletons, which a previous test may already have augmented

    from sxm.cli.player import _player_meta  # noqa: PLC0415
    from sxm.cli.server import _server_meta  # noqa: PLC0415

    fresh_player = PlayerApp(name="player")
    fresh_player.meta.default(_player_meta(fresh_player))
    fresh_player.default(main)
    fresh_server = server_app.__class__(name="server")
    fresh_server.meta.default(_server_meta(fresh_server))
    fresh_server.default(server)
    return fresh_player, fresh_server
