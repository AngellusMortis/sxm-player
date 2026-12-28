"""Shared fixtures for the player tests."""

from __future__ import annotations

import json
import os
import pathlib
from typing import Any

# typer's rich rendering enables terminal mode when CI env vars such as
# GITHUB_ACTIONS are set, which injects ANSI escapes into CliRunner-captured
# output and breaks the CLI tests' substring assertions. typer reads this
# switch once at import time, so it must be set before any sxm.player import
os.environ.setdefault("_TYPER_FORCE_DISABLE_TERMINAL", "1")

import pytest
import typer

from sxm.player.cli import main
from sxm.player.command import ConfigCommandClass

BASE_DIR = pathlib.Path(__file__).parent.absolute()
SAMPLE_DIR = BASE_DIR / "sample_data"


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
def app_fixture(monkeypatch: pytest.MonkeyPatch) -> typer.Typer:
    # rich renders typer's help and error panels at the detected console
    # width; under pytest capture that is 80 columns, which truncates long
    # option names with an ellipsis (e.g. `--log-file-han…`) and wraps panel
    # text mid-token, breaking the CLI tests' substring assertions. Pin a
    # wide width so panels render without wrapping.
    """Build the player CLI app with a wide terminal."""
    monkeypatch.setenv("COLUMNS", "200")

    # mirrors the `sxm player` command registration in sxm.cli (the extra
    # standalone app keeps these tests independent of the root CLI's
    # import-time player wiring)
    typer_app = typer.Typer()
    typer_app.command(
        cls=ConfigCommandClass,
        context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    )(main)
    return typer_app
