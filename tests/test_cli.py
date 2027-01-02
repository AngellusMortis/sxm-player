"""Tests for the sxm CLI."""

from __future__ import annotations

import csv
import inspect
import io
import json
import logging
import os
import pathlib
import subprocess
import sys
import threading
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import av
import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from sxm import __main__ as sxm_main
from sxm import cli as sxm_cli
from sxm.api import StreamSegment
from sxm.api import shows as shows_api
from sxm.api.payloads import episode_payload, show_detail_payload, show_payload
from sxm.api.storage.paths import cache_root, storage_root
from sxm.cli import (
    _download_segment,
    _DownloadProgress,
    _episode_audio_seconds,
    _EpisodeDownloadError,
    _format_rate,
    _format_seconds,
    _iter_download_audio,
    _remove_partial_download,
    _write_audio_file,
    channels_app,
    episodes_download,
)
from sxm.cli import app as cli_app
from sxm.cli.common import (
    format_aired,
    format_duration,
    print_episode_table,
    print_record,
)
from sxm.cli.player import main
from sxm.cli.server import server
from sxm.models import QualitySize, XMChannel
from tests._adts import adts_bytes

if TYPE_CHECKING:
    from cyclopts import App

DOCS_DATA_DIR = pathlib.Path(__file__).parent.parent / "docs" / "_data"


@pytest.fixture(name="clean_sxm_env", autouse=True)
def clean_sxm_env_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    # the CLI options read SXM_* env vars; never let the developer's shell
    # leak credentials or config into the tests
    """Remove SXM credentials from the environment."""
    for var in [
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


@pytest.fixture(name="stored_credentials", autouse=True)
def stored_credentials_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    """Seed live stored credentials for the login gate."""
    from sxm.api.credentials import Credentials  # noqa: PLC0415

    creds = Credentials(
        refresh_token="refresh-token", refresh_token_expires_at=9999999999.0
    )

    async def _load(*args: object, **kwargs: object) -> Credentials:
        return creds

    monkeypatch.setattr("sxm.api.credentials.Credentials.load", staticmethod(_load))

    async def _verify() -> bool:
        return True

    monkeypatch.setattr("sxm.api.credentials.Credentials.verify", staticmethod(_verify))


@pytest.fixture(name="plain_cli_output", autouse=True)
def plain_cli_output_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    # cyclopts renders help at the detected console width; pin a wide
    # width so panels render without wrapping mid-token
    """Force plain, uncolored CLI output."""
    for var in ["GITHUB_ACTIONS", "FORCE_COLOR", "PY_COLORS"]:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("COLUMNS", "200")
    # a Console created by an earlier test under a real tty caches
    # is_terminal=True; drop the singletons so this test's Console is
    # created under pytest capture (not a tty)
    import sxm.cli.common as _common  # noqa: PLC0415

    monkeypatch.setattr(_common, "_stdout_console", None)
    monkeypatch.setattr(_common, "_stderr_console", None)


@pytest.fixture(name="isolated_channel_cache", autouse=True)
def isolated_channel_cache_fixture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    # the CLI builds its client with channel_cache=True, so its commands
    # read and write the on-disk lineup cache; point the storage root
    # at the test's tmp dir so tests start cold and never touch the
    # developer's
    """Isolate the channel cache in a temporary directory."""
    monkeypatch.setenv("SXM_CACHE_DIR", str(tmp_path / "cache"))


@pytest.fixture(name="app")
def app_fixture() -> App:
    """Provide the CLI app for the tests."""
    return cli_app


def _run(app: App, tokens: list[str], *, stdin: str = "") -> tuple[int, str]:
    """Run a Cyclopts app, returning (exit code, combined output)."""
    out, err = io.StringIO(), io.StringIO()
    old_stdin = sys.stdin
    sys.stdin = io.StringIO(stdin)
    try:
        with redirect_stdout(out), redirect_stderr(err):
            try:
                app(tokens, result_action="return_value")
                return 0, out.getvalue() + err.getvalue()
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 0
                return code, out.getvalue() + err.getvalue()
    finally:
        sys.stdin = old_stdin


def _mock_cli_client(monkeypatch: pytest.MonkeyPatch) -> None:
    # the CLI only prints from the client; any printable channel works, with
    # real scalars so the json output path can serialize the mock
    client = MagicMock()
    client.get_channels.return_value = []
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", MagicMock(return_value=client))


@pytest.fixture(name="xm_channels")
def xm_channels_fixture(channels_response: list[dict[str, Any]]) -> list[XMChannel]:
    """Build XM channels from the sample response."""
    return [XMChannel.from_dict(channel) for channel in channels_response]


@pytest.fixture(name="octane_channel")
def octane_channel_fixture(xm_channels: list[XMChannel]) -> XMChannel:
    """Provide the Octane channel from the sample lineup."""
    return next(channel for channel in xm_channels if channel.id == "octane")


def test_help(app: App) -> None:
    """Test help listing the top-level commands."""
    code, output = _run(app, ["--help"])

    assert code == 0
    assert "player" in output
    assert "server" in output
    assert "channels" in output
    # the pre-refactor command names are gone
    assert "list-channels" not in output
    assert "now-playing" not in output


def test_channels_help_lists_now_playing(app: App) -> None:
    """Test channels help listing now-playing and the channel id argument."""
    code, output = _run(app, ["channels", "--help"])

    assert code == 0
    assert "now-playing" in output
    # Cyclopts renders the positional as `CHANNEL-ID` in the help panel
    assert "CHANNEL-ID" in output


def test_verbose_flag(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test --verbose setting the logging level to DEBUG."""
    # --verbose is the debug switch: it moves the CLI's logging from the
    # default INFO up to DEBUG
    basic_config = MagicMock()
    monkeypatch.setattr("sxm.cli.logging.basicConfig", basic_config)
    _mock_cli_client(monkeypatch)

    code, _output = _run(
        app,
        [
            "channels",
            "--verbose",
        ],
    )

    assert code == 0
    assert basic_config.call_args.kwargs["level"] == logging.DEBUG


def test_cache_dir_flag_configures_storage_root(
    app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test --cache-dir configuring the storage root."""
    # --cache-dir points the channel lineup cache at the given root
    _mock_cli_client(monkeypatch)
    monkeypatch.setattr("sxm.api.storage.paths._PROCESS_OVERRIDE", None, raising=False)
    code, _output = _run(
        app,
        ["channels", "--cache-dir", str(tmp_path / "custom")],
    )
    assert code == 0
    assert storage_root() == (tmp_path / "custom").resolve()


def test_cache_dir_env_var_configures_storage_root(
    app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test SXM_CACHE_DIR configuring the cache root."""
    _mock_cli_client(monkeypatch)
    monkeypatch.setenv("SXM_CACHE_DIR", str(tmp_path / "from-env"))
    code, _output = _run(
        app,
        [
            "channels",
        ],
    )
    assert code == 0
    assert cache_root() == (tmp_path / "from-env").resolve()


def test_cache_dir_flag_beats_env_var(
    app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test --cache-dir beating SXM_CACHE_DIR."""
    _mock_cli_client(monkeypatch)
    monkeypatch.setenv("SXM_CACHE_DIR", str(tmp_path / "from-env"))
    code, _output = _run(
        app,
        ["channels", "--cache-dir", str(tmp_path / "from-flag")],
    )
    assert code == 0
    assert storage_root() == (tmp_path / "from-flag").resolve()


def test_now_playing_accepts_cache_dir(
    app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test channels now-playing accepting --cache-dir."""
    client = MagicMock()
    client.get_channel.return_value = MagicMock(is_xtra=False)
    client.get_now_playing.return_value = None
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", MagicMock(return_value=client))
    code, _output = _run(
        app,
        [
            "channels",
            "now-playing",
            "octane",
            "--cache-dir",
            str(tmp_path / "custom"),
        ],
    )
    assert code == 1
    assert storage_root() == (tmp_path / "custom").resolve()


def test_quiet_flag(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test --quiet setting the logging level to ERROR."""
    # --quiet drops the CLI's logging to ERROR only
    basic_config = MagicMock()
    monkeypatch.setattr("sxm.cli.logging.basicConfig", basic_config)
    _mock_cli_client(monkeypatch)

    code, _output = _run(
        app,
        [
            "channels",
            "--quiet",
        ],
    )

    assert code == 0
    assert basic_config.call_args.kwargs["level"] == logging.ERROR


def test_quiet_env_var(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test SXM_QUIET setting the logging level to ERROR."""
    basic_config = MagicMock()
    monkeypatch.setattr("sxm.cli.logging.basicConfig", basic_config)
    _mock_cli_client(monkeypatch)
    monkeypatch.setenv("SXM_QUIET", "true")

    code, _output = _run(
        app,
        [
            "channels",
        ],
    )

    assert code == 0
    assert basic_config.call_args.kwargs["level"] == logging.ERROR


def test_default_logging_level(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test the logging level defaulting to INFO."""
    basic_config = MagicMock()
    monkeypatch.setattr("sxm.cli.logging.basicConfig", basic_config)
    _mock_cli_client(monkeypatch)

    code, _output = _run(
        app,
        [
            "channels",
        ],
    )

    assert code == 0
    assert basic_config.call_args.kwargs["level"] == logging.INFO


def test_log_file_defaults_to_storage_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test the default log file lives under the storage backend's files root."""
    from sxm.api.storage import configure as configure_storage  # noqa: PLC0415
    from sxm.api.storage.paths import default_log_file  # noqa: PLC0415
    from sxm.cli.options import resolve_log_file  # noqa: PLC0415

    configure_storage(tmp_path)
    assert resolve_log_file(None) == default_log_file()
    assert resolve_log_file(None, command="server") == default_log_file("server")
    assert default_log_file() == tmp_path / "files" / "logs" / "player.log"
    assert default_log_file("server") == tmp_path / "files" / "logs" / "server.log"
    assert resolve_log_file("") is None
    assert resolve_log_file(tmp_path / "custom.log") == tmp_path / "custom.log"
    configure_storage(None)


def test_profile_bound_logged_to_file(
    app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test the bound auth profile is logged to the log file."""
    # the binding line must land in the log file, not be dropped before
    # any handler exists: it is the runtime proof of which profile a run used.
    # pytest's logging plugin installs handlers on the root logger, which
    # would make configure_root_logger skip creating the file; detach them
    # so the launcher configures the real destinations
    _mock_cli_client(monkeypatch)
    root = logging.getLogger()
    saved = root.handlers[:]
    root.handlers[:] = []
    log_file = tmp_path / "logs" / "sxm.log"

    try:
        code, _output = _run(
            app,
            [
                "--profile",
                "logged",
                "--log-file",
                str(log_file),
                "channels",
            ],
        )

        assert code == 0
        assert log_file.is_file()
        lines = log_file.read_text().splitlines()
        assert any("Auth profile bound: logged" in line for line in lines)
    finally:
        for handler in root.handlers:
            handler.close()
        root.handlers[:] = saved


def test_default_logging_quiets_httpx(
    app: App, monkeypatch: pytest.MonkeyPatch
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
        code, _output = _run(
            app,
            [
                "channels",
            ],
        )

        assert code == 0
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
def test_docs_cli_defaults(command_name: str) -> None:
    """Test docs/_data/cli.json holding the real defaults of the proxy options."""
    documented = json.loads((DOCS_DATA_DIR / "cli.json").read_text())
    # the commands are plain functions; their signature defaults are the
    # proxy options' defaults (QualitySize is a str enum, so its value
    # equals the documented string)

    command = {"server": server, "player": main}[command_name]
    params = inspect.signature(command).parameters
    # the port default is documented per command: the player auto-selects
    # (0), the server keeps the hardcoded port
    assert params["port"].default == documented[f"{command_name}_port"]
    assert params["host"].default == documented["host"]

    # quality now lives on the root meta app (the five globals), not on
    # the command; its default is read from the meta default instead
    from sxm.cli import _root  # noqa: PLC0415
    from sxm.cli import app as root_app  # noqa: PLC0415

    assert (
        inspect.signature(_root(root_app)).parameters["quality"].default.value
        == documented["quality"]
    )


def test_channels_lineup(
    app: App, channels_response: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels lineup as a rich table."""
    # the lineup is the raw catalog pass-through the HTTP API serves too
    client = MagicMock()
    client.get_channels.return_value = channels_response
    client_cls = MagicMock(return_value=client)
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", client_cls)

    code, output = _run(
        app,
        ["channels", "--output", "rich"],
    )

    assert code == 0
    client_cls.assert_called_once_with(
        quality=QualitySize.LARGE_256k, channel_cache=True, refresh_owner=False
    )
    client.get_channels.assert_called_once_with(
        xtra_channels=True, channel_type=None, sort=None
    )
    assert "ID" in output
    assert "octane" in output
    assert "37" in output


def test_channels_lineup_json(
    app: App, channels_response: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels lineup as json."""
    client = MagicMock()
    client.get_channels.return_value = channels_response
    client_cls = MagicMock(return_value=client)
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", client_cls)

    code, _output = _run(app, ["channels", "--output", "json"])

    assert code == 0
    client.get_channels.assert_called_once_with(
        xtra_channels=True, channel_type=None, sort=None
    )


def test_channels_lineup_filters(
    app: App, channels_response: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels lineup with --channel-type and --sort."""
    client = MagicMock()
    client.get_channels.return_value = channels_response
    client_cls = MagicMock(return_value=client)
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", client_cls)

    code, output = _run(
        app,
        [
            "channels",
            "--channel-type",
            "music--rock",
            "--sort",
            "ALPHABETICAL_ASC",
            "--output",
            "json",
        ],
    )

    assert code == 0
    client.get_channels.assert_called_once_with(
        xtra_channels=True,
        channel_type="music--rock",
        sort="ALPHABETICAL_ASC",
    )
    # byte-identical with what the proxy serves at /api/channels/
    assert json.loads(output) == channels_response


def test_channels_lineup_defaults_to_json_when_piped(
    app: App, channels_response: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels lineup defaulting to json when piped."""
    # CliRunner is not a terminal, so the auto default falls back to json
    client = MagicMock()
    client.get_channels.return_value = channels_response
    client_cls = MagicMock(return_value=client)
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", client_cls)

    code, output = _run(
        app,
        [
            "channels",
        ],
    )

    assert code == 0
    assert json.loads(output) == channels_response


def test_channels_lineup_csv(
    app: App, channels_response: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels lineup as csv."""
    client = MagicMock()
    client.get_channels.return_value = channels_response
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", MagicMock(return_value=client))

    code, output = _run(app, ["channels", "--output", "csv"])

    assert code == 0
    client.get_channels.assert_called_once_with(
        xtra_channels=True, channel_type=None, sort=None
    )
    assert output.splitlines()[0] == "channel_number,name,channel_id,type"
    rows = list(csv.DictReader(io.StringIO(output)))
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


def test_channels_single_csv(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test channels single channel as csv."""
    client_cls = MagicMock()
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", client_cls)

    code, output = _run(app, ["channels", "--output", "csv", "octane"])

    assert code == 1
    assert "csv output is only available for the channel lineup" in output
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
    app: App, monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    """Test csv output on commands other than the channels lineup."""
    client_cls = MagicMock()
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", client_cls)

    code, _output = _run(app, [*args, "--output", "csv"])

    # click turns the choice down as a usage error before the command runs
    assert code == 2
    client_cls.assert_not_called()


def test_channels_single(
    app: App, octane_channel: XMChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels single channel as a rich table."""
    client = MagicMock()
    client.get_channel.return_value = octane_channel
    client_cls = MagicMock(return_value=client)
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", client_cls)

    code, output = _run(
        app,
        ["channels", "--output", "rich", "octane"],
    )

    assert code == 0
    client.get_channel.assert_called_once_with("octane")
    assert "Field" in output
    assert "octane" in output
    assert "Octane" in output


def test_channels_single_json(
    app: App, octane_channel: XMChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels single channel as json."""
    client = MagicMock()
    client.get_channel.return_value = octane_channel
    client_cls = MagicMock(return_value=client)
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", client_cls)

    code, output = _run(app, ["channels", "--output", "json", "octane"])

    assert code == 0
    # the same XMChannel payload the proxy serves at /api/channels/octane/
    assert json.loads(output) == octane_channel.model_dump()


def test_channels_single_unknown(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test channels single channel with an unknown channel."""
    client = MagicMock()
    client.get_channel.return_value = None
    client_cls = MagicMock(return_value=client)
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", client_cls)

    code, output = _run(
        app,
        ["channels", "--output", "rich", "bogus"],
    )

    assert code == 1
    assert "No channel found for 'bogus'" in output


def test_channels_single_unknown_errors_as_json(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels single channel reporting an unknown channel as json."""
    client = MagicMock()
    client.get_channel.return_value = None
    client_cls = MagicMock(return_value=client)
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", client_cls)

    code, output = _run(app, ["channels", "--output", "json", "bogus"])

    assert code == 1
    assert json.loads(output) == {"error": "No channel found for 'bogus'"}


def test_channels_single_options_after_positional(
    app: App, octane_channel: XMChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels single channel with options after the channel id."""
    # click stops parsing a group's own options at the first positional,
    # so the group hoists them back to the front; options after the
    # channel id parse the same as before it
    client = MagicMock()
    client.get_channel.return_value = octane_channel
    client_cls = MagicMock(return_value=client)
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", client_cls)

    code, output = _run(app, ["channels", "octane", "--output", "json"])

    assert code == 0
    client.get_channel.assert_called_once_with("octane")
    assert json.loads(output) == octane_channel.model_dump()


def test_channels_single_equals_spelling_after_positional(
    app: App, octane_channel: XMChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels single channel with --output=json after the channel id."""
    client = MagicMock()
    client.get_channel.return_value = octane_channel
    client_cls = MagicMock(return_value=client)
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", client_cls)

    code, output = _run(
        app,
        [
            "channels",
            "octane",
            "--output=json",
        ],
    )

    assert code == 0
    assert json.loads(output) == octane_channel.model_dump()


def test_channels_single_bare_invocation(
    app: App, octane_channel: XMChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels single channel with a bare invocation."""
    client = MagicMock()
    client.get_channel.return_value = octane_channel
    client_cls = MagicMock(return_value=client)
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", client_cls)

    code, output = _run(app, ["channels", "--output", "json", "octane"])

    assert code == 0
    assert json.loads(output) == octane_channel.model_dump()


def test_player_help_registers_default_cli_player(app: App) -> None:
    """Test player help listing the options of the default CLIPlayer."""
    # the player command registers CLIPlayer by default, so its options
    # appear without passing a player class
    code, output = _run(app, ["player", "--help"])

    assert code == 0
    assert "--channel-id" in output


def test_server_invokes_supervisor(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test server calling _run_proxy without a player or archiver."""
    # `sxm server` runs the HTTP proxy in-process, no runner or workers
    supervise = MagicMock(return_value=0)
    monkeypatch.setattr("sxm.cli.server._run_proxy", supervise)

    code, _output = _run(
        app,
        [
            "server",
            "--port",
            "1234",
            "--host",
            "10.0.0.1",
        ],
    )

    assert code == 0
    kwargs = supervise.call_args.kwargs
    assert kwargs["port"] == 1234
    assert kwargs["host"] == "10.0.0.1"
    assert kwargs["quality"] == QualitySize.LARGE_256k
    assert kwargs["precache"] is True


def test_server_options(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test server passing its options on to _run_proxy."""
    supervise = MagicMock(return_value=0)
    monkeypatch.setattr("sxm.cli.server._run_proxy", supervise)

    code, _output = _run(
        app,
        [
            "server",
            "-p",
            "9998",
            "-h",
            "0.0.0.0",
            "--quality",
            "SMALL",
            "--no-precache",
        ],
    )

    assert code == 0
    kwargs = supervise.call_args.kwargs
    assert kwargs["port"] == 9998
    assert kwargs["host"] == "0.0.0.0"
    assert kwargs["quality"] == QualitySize.SMALL_64k
    assert kwargs["precache"] is False


def test_now_playing(
    app: App, live_update_response: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels now-playing as rich text."""
    channel = MagicMock(id="octane", is_xtra=False)
    client = MagicMock()
    client.get_channel.return_value = channel
    client.get_now_playing.return_value = live_update_response
    client_cls = MagicMock(return_value=client)
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", client_cls)

    code, output = _run(
        app,
        [
            "channels",
            "now-playing",
            "octane",
            "--output",
            "rich",
        ],
    )

    assert code == 0
    client.get_channel.assert_called_once_with("octane")
    assert "Currently playing on octane" in output
    assert "Title: Beautiful" in output
    assert "Artist: Chad Gray" in output
    assert "Album: Beautiful" in output


def test_now_playing_json(
    app: App, live_update_response: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels now-playing as json."""
    channel = MagicMock(id="octane", is_xtra=False)
    client = MagicMock()
    client.get_channel.return_value = channel
    client.get_now_playing.return_value = live_update_response
    client_cls = MagicMock(return_value=client)
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", client_cls)

    code, output = _run(
        app,
        [
            "channels",
            "now-playing",
            "octane",
            "--output",
            "json",
        ],
    )

    assert code == 0
    # the same payload the proxy serves at /api/channels/octane/now-playing/
    assert json.loads(output) == {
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
    app: App, live_update_response: dict[str, Any], monkeypatch: pytest.MonkeyPatch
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
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", client_cls)

    code, output = _run(
        app,
        [
            "channels",
            "now-playing",
            "octane",
            "--output",
            "rich",
        ],
    )

    assert code == 0
    client.get_channel.assert_called_once_with("octane")
    assert "Currently playing on octane" in output


def test_now_playing_unknown_channel(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test channels now-playing with an unknown channel."""
    client = MagicMock()
    client.get_channel.return_value = None
    client_cls = MagicMock(return_value=client)
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", client_cls)

    code, output = _run(
        app,
        [
            "channels",
            "now-playing",
            "bogus",
            "--output",
            "rich",
        ],
    )

    assert code == 1
    assert "No channel found for 'bogus'" in output


def test_now_playing_errors_as_json(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test channels now-playing reporting an unknown channel as json."""
    client = MagicMock()
    client.get_channel.return_value = None
    client_cls = MagicMock(return_value=client)
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", client_cls)

    code, output = _run(
        app,
        [
            "channels",
            "now-playing",
            "bogus",
            "--output",
            "json",
        ],
    )

    assert code == 1
    assert json.loads(output) == {"error": "No channel found for 'bogus'"}


def test_now_playing_no_data(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test channels now-playing without live channel data."""
    channel = MagicMock(id="octane", is_xtra=False)
    client = MagicMock()
    client.get_channel.return_value = channel
    client.get_now_playing.return_value = None
    client_cls = MagicMock(return_value=client)
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", client_cls)

    code, output = _run(
        app,
        [
            "channels",
            "now-playing",
            "octane",
        ],
    )

    assert code == 1
    assert "Could not get live channel data for 'octane'" in output


def test_now_playing_xtra_channel(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test channels now-playing with an XTRA channel."""
    # XTRA channels stream curated clips on demand and never have live data
    channel = MagicMock(id="octane-just-music", is_xtra=True)
    client = MagicMock()
    client.get_channel.return_value = channel
    client_cls = MagicMock(return_value=client)
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", client_cls)

    code, output = _run(
        app,
        [
            "channels",
            "now-playing",
            "octane-just-music",
            "--output",
            "rich",
        ],
    )

    assert code == 1
    assert (
        "'octane-just-music' is an XTRA channel (curated clips streamed "
        "on demand), so it has no live now-playing data" in output
    )
    client.get_now_playing.assert_not_called()


def test_now_playing_xtra_channel_as_json(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels now-playing reporting an XTRA channel as json."""
    channel = MagicMock(id="octane-just-music", is_xtra=True)
    client = MagicMock()
    client.get_channel.return_value = channel
    client_cls = MagicMock(return_value=client)
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", client_cls)

    code, output = _run(
        app,
        [
            "channels",
            "now-playing",
            "octane-just-music",
            "--output",
            "json",
        ],
    )

    assert code == 1
    assert json.loads(output) == {
        "error": (
            "'octane-just-music' is an XTRA channel (curated clips streamed "
            "on demand), so it has no live now-playing data"
        )
    }
    client.get_now_playing.assert_not_called()


def test_quality_env_var(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test SXM_QUALITY setting the client's quality."""
    # SXM_QUALITY flows through the group's client construction
    client = MagicMock()
    client.get_channels.return_value = []
    client_cls = MagicMock(return_value=client)
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", client_cls)
    monkeypatch.setenv("SXM_QUALITY", "SMALL")

    code, _output = _run(
        app,
        [
            "channels",
        ],
    )

    assert code == 0
    client_cls.assert_called_once_with(
        quality=QualitySize.SMALL_64k, channel_cache=True, refresh_owner=False
    )


SAMPLE_DIR = pathlib.Path(__file__).parent / "sample_data"


def sample_json(name: str) -> dict[str, Any]:
    """Load a sample JSON fixture by name."""
    return json.loads((SAMPLE_DIR / name).read_text())


def _install_client(monkeypatch: pytest.MonkeyPatch, client: MagicMock) -> None:
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", MagicMock(return_value=client))


def test_shows_search_json(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test shows search as json."""
    client = MagicMock()
    items = shows_api.search_entities(sample_json("shows_search.json"), "show")
    client.search_shows.return_value = items
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        [
            "shows",
            "search",
            "howard",
            "--output",
            "json",
        ],
    )

    assert code == 0
    assert json.loads(output) == [show_payload(item) for item in items]
    client.search_shows.assert_called_once_with("howard")


def test_shows_search_rich(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test shows search as a rich table."""
    client = MagicMock()
    items = shows_api.search_entities(sample_json("shows_search.json"), "show")
    client.search_shows.return_value = items
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        ["shows", "search", "howard", "--output", "rich"],
    )

    assert code == 0
    assert show_payload(items[0])["title"] in output


def test_shows_search_failure(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test shows search when SXM cannot be searched."""
    client = MagicMock()
    client.search_shows.return_value = None
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        [
            "shows",
            "search",
            "howard",
            "--output",
            "json",
        ],
    )

    assert code == 1
    assert json.loads(output) == {"error": "Could not search SXM for shows"}


def test_shows_search_filters_by_channel(
    app: App, monkeypatch: pytest.MonkeyPatch, octane_channel: XMChannel
) -> None:
    """Test shows search with a channel filter."""
    client = MagicMock()
    items = shows_api.search_entities(sample_json("shows_search.json"), "show")
    client.search_shows.return_value = items
    client.get_channel.return_value = octane_channel
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        [
            "shows",
            "search",
            "howard",
            "--channel-id",
            "37",
            "--output",
            "json",
        ],
    )

    assert code == 0
    assert json.loads(output) == [show_payload(item) for item in items]
    client.get_channel.assert_called_once_with("37")


def test_shows_search_channel_filter_excludes_other_channels(
    app: App, monkeypatch: pytest.MonkeyPatch, xm_channels: list[XMChannel]
) -> None:
    """Test shows search leaving out shows of other channels."""
    client = MagicMock()
    items = shows_api.search_entities(sample_json("shows_search.json"), "show")
    client.search_shows.return_value = items
    client.get_channel.return_value = next(
        channel for channel in xm_channels if channel.channel_number == 41
    )
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        [
            "shows",
            "search",
            "howard",
            "--channel-id",
            "turbo",
            "--output",
            "json",
        ],
    )

    assert code == 0
    assert json.loads(output) == []


def test_shows_search_unknown_channel_filter(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test shows search with an unknown channel filter."""
    client = MagicMock()
    client.get_channel.return_value = None
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        [
            "shows",
            "search",
            "howard",
            "--channel-id",
            "bogus",
            "--output",
            "json",
        ],
    )

    assert code == 1
    assert json.loads(output) == {"error": "No channel found for 'bogus'"}
    client.search_shows.assert_not_called()


def test_shows_detail_json(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test shows single show as json."""
    client = MagicMock()
    page = sample_json("show_page.json")
    entity = page["page"]["entity"]
    episodes = shows_api.page_entities(page, "episode-audio")
    client.get_show.return_value = entity
    client.get_show_episodes.return_value = episodes
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        [
            "shows",
            entity["id"],
            "--output",
            "json",
        ],
    )

    assert code == 0
    assert json.loads(output) == show_detail_payload(entity, episodes)
    client.get_show.assert_called_once_with(entity["id"])


def test_shows_requires_id(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test shows without a show id or channel."""
    client = MagicMock()
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        ["shows", "--output", "json"],
    )

    assert code == 1
    assert "error" in json.loads(output)
    client.get_show.assert_not_called()


def test_shows_by_channel_json(
    app: App, monkeypatch: pytest.MonkeyPatch, octane_channel: XMChannel
) -> None:
    """Test shows by channel as json."""
    client = MagicMock()
    items = shows_api.search_entities(sample_json("shows_search.json"), "show")
    client.get_channel.return_value = octane_channel
    client.get_channel_shows.return_value = items
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        [
            "shows",
            "--channel-id",
            "octane",
            "--output",
            "json",
        ],
    )

    assert code == 0
    assert json.loads(output) == [show_payload(item) for item in items]
    client.get_channel.assert_called_once_with("octane")
    client.get_channel_shows.assert_called_once_with(octane_channel)
    client.search_shows.assert_not_called()


def test_shows_by_channel_failure(
    app: App, monkeypatch: pytest.MonkeyPatch, octane_channel: XMChannel
) -> None:
    """Test shows by channel when the shows cannot be fetched."""
    client = MagicMock()
    client.get_channel.return_value = octane_channel
    client.get_channel_shows.return_value = None
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        [
            "shows",
            "--channel-id",
            "octane",
            "--output",
            "json",
        ],
    )

    assert code == 1
    assert json.loads(output) == {"error": "Could not get shows for channel 'octane'"}


def test_shows_by_channel_unknown_channel(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test shows by channel with an unknown channel."""
    client = MagicMock()
    client.get_channel.return_value = None
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        [
            "shows",
            "--channel-id",
            "bogus",
            "--output",
            "json",
        ],
    )

    assert code == 1
    assert json.loads(output) == {"error": "No channel found for 'bogus'"}
    client.get_channel_shows.assert_not_called()


def test_shows_detail_unknown(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test shows single show with an unknown show."""
    client = MagicMock()
    client.get_show.return_value = None
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        [
            "shows",
            "bogus",
            "--output",
            "json",
        ],
    )

    assert code == 1
    assert json.loads(output) == {"error": "No show found for 'bogus'"}


def test_episodes_search_json(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test episodes search as json."""
    client = MagicMock()
    items = shows_api.search_entities(sample_json("shows_search.json"), "episode-audio")
    client.search_episodes.return_value = items
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        [
            "episodes",
            "search",
            "howard",
            "--output",
            "json",
        ],
    )

    assert code == 0
    assert json.loads(output) == [episode_payload(item) for item in items]
    client.search_episodes.assert_called_once_with("howard")


def test_episodes_search_filters_by_channel(
    app: App, monkeypatch: pytest.MonkeyPatch, octane_channel: XMChannel
) -> None:
    """Test episodes search with a channel filter."""
    client = MagicMock()
    items = shows_api.search_entities(sample_json("shows_search.json"), "episode-audio")
    client.search_episodes.return_value = items
    client.get_channel.return_value = octane_channel
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        [
            "episodes",
            "search",
            "howard",
            "--channel-id",
            "octane",
            "--output",
            "json",
        ],
    )

    assert code == 0
    assert json.loads(output) == [episode_payload(item) for item in items]
    client.get_channel.assert_called_once_with("octane")


def test_episodes_search_unknown_channel_filter(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test episodes search with an unknown channel filter."""
    client = MagicMock()
    client.get_channel.return_value = None
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        [
            "episodes",
            "search",
            "howard",
            "--channel-id",
            "bogus",
            "--output",
            "json",
        ],
    )

    assert code == 1
    assert json.loads(output) == {"error": "No channel found for 'bogus'"}
    client.search_episodes.assert_not_called()


def test_episodes_by_show_json(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test episodes by show as json."""
    client = MagicMock()
    items = shows_api.page_entities(sample_json("show_page.json"), "episode-audio")
    client.get_show_episodes.return_value = items
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        [
            "episodes",
            "--show",
            "show-guid",
            "--output",
            "json",
        ],
    )

    assert code == 0
    assert json.loads(output) == [episode_payload(item) for item in items]
    client.get_show_episodes.assert_called_once_with("show-guid")


def test_episodes_by_show_filters_by_channel(
    app: App, monkeypatch: pytest.MonkeyPatch, octane_channel: XMChannel
) -> None:
    """Test episodes by show with a channel filter."""
    client = MagicMock()
    items = shows_api.page_entities(sample_json("show_page.json"), "episode-audio")
    client.get_show_episodes.return_value = items
    client.get_channel.return_value = octane_channel
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        [
            "episodes",
            "--show",
            "show-guid",
            "--channel-id",
            "octane",
            "--output",
            "json",
        ],
    )

    assert code == 0
    assert json.loads(output) == [episode_payload(item) for item in items]
    client.get_channel.assert_called_once_with("octane")


def test_episodes_detail_json(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test episodes single episode as json."""
    client = MagicMock()
    page = sample_json("episode_page.json")
    entity = page["page"]["entity"]
    data = {"entity": entity}
    client.get_episode.return_value = data
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        [
            "episodes",
            entity["id"],
            "--output",
            "json",
        ],
    )

    assert code == 0
    assert json.loads(output) == episode_payload(data)
    client.get_episode.assert_called_once_with(entity["id"])


def test_episodes_requires_id_or_show(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test episodes without an episode id, show or channel."""
    client = MagicMock()
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        ["episodes", "--output", "json"],
    )

    assert code == 1
    assert "error" in json.loads(output)
    client.get_episode.assert_not_called()


def test_episodes_by_channel_json(
    app: App, monkeypatch: pytest.MonkeyPatch, octane_channel: XMChannel
) -> None:
    """Test episodes by channel as json."""
    client = MagicMock()
    items = shows_api.search_entities(sample_json("shows_search.json"), "episode-audio")
    client.get_channel.return_value = octane_channel
    client.get_channel_episodes.return_value = items
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        [
            "episodes",
            "--channel-id",
            "octane",
            "--output",
            "json",
        ],
    )

    assert code == 0
    assert json.loads(output) == [episode_payload(item) for item in items]
    client.get_channel.assert_called_once_with("octane")
    client.get_channel_episodes.assert_called_once_with(octane_channel)
    client.get_show_episodes.assert_not_called()


def test_episodes_by_channel_failure(
    app: App, monkeypatch: pytest.MonkeyPatch, octane_channel: XMChannel
) -> None:
    """Test episodes by channel when the episodes cannot be fetched."""
    client = MagicMock()
    client.get_channel.return_value = octane_channel
    client.get_channel_episodes.return_value = None
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        [
            "episodes",
            "--channel-id",
            "octane",
            "--output",
            "json",
        ],
    )

    assert code == 1
    assert json.loads(output) == {
        "error": "Could not get episodes for channel 'octane'"
    }


def test_episodes_by_channel_unknown_channel(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test episodes by channel with an unknown channel."""
    client = MagicMock()
    client.get_channel.return_value = None
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        [
            "episodes",
            "--channel-id",
            "bogus",
            "--output",
            "json",
        ],
    )

    assert code == 1
    assert json.loads(output) == {"error": "No channel found for 'bogus'"}
    client.get_channel_episodes.assert_not_called()


def test_episodes_detail_unknown(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test episodes single episode with an unknown episode."""
    client = MagicMock()
    client.get_episode.return_value = None
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        [
            "episodes",
            "bogus",
            "--output",
            "json",
        ],
    )

    assert code == 1
    assert json.loads(output) == {"error": "No episode found for 'bogus'"}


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


# real ADTS bytes, generated once per session with PyAV
@pytest.fixture(scope="session", name="adts")
def adts_fixture() -> bytes:
    """3s 44100 Hz ADTS fixture generated with PyAV."""
    return adts_bytes(44100, 3)


def test_episodes_download_m4a_json(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    adts: bytes,
) -> None:
    """Test episodes download as m4a, remuxed by av through a part file."""
    client = MagicMock()
    _wire_episode_download(client, [adts])
    _install_client(monkeypatch, client)
    out = tmp_path / "episode.m4a"

    code, output = _run(
        app,
        [
            "episodes",
            "download",
            "ep1",
            "--output-file",
            str(out),
            "--output",
            "json",
        ],
    )

    assert code == 0, output
    payload = json.loads(output)
    assert payload["path"] == str(out)
    assert payload["format"] == "m4a"
    assert payload["bytes"] == out.stat().st_size
    # a real fragmented MP4, not the raw ADTS bytes
    assert out.read_bytes().startswith(b"\x00")
    assert b"moof" in out.read_bytes()
    assert not (tmp_path / f".{out.name}.part").exists()


def test_episodes_download_mp3_transcodes(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    adts: bytes,
) -> None:
    """Test episodes download as mp3, transcoded by av."""
    client = MagicMock()
    _wire_episode_download(client, [adts])
    _install_client(monkeypatch, client)
    out = tmp_path / "episode.mp3"

    code, output = _run(
        app,
        [
            "episodes",
            "download",
            "ep1",
            "--format",
            "mp3",
            "--output-file",
            str(out),
            "--output",
            "json",
        ],
    )

    assert code == 0, output
    payload = json.loads(output)
    assert payload["path"] == str(out)
    assert payload["format"] == "mp3"
    assert payload["bytes"] == out.stat().st_size
    # a real MP3 stream (ID3 header, then MP3 frames), not the raw ADTS bytes
    assert out.read_bytes()[:3] == b"ID3"
    assert b"\xff\xfb" in out.read_bytes()


def test_episodes_download_defaults_to_episode_filename(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    adts: bytes,
) -> None:
    """Test episodes download naming the file after the episode by default."""
    client = MagicMock()
    _wire_episode_download(client, [adts])
    _install_client(monkeypatch, client)
    monkeypatch.chdir(tmp_path)

    code, output = _run(
        app,
        ["episodes", "download", "ep1", "--output", "json"],
    )

    assert code == 0, output
    payload = json.loads(output)
    assert payload["format"] == "m4a"
    saved = pathlib.Path(payload["path"])
    assert saved.parent == pathlib.Path()
    assert saved.suffix == ".m4a"
    assert b"moof" in saved.read_bytes()


def test_episodes_download_aac_succeeds(
    app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Test episodes download as aac."""
    client = MagicMock()
    audio = _wire_episode_download(client, [_adts_frames(1)])
    _install_client(monkeypatch, client)
    monkeypatch.chdir(tmp_path)

    code, output = _run(
        app,
        [
            "episodes",
            "download",
            "ep1",
            "--format",
            "aac",
            "--output",
            "json",
        ],
    )

    assert code == 0, output
    payload = json.loads(output)
    saved = pathlib.Path(payload["path"])
    assert payload["format"] == "aac"
    assert saved.suffix == ".aac"
    assert saved.read_bytes() == audio


def test_episodes_download_warns_on_extension_mismatch(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    adts: bytes,
) -> None:
    """Test episodes download warning on an --output-file extension mismatch."""
    client = MagicMock()
    _wire_episode_download(client, [adts])
    _install_client(monkeypatch, client)
    out = tmp_path / "episode.mp3"

    code, output = _run(
        app,
        [
            "episodes",
            "download",
            "ep1",
            "--output-file",
            str(out),
        ],
    )

    assert code == 0, output
    warning = output.replace("!! ", "")
    assert "--output-file" in warning
    assert "ends in" in warning
    assert '".mp3"' in warning
    assert '"m4a"' in warning
    assert b"moof" in out.read_bytes()


def test_episodes_download_removes_partial_file_on_failure(
    app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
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
    out = tmp_path / "episode.m4a"

    code, output = _run(
        app,
        [
            "episodes",
            "download",
            "ep1",
            "--output-file",
            str(out),
            "--output",
            "json",
        ],
    )

    assert code == 1
    assert "could not fetch segment" in output
    part = tmp_path / f".{out.name}.part"
    assert not out.exists()
    assert not part.exists()


def test_episodes_download_av_failure_reports_error(
    app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Test episodes download reporting an av error when encoding fails."""
    client = MagicMock()
    _wire_episode_download(client, [_adts_frames(1)])
    _install_client(monkeypatch, client)
    monkeypatch.setattr(
        "sxm.cli.episodes.remux_m4a",
        MagicMock(side_effect=av.error.FFmpegError(1, "boom")),
    )
    out = tmp_path / "episode.m4a"

    code, output = _run(
        app,
        [
            "episodes",
            "download",
            "ep1",
            "--output-file",
            str(out),
            "--output",
            "json",
        ],
    )

    assert code == 1
    error = json.loads(output)["error"]
    assert "av could not write" in error
    assert "boom" in error
    assert not out.exists()


def test_episodes_download_unknown_episode(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test episodes download with an unknown episode."""
    client = MagicMock()
    client.get_episode.return_value = None
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        ["episodes", "download", "bogus", "--output", "json"],
    )

    assert code == 1
    assert json.loads(output) == {"error": "No episode found for 'bogus'"}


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
    monkeypatch.setattr("sxm.cli.episodes.time.monotonic", lambda: now["value"])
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
        _write_audio_file(out, None, iter(segments), progress=progress)

    assert out.read_bytes() == b"aabb"
    assert progress._completed == 4.0
    assert progress._bytes == 4


def test_write_audio_file_remuxes_m4a_with_real_av(
    tmp_path: pathlib.Path, adts: bytes
) -> None:
    """Test _write_audio_file remuxing real ADTS into a fragmented MP4."""
    out = tmp_path / "episode.m4a"
    progress = _DownloadProgress(
        enabled=True, total=3.0, description="Downloading episode.m4a"
    )

    with progress:
        _write_audio_file(out, "m4a", iter([(adts, 3.0)]), progress=progress)

    assert b"moof" in out.read_bytes()
    assert progress._completed == 3.0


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
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    adts: bytes,
) -> None:
    """Test episodes download with rich output rendering the progress bar."""
    client = MagicMock()
    _wire_episode_download(client, [adts])
    _install_client(monkeypatch, client)
    out = tmp_path / "episode.m4a"

    code, output = _run(
        app,
        [
            "episodes",
            "download",
            "ep1",
            "--output-file",
            str(out),
            "--output",
            "rich",
        ],
    )

    assert code == 0, output
    assert b"moof" in out.read_bytes()
    assert not (tmp_path / f".{out.name}.part").exists()


def test_root_app_accepts_string_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test RootApp splitting string tokens before dispatch."""
    _mock_cli_client(monkeypatch)
    out, err = io.StringIO(), io.StringIO()

    with redirect_stdout(out), redirect_stderr(err):
        cli_app("channels", result_action="return_value")

    assert out.getvalue() == "[]\n"  # the mock returns no channels


def test_root_app_prepares_player_tokens(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test RootApp preparing player-class options for the player command."""
    prepare = MagicMock()
    player = app._commands["player"]  # type: ignore[attr-defined]
    monkeypatch.setattr(player, "_prepare", prepare)

    code, _output = _run(app, ["player", "--help"])

    assert code == 0
    prepare.assert_called_once_with(["--help"])


def test_channels_app_direct_call_strips_equals_option(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test GroupApp stripping a `--opt=value` flag before a subcommand."""
    _mock_cli_client(monkeypatch)
    client = MagicMock()
    client.get_channel.return_value = MagicMock(id="octane", is_xtra=False)
    client.get_now_playing.return_value = sample_json("live_update.json")
    for _mod in ("sxm.cli.channels", "sxm.cli.shows", "sxm.cli.episodes"):
        monkeypatch.setattr(f"{_mod}.SXMClient", MagicMock(return_value=client))

    from sxm.cli import CONTEXT, ChannelsOutputChoice  # noqa: PLC0415

    CONTEXT.output = ChannelsOutputChoice.JSON
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        channels_app(
            ["--output=json", "now-playing", "octane"],
            result_action="return_value",
        )

    client.get_channel.assert_called_once_with("octane")


@pytest.mark.parametrize(
    ("duration_ms", "expected"),
    [(None, ""), (0, "0:00"), (42_000, "0:42"), (3_660_000, "61:00")],
)
def testformat_duration(duration_ms: int | None, expected: str) -> None:
    """Test format_duration."""
    assert format_duration(duration_ms) == expected


@pytest.mark.parametrize(
    ("aired_at_ms", "expected"),
    [(None, ""), (0, "1970-01-01"), (1_700_000_000_000, "2023-11-14")],
)
def testformat_aired(aired_at_ms: int | None, expected: str) -> None:
    """Test format_aired."""
    assert format_aired(aired_at_ms) == expected


def test_print_record_renders_table(capsys: pytest.CaptureFixture[str]) -> None:
    """Test print_record rendering a Field/Value table."""
    print_record({"guid": "ep1", "images": [{"name": "tile"}]})

    captured = capsys.readouterr().out
    assert "guid" in captured
    assert "ep1" in captured
    assert '"name": "tile"' in captured


def test_print_episode_table_renders_rows(capsys: pytest.CaptureFixture[str]) -> None:
    """Test print_episode_table rendering episode rows."""
    print_episode_table(
        [
            {
                "guid": "ep1",
                "title": "One",
                "show": "Show",
                "duration_ms": 42_000,
                "aired_at_ms": 1_700_000_000_000,
            },
            {
                "guid": "ep2",
                "title": "Two",
                "duration_ms": None,
                "aired_at_ms": None,
            },
        ]
    )

    captured = capsys.readouterr().out
    assert "ep1" in captured
    assert "0:42" in captured
    assert "2023-11-14" in captured
    assert "ep2" in captured


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(None, "--:--"), (-1.0, "--:--"), (65.0, "1:05"), (3_661.0, "1:01:01")],
)
def test_format_seconds(seconds: float | None, expected: str) -> None:
    """Test _format_seconds."""
    assert _format_seconds(seconds) == expected


def test_format_rate_small_values() -> None:
    """Test _format_rate keeping sub-KiB values in bytes."""
    assert _format_rate(512.0) == "512 B/s"


def test_remove_partial_download_missing_file(tmp_path: pathlib.Path) -> None:
    """Test _remove_partial_download tolerating a missing file."""
    _remove_partial_download(tmp_path / "nope.part")


def test_remove_partial_download_oserror(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test _remove_partial_download logging an unlink OSError."""
    path = tmp_path / "stuck.part"
    path.touch()
    monkeypatch.setattr(pathlib.Path, "unlink", MagicMock(side_effect=OSError("stuck")))
    caplog.set_level(logging.WARNING, logger="sxm.cli")

    _remove_partial_download(path)

    assert any("stuck" in record.getMessage() for record in caplog.records)


def test_download_progress_speed_text_at_elapsed_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test _DownloadProgress.speed_text at zero elapsed."""
    monkeypatch.setattr("sxm.cli.episodes.time.monotonic", lambda: 100.0)
    progress = _DownloadProgress(
        enabled=True, total=10.0, description="Downloading episode.aac"
    )

    with progress:
        progress.add_bytes(1024)
        assert progress.speed_text() == "-- B/s"


def test_download_segment_without_key() -> None:
    """Test _download_segment raising when the segment has no key."""
    client = MagicMock()
    segment = StreamSegment(0, "a.aac", None, None)

    with pytest.raises(_EpisodeDownloadError, match="has no playback key"):
        _download_segment(client, "ep1", segment, 1.0)


def test_download_segment_key_fetch_fails() -> None:
    """Test _download_segment raising when the playback key is missing."""
    client = MagicMock()
    client.get_episode_segment.return_value = b"x"
    client.get_playback_key.return_value = None
    segment = StreamSegment(0, "a.aac", "k", None)

    with pytest.raises(_EpisodeDownloadError, match="playback key"):
        _download_segment(client, "ep1", segment, 1.0)


def test_download_segment_decrypt_fails() -> None:
    """Test _download_segment raising when decryption fails."""
    client = MagicMock()
    client.get_episode_segment.return_value = b"bad"
    client.get_playback_key.return_value = STREAM_KEY
    segment = StreamSegment(0, "a.aac", "k", None)

    with pytest.raises(_EpisodeDownloadError, match="could not be decrypted"):
        _download_segment(client, "ep1", segment, 1.0)


def test_iter_download_audio_empty() -> None:
    """Test _iter_download_audio returning nothing for no segments."""
    assert list(_iter_download_audio(MagicMock(), "ep1", [])) == []


def test_write_audio_file_missing_file_raises(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test _write_audio_file raising when av creates no file."""
    out = tmp_path / "episode.m4a"
    monkeypatch.setattr(
        "sxm.cli.episodes.remux_m4a", MagicMock(side_effect=lambda *_: out.unlink())
    )

    with pytest.raises(_EpisodeDownloadError, match="av did not create"):
        _write_audio_file(out, "m4a", iter([(b"x", 1.0)]))


def test_now_playing_malformed_payload(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test channels now-playing reporting a malformed live response."""
    client = MagicMock()
    client.get_channel.return_value = MagicMock(id="octane", is_xtra=False)
    client.get_now_playing.return_value = {
        k: v for k, v in sample_json("live_update.json").items() if k != "id"
    }
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        ["channels", "now-playing", "octane", "--output", "json"],
    )

    assert code == 1
    assert json.loads(output) == {"error": "Error parsing SXM live channel response"}


def test_now_playing_no_latest_cut(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test channels now-playing reporting a channel with no cut on air."""
    client = MagicMock()
    client.get_channel.return_value = MagicMock(id="octane", is_xtra=False)
    client.get_now_playing.return_value = {
        **sample_json("live_update.json"),
        "items": [],
    }
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        ["channels", "now-playing", "octane", "--output", "json"],
    )

    assert code == 1
    assert json.loads(output) == {"error": "Could not get latest cut for 'octane'"}


def test_shows_by_channel_rich(
    app: App, monkeypatch: pytest.MonkeyPatch, octane_channel: XMChannel
) -> None:
    """Test shows by channel as a rich table."""
    client = MagicMock()
    items = shows_api.search_entities(sample_json("shows_search.json"), "show")
    client.get_channel.return_value = octane_channel
    client.get_channel_shows.return_value = items
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        ["shows", "--channel-id", "octane", "--output", "rich"],
    )

    assert code == 0
    assert show_payload(items[0])["title"] in output


def test_shows_by_channel_unknown_channel_rich(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test shows by channel with an unknown channel as rich."""
    client = MagicMock()
    client.get_channel.return_value = None
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        ["shows", "--channel-id", "bogus", "--output", "rich"],
    )

    assert code == 1
    assert "No channel found for 'bogus'" in output


def test_shows_detail_rich(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test shows single show as rich tables."""
    client = MagicMock()
    page = sample_json("show_page.json")
    entity = page["page"]["entity"]
    episodes = shows_api.page_entities(page, "episode-audio")
    client.get_show.return_value = entity
    client.get_show_episodes.return_value = episodes
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        ["shows", entity["id"], "--output", "rich"],
    )

    assert code == 0
    assert (
        "episodes" not in output.split("Field")[1].split("Guid")[0]
        if "Guid" in output
        else True
    )
    assert show_detail_payload(entity, episodes)["episodes"][0]["guid"] in output


def test_shows_detail_episodes_none(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test shows single show when its episodes cannot be fetched."""
    client = MagicMock()
    client.get_show.return_value = {"id": "show-guid"}
    client.get_show_episodes.return_value = None
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        ["shows", "show-guid", "--output", "json"],
    )

    assert code == 1
    assert json.loads(output) == {
        "error": "Could not get episodes for show 'show-guid'"
    }


def test_episodes_detail_rich(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test episodes single episode as a rich table."""
    client = MagicMock()
    page = sample_json("episode_page.json")
    entity = page["page"]["entity"]
    client.get_episode.return_value = {"entity": entity}
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        ["episodes", entity["id"], "--output", "rich"],
    )

    assert code == 0
    assert episode_payload({"entity": entity})["guid"] in output


def test_episodes_by_channel_rich(
    app: App, monkeypatch: pytest.MonkeyPatch, octane_channel: XMChannel
) -> None:
    """Test episodes by channel as a rich table."""
    client = MagicMock()
    items = shows_api.search_entities(sample_json("shows_search.json"), "episode-audio")
    client.get_channel.return_value = octane_channel
    client.get_channel_episodes.return_value = items
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        [
            "episodes",
            "--channel-id",
            "octane",
            "--output",
            "rich",
        ],
    )

    assert code == 0
    assert episode_payload(items[0])["guid"] in output


def test_episodes_by_channel_unknown_channel_rich(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test episodes by channel with an unknown channel as rich."""
    client = MagicMock()
    client.get_channel.return_value = None
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        ["episodes", "--channel-id", "bogus", "--output", "rich"],
    )

    assert code == 1
    assert "No channel found for 'bogus'" in output


def test_episodes_by_show_rich(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test episodes by show as a rich table."""
    client = MagicMock()
    items = shows_api.page_entities(sample_json("show_page.json"), "episode-audio")
    client.get_show_episodes.return_value = items
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        ["episodes", "--show", "show-guid", "--output", "rich"],
    )

    assert code == 0
    assert episode_payload(items[0])["guid"] in output


def test_episodes_by_show_none(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test episodes by show when its episodes cannot be fetched."""
    client = MagicMock()
    client.get_show_episodes.return_value = None
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        ["episodes", "--show", "show-guid", "--output", "json"],
    )

    assert code == 1
    assert json.loads(output) == {
        "error": "Could not get episodes for show 'show-guid'"
    }


def test_episodes_search_rich(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test episodes search as a rich table."""
    client = MagicMock()
    items = shows_api.search_entities(sample_json("shows_search.json"), "episode-audio")
    client.search_episodes.return_value = items
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        ["episodes", "search", "howard", "--output", "rich"],
    )

    assert code == 0
    assert episode_payload(items[0])["guid"] in output


def test_episodes_search_failure(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test episodes search when SXM cannot be searched."""
    client = MagicMock()
    client.search_episodes.return_value = None
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        ["episodes", "search", "howard", "--output", "json"],
    )

    assert code == 1
    assert json.loads(output) == {"error": "Could not search SXM for episodes"}


def test_episodes_download_playlist_none(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test episodes download when the playback playlist is missing."""
    client = MagicMock()
    _wire_episode_download(client, [_adts_frames(1)])
    client.get_episode_playlist.return_value = None
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        ["episodes", "download", "ep1", "--output", "json"],
    )

    assert code == 1
    assert json.loads(output) == {
        "error": "Could not get playback playlist for episode 'ep1'"
    }


def test_episodes_download_malformed_playlist(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test episodes download with a malformed playlist."""
    client = MagicMock()
    _wire_episode_download(client, [_adts_frames(1)])
    client.get_episode_playlist.return_value = (
        "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:abc\nseg.aac\n"
    )
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        ["episodes", "download", "ep1", "--output", "json"],
    )

    assert code == 1
    assert json.loads(output) == {"error": "Playlist for episode 'ep1' is malformed"}


def test_episodes_download_no_segments(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test episodes download with a playlist with no segments."""
    client = MagicMock()
    _wire_episode_download(client, [_adts_frames(1)])
    client.get_episode_playlist.return_value = "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:1\n"
    _install_client(monkeypatch, client)

    code, output = _run(
        app,
        ["episodes", "download", "ep1", "--output", "json"],
    )

    assert code == 1
    assert json.loads(output) == {"error": "Episode 'ep1' has no playable segments"}


def test_episodes_download_reraises_base_exception(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Test episodes download re-raising a non-download failure."""
    client = MagicMock()
    _wire_episode_download(client, [_adts_frames(1)])
    _install_client(monkeypatch, client)
    monkeypatch.setattr(
        "sxm.cli.episodes.remux_m4a", MagicMock(side_effect=KeyboardInterrupt)
    )
    out = tmp_path / "episode.m4a"

    from sxm.cli import CONTEXT, ChannelsOutputChoice  # noqa: PLC0415

    CONTEXT.output = ChannelsOutputChoice.JSON
    with pytest.raises(KeyboardInterrupt):
        episodes_download(
            "ep1",
            output_file=str(out),
        )

    assert not (tmp_path / f".{out.name}.part").exists()


def test_global_options_before_subcommand(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test --quality/--quiet/--verbose/-o/--cache-dir before any subcommand."""
    from sxm.cli import CONTEXT, ChannelsOutputChoice  # noqa: PLC0415

    _mock_cli_client(monkeypatch)
    _set_logged_in(monkeypatch, True)
    code, _output = _run(
        app,
        [
            "--quality",
            "SMALL",
            "--quiet",
            "-o",
            "json",
            "--cache-dir",
            str(pathlib.Path("/tmp/sxm-cache")),
            "channels",
        ],
    )
    assert code == 0
    assert CONTEXT.quality.value == "SMALL"
    assert CONTEXT.quiet is True
    assert CONTEXT.output == ChannelsOutputChoice.JSON


def test_main_module_entry() -> None:
    """Test the `if __name__ == '__main__'` block calling main."""
    # runpy re-executes into a fresh namespace, so patching the imported
    # module cannot intercept it; exec the module source with __name__
    # set to '__main__' and stub `main` after the rest of the module loads
    source = pathlib.Path(sxm_cli.__file__).read_text()
    marker = 'if __name__ == "__main__":'
    head, _, tail = source.partition(marker)
    namespace: dict[str, Any] = {"__name__": "__main__", "__file__": sxm_cli.__file__}
    exec(compile(head, sxm_cli.__file__, "exec"), namespace)
    namespace["main"] = MagicMock()
    exec(compile(marker + tail, sxm_cli.__file__, "exec"), namespace)

    assert namespace["main"].called


def test_python_m_sxm_help(tmp_path: pathlib.Path) -> None:
    """Test python -m sxm --help exiting successfully."""
    # the __main__ alias must run the CLI in a fresh interpreter process;
    # COVERAGE_PROCESS_START makes the child record its own branch
    # coverage into a parallel data file (pytest-cov combines it into the
    # session report) so line 19 of __main__.py is measured, not just the
    # exit code. A non-parallel child would clobber the parent's .coverage.
    # branch mode must match the parent run: statement-only parents
    # (3.12-3.14) cannot combine with branch data, so read the parent
    # pytest process's cmdline for --cov-branch (3.15 only)
    try:
        parent_cmdline = pathlib.Path(f"/proc/{os.getppid()}/cmdline").read_bytes()
    except OSError:
        parent_cmdline = b""
    config = tmp_path / "coverage.toml"
    config.write_text(
        "[run]\nbranch = "
        + ("true" if b"--cov-branch" in parent_cmdline else "false")
        + '\nsource = ["sxm"]\n'
    )
    env = {
        **os.environ,
        "COVERAGE_PROCESS_START": str(config),
        "COVERAGE_FILE": ".coverage.sxm-main",
    }
    result = subprocess.run(
        [sys.executable, "-m", "sxm", "--help"],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )

    assert result.returncode == 0
    assert "Usage:" in result.stdout


def test_cli_export_requires_confirmation(
    app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Test export without -y prompts and a 'n' answer cancels."""
    exported: list[str] = []
    monkeypatch.setattr("sxm.cli.Credentials", MagicMock(), raising=False)

    async def fake_export(path: pathlib.Path) -> bool:
        exported.append(str(path))
        return True

    monkeypatch.setattr(
        "sxm.api.credentials.Credentials.export", staticmethod(fake_export)
    )
    code, output = _run(app, ["auth", "export", str(tmp_path / "c.json")], stdin="n\n")
    assert code == 0
    assert "Continue?" in output
    assert exported == []


def test_cli_export_yes_skips_prompt(
    app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Test export -y skips the prompt."""

    async def fake_export(path: pathlib.Path) -> bool:
        return True

    monkeypatch.setattr(
        "sxm.api.credentials.Credentials.export", staticmethod(fake_export)
    )
    code, output = _run(
        app, ["auth", "export", "-y", str(tmp_path / "c.json")], stdin=""
    )
    assert code == 0
    assert "Continue?" not in output


def _set_logged_in(monkeypatch: pytest.MonkeyPatch, logged_in: bool) -> None:
    """Patch Credentials.load/verify to report a live or missing credential set."""
    from sxm.api.credentials import Credentials  # noqa: PLC0415

    creds = (
        Credentials(
            refresh_token="refresh-token", refresh_token_expires_at=9999999999.0
        )
        if logged_in
        else None
    )

    async def _load(*args: object, **kwargs: object) -> Credentials | None:
        return creds

    async def _verify() -> bool:
        return logged_in

    monkeypatch.setattr("sxm.api.credentials.Credentials.load", staticmethod(_load))
    monkeypatch.setattr("sxm.api.credentials.Credentials.verify", staticmethod(_verify))


def test_cli_auth_status_logged_in(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test auth status reports a live refresh token."""
    _set_logged_in(monkeypatch, True)
    code, output = _run(app, ["auth", "status"])
    assert code == 0
    assert "Logged in (profile test)." in output


def test_cli_auth_status_not_logged_in(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test auth status reports missing credentials."""
    _set_logged_in(monkeypatch, False)
    code, output = _run(app, ["auth", "status"])
    assert code == 0
    assert "Not logged in." in output


def test_cli_auth_login_errors_when_logged_in(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test auth login errors while credentials are already stored."""
    _set_logged_in(monkeypatch, True)
    code, output = _run(app, ["auth", "login"])
    assert code == 1
    assert "Already logged in." in output


def test_cli_auth_import_errors_when_logged_in(
    app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Test auth import errors while credentials are already stored."""
    _set_logged_in(monkeypatch, True)
    code, output = _run(app, ["auth", "import", str(tmp_path / "c.json")])
    assert code == 1
    assert "Already logged in." in output


def test_cli_auth_export_errors_when_not_logged_in(
    app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Test auth export errors with no stored credentials."""
    _set_logged_in(monkeypatch, False)
    code, output = _run(app, ["auth", "export", "-y", str(tmp_path / "c.json")])
    assert code == 1
    assert "Not logged in." in output


def test_cli_auth_logout_errors_when_not_logged_in(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test auth logout errors with no stored credentials."""
    _set_logged_in(monkeypatch, False)
    code, output = _run(app, ["auth", "logout"])
    assert code == 1
    assert "Not logged in." in output


def _force_terminal_console(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make sxm.cli's Console render ANSI colours under capsys."""
    from rich.console import Console  # noqa: PLC0415

    monkeypatch.setattr(
        "sxm.cli.common.stdout_console",
        lambda: Console(force_terminal=True),
    )
    monkeypatch.setattr(
        "sxm.cli.common.stderr_console",
        lambda: Console(stderr=True, force_terminal=True),
    )


def test_cli_error_message_red(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Test error messages are printed in red."""
    _force_terminal_console(monkeypatch)
    sxm_cli._error("boom")
    assert "\033[31mboom\033[0m" in capsys.readouterr().err


def test_cli_warning_message_yellow(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Test warning messages are printed in yellow."""
    _force_terminal_console(monkeypatch)
    sxm_cli._warning("careful")
    assert "\033[33mcareful\033[0m" in capsys.readouterr().err


def test_cli_error_message_markdown_link(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Test error messages render Markdown links as OSC 8 hyperlinks."""
    _force_terminal_console(monkeypatch)
    sxm_cli._error(sxm_cli.NOT_LOGGED_IN)
    err = capsys.readouterr().err
    assert "Credentials" in err
    assert "\x1b]8;" in err
    assert (
        "https://angellusmortis.github.io/sxm-player/stable/usage/#credentials" in err
    )
    assert "docs/usage.md" not in err
    plain = err.replace("\x1b]8;;\x1b\\", "").split("\x1b]8;")[0]
    assert "https://" not in plain


def test_player_main_exits_before_clear_when_not_logged_in(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test `sxm player` exits without clearing the screen when logged out."""
    _set_logged_in(monkeypatch, False)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    supervise = MagicMock(return_value=0)
    monkeypatch.setattr("sxm.cli.player._supervise", supervise)
    code, output = _run(app, ["player", "--channel-id", "octane"])
    assert code == 1, output
    assert "\033[2J" not in output
    assert "Not logged in." in output
    supervise.assert_not_called()


def test_cli_error_message_plain_when_piped(capsys: pytest.CaptureFixture[str]) -> None:
    """Test error messages carry no ANSI codes when stderr is not a terminal."""
    sxm_cli._error("boom")
    err = capsys.readouterr().err
    assert err == "boom\n"
    assert "\033" not in err
